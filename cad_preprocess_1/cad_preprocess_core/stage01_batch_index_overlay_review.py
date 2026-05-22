from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any


DEFAULT_DXF_GLOBS = "04.Parital Elevation 2026.03.18_4001-4009.dxf,04.Parital Elevation 2026.03.18_4010-4018.dxf"

DEFAULT_NODE_4001_PY = r"E:\yan0\幕墙设计\cad_preprocess_1\cad_preprocess_core\node_4001.py"
DEFAULT_DETAIL_DXF = r"E:\yan0\幕墙设计\output_1\05.Detail 2026.03.18_preprocessed.dxf"
DEFAULT_DXF_DIR = r"E:\yan0\幕墙设计\input"
DEFAULT_OUT_DIR = r"E:\yan0\幕墙设计\output_1\stage01_index_overlay_review"

DEFAULT_NODE_KEEP_LAYERS = "XC-J,USER,PMI-Die,MS-TO,MS-J,LB,GC"
DEFAULT_NODE_DROP_CIRCLE_LAYERS = "XC-J"

@dataclass
class BatchItem:
    source_dxf: str
    source_stem: str
    out_dir: str
    lsp: str
    callouts_json: str
    mapping_json: str
    report_json: str
    debug_dxf: str
    returncode: int
    stdout: str
    stderr: str
    status: str
    lsp_command_check: dict[str, Any]


def safe_name(value: str) -> str:
    value = Path(value).stem
    value = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", value)
    return value.strip("_") or "drawing"


def split_csv(text: str | None) -> list[str]:
    if not text:
        return []
    return [x.strip() for x in str(text).split(",") if x.strip()]


def resolve_dxfs(dxf_dir: Path, dxf_globs: str) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in split_csv(dxf_globs):
        matches = sorted(dxf_dir.glob(pattern))
        if not matches:
            direct = Path(pattern)
            if direct.exists():
                matches = [direct]
        for item in matches:
            rp = item.resolve()
            if rp not in seen:
                found.append(item)
                seen.add(rp)
    return found


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_text_any(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk", "mbcs"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def lsp_parentheses_balance(text: str) -> int:
    """检查 LSP 括号是否基本平衡。忽略字符串和分号注释。"""
    balance = 0
    in_string = False
    escape = False
    in_comment = False
    for ch in text:
        if in_comment:
            if ch in "\r\n":
                in_comment = False
            continue
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == ";":
            in_comment = True
        elif ch == '"':
            in_string = True
        elif ch == "(":
            balance += 1
        elif ch == ")":
            balance -= 1
    return balance


def save_lsp_for_autocad(path: Path, text: str) -> str:
    """用更适合中文版 AutoCAD 的编码写回 LSP。"""
    try:
        path.write_text(text, encoding="gbk", errors="strict")
        return "gbk"
    except UnicodeEncodeError:
        path.write_text(text, encoding="utf-8-sig")
        return "utf-8-sig"


def escape_lisp_string(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def find_matching_paren(text: str, open_pos: int) -> int:
    """返回 open_pos 对应右括号的位置。忽略字符串和分号注释。"""
    balance = 0
    in_string = False
    escape = False
    in_comment = False
    for i in range(open_pos, len(text)):
        ch = text[i]
        if in_comment:
            if ch in "\r\n":
                in_comment = False
            continue
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == ";":
            in_comment = True
        elif ch == '"':
            in_string = True
        elif ch == "(":
            balance += 1
        elif ch == ")":
            balance -= 1
            if balance == 0:
                return i
    return -1


def locate_defun(text: str, command_name: str) -> tuple[int, int, int] | None:
    """定位 defun。返回 start, header_end, end_exclusive。"""
    pattern = re.compile(r"\(defun\s+" + re.escape(command_name) + r"\s*\([^)]*\)", re.IGNORECASE)
    m = pattern.search(text)
    if not m:
        return None
    close_pos = find_matching_paren(text, m.start())
    if close_pos < 0:
        return None
    return m.start(), m.end(), close_pos + 1


def remove_defun_if_exists(text: str, command_name: str) -> str:
    loc = locate_defun(text, command_name)
    if not loc:
        return text
    s, _h, e = loc
    return text[:s] + text[e:]


def split_long_lsp_lines(text: str, max_len: int = 900) -> str:
    """把超长 ST_LWPOLYLINE 行拆短，降低 AutoCAD 读取长行失败的概率。"""
    out: list[str] = []
    for line in text.splitlines():
        if len(line) <= max_len or "ST_LWPOLYLINE" not in line:
            out.append(line)
            continue
        # 在每个点的 (list x y) 前换行。只处理自动生成的 ST_LWPOLYLINE 行。
        line2 = line.replace(" (list ", "\n    (list ")
        out.extend(line2.splitlines())
    return "\n".join(out) + ("\n" if text.endswith(("\n", "\r\n")) else "")


def build_payload_wrapper_lsp(original_lsp: str, payload_path: Path) -> tuple[str, str, dict[str, Any]]:
    """把巨大的 c:ST_APPLY_NODES 函数体拆到 payload。

    原因：批量图纸的 LSP 很大，AutoCAD 需要把整个 defun 读完后才会注册命令。
    只要函数体中任何一处实体语句导致读取失败，命令就不会进入自动补全。
    拆分后，主 LSP 先注册 ST_APPLY_NODES，用户执行命令时再加载 payload。
    """
    info: dict[str, Any] = {
        "original_command_found": False,
        "clear_command_removed": False,
        "payload_path": str(payload_path),
        "payload_size_chars": 0,
        "payload_max_line_length": 0,
        "wrapper_size_chars": 0,
        "wrapper_max_line_length": 0,
    }

    loc = locate_defun(original_lsp, "c:ST_APPLY_NODES")
    if not loc:
        return original_lsp, "", info

    start, header_end, end = loc
    info["original_command_found"] = True

    helpers = original_lsp[:start]
    if locate_defun(helpers, "c:ST_CLEAR_STAGE4"):
        helpers = remove_defun_if_exists(helpers, "c:ST_CLEAR_STAGE4")
        info["clear_command_removed"] = True

    body = original_lsp[header_end:end - 1].strip()
    body = body.replace('(princ "\\nST_STAGE4 node overlay finished.")', '(princ "\\nST_STAGE4 node overlay finished.")')
    payload = "; Payload generated from node_4001.py. Do not APPLOAD this file directly.\n"
    payload += "; It is loaded by apply_nodes_to_current_drawing.lsp after ST_APPLY_NODES is executed.\n"
    payload += "(vl-load-com)\n"
    payload += body + "\n"
    payload += "(princ)\n"
    payload = split_long_lsp_lines(payload)

    payload_lisp = escape_lisp_string(str(payload_path))
    wrapper = helpers.strip() + "\n\n"
    wrapper += "; ST_STAGE01_APPLY_WRAPPER\n"
    wrapper += "(vl-load-com)\n"
    wrapper += f"(setq ST_STAGE01_PAYLOAD \"{payload_lisp}\")\n"
    wrapper += "(defun c:ST_APPLY_NODES ()\n"
    wrapper += "  (vl-load-com)\n"
    wrapper += "  (if (findfile ST_STAGE01_PAYLOAD)\n"
    wrapper += "    (load ST_STAGE01_PAYLOAD)\n"
    wrapper += "    (princ (strcat \"\\nPayload not found: \" ST_STAGE01_PAYLOAD))\n"
    wrapper += "  )\n"
    wrapper += "  (princ)\n"
    wrapper += ")\n"
    wrapper += "(princ \"\\nType ST_APPLY_NODES to create overlay.\")\n"
    wrapper += "(princ)\n"

    info["payload_size_chars"] = len(payload)
    info["payload_max_line_length"] = max((len(x) for x in payload.splitlines()), default=0)
    info["wrapper_size_chars"] = len(wrapper)
    info["wrapper_max_line_length"] = max((len(x) for x in wrapper.splitlines()), default=0)
    return wrapper, payload, info


def fix_generated_lsp_st_apply_nodes_only(lsp_path: Path) -> dict[str, Any]:
    """只处理 ST_APPLY_NODES 的注册稳定性，不改定位结果。

    批量图纸生成的 LSP 体量很大。AutoCAD 只有在完整读取 c:ST_APPLY_NODES
    这个 defun 后，命令才会进入自动补全。当前现象是加载后无自动补全，说明命令
    没有被注册，根因通常是巨大函数体加载过程中失败。

    这版把主命令做成很小的 wrapper，实体生成语句拆到 payload 文件。
    CAD 加载主 LSP 后会立刻注册 ST_APPLY_NODES；执行命令时再加载 payload。
    定位坐标、节点几何和 mapping 均仍来自 node_4001.py。
    """
    payload_path = lsp_path.with_name("apply_nodes_to_current_drawing_payload.lsp")
    info: dict[str, Any] = {
        "lsp": str(lsp_path),
        "payload_lsp": str(payload_path),
        "exists": lsp_path.exists(),
        "changed": False,
        "split_payload": False,
        "original_command_found": False,
        "has_wrapper_after": False,
        "has_payload_after": False,
        "paren_balance_before": None,
        "paren_balance_wrapper_after": None,
        "paren_balance_payload_after": None,
        "encoding_written": None,
        "payload_encoding_written": None,
        "payload_max_line_length": None,
        "wrapper_max_line_length": None,
    }
    if not lsp_path.exists():
        return info

    text = read_text_any(lsp_path)
    info["paren_balance_before"] = lsp_parentheses_balance(text)

    # 已经拆分过时，仍重写编码并返回检查结果。
    if "ST_STAGE01_APPLY_WRAPPER" in text and payload_path.exists():
        payload = read_text_any(payload_path)
        info["split_payload"] = True
        info["original_command_found"] = True
        info["has_wrapper_after"] = "(defun c:ST_APPLY_NODES" in text
        info["has_payload_after"] = payload_path.exists()
        info["paren_balance_wrapper_after"] = lsp_parentheses_balance(text)
        info["paren_balance_payload_after"] = lsp_parentheses_balance(payload)
        info["wrapper_max_line_length"] = max((len(x) for x in text.splitlines()), default=0)
        info["payload_max_line_length"] = max((len(x) for x in payload.splitlines()), default=0)
        info["encoding_written"] = save_lsp_for_autocad(lsp_path, text)
        info["payload_encoding_written"] = save_lsp_for_autocad(payload_path, payload)
        return info

    wrapper, payload, detail = build_payload_wrapper_lsp(text, payload_path)
    info.update(detail)
    if not detail.get("original_command_found"):
        info["paren_balance_wrapper_after"] = lsp_parentheses_balance(text)
        info["encoding_written"] = save_lsp_for_autocad(lsp_path, text)
        return info

    info["changed"] = True
    info["split_payload"] = True
    info["has_wrapper_after"] = "(defun c:ST_APPLY_NODES" in wrapper
    info["has_payload_after"] = bool(payload)
    info["paren_balance_wrapper_after"] = lsp_parentheses_balance(wrapper)
    info["paren_balance_payload_after"] = lsp_parentheses_balance(payload)
    info["wrapper_max_line_length"] = detail.get("wrapper_max_line_length")
    info["payload_max_line_length"] = detail.get("payload_max_line_length")
    info["encoding_written"] = save_lsp_for_autocad(lsp_path, wrapper)
    info["payload_encoding_written"] = save_lsp_for_autocad(payload_path, payload)
    return info

def make_node4001_command(
    python_exe: str,
    node_4001_py: Path,
    detail_dxf: Path,
    target_dxf: Path,
    out_dir: Path,
    extra_args: list[str],
) -> list[str]:
    cmd = [
        python_exe,
        str(node_4001_py),
        "--detail-dxf",
        str(detail_dxf),
        "--target-dxf",
        str(target_dxf),
        "--out-dir",
        str(out_dir),
    ]

    # 先加入用户额外参数
    # 后面再强制追加节点图层参数，保证不会被旧参数覆盖
    cmd.extend(extra_args)

    cmd += [
        "--node-keep-layers",
        DEFAULT_NODE_KEEP_LAYERS,
        "--node-drop-circle-layers",
        DEFAULT_NODE_DROP_CIRCLE_LAYERS,
        "--node-drop-circle-radius-min",
        "15",
        "--node-drop-circle-radius-max",
        "25",
    ]

    return cmd


def run_one(
    python_exe: str,
    node_4001_py: Path,
    detail_dxf: Path,
    target_dxf: Path,
    out_root: Path,
    extra_args: list[str],
    verbose: bool,
) -> BatchItem:
    stem = safe_name(target_dxf.name)
    out_dir = out_root / stem
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = make_node4001_command(
        python_exe=python_exe,
        node_4001_py=node_4001_py,
        detail_dxf=detail_dxf,
        target_dxf=target_dxf,
        out_dir=out_dir,
        extra_args=extra_args,
    )

    if verbose:
        print("\n[RUN]", target_dxf)
        print(" ".join(f'"{c}"' if " " in c else c for c in cmd))

    proc = subprocess.run(
        cmd,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(node_4001_py.parent),
    )

    report_path = out_dir / "stage4_report.json"
    mapping_path = out_dir / "mapping.json"
    callouts_path = out_dir / "callouts.json"
    lsp_path = out_dir / "apply_nodes_to_current_drawing.lsp"
    debug_dxf_path = out_dir / "stage4_markers_only.dxf"

    lsp_command_check = fix_generated_lsp_st_apply_nodes_only(lsp_path)

    status = "ok" if proc.returncode == 0 and mapping_path.exists() else "failed"
    return BatchItem(
        source_dxf=str(target_dxf),
        source_stem=stem,
        out_dir=str(out_dir),
        lsp=str(lsp_path),
        callouts_json=str(callouts_path),
        mapping_json=str(mapping_path),
        report_json=str(report_path),
        debug_dxf=str(debug_dxf_path),
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        status=status,
        lsp_command_check=lsp_command_check,
    )


def index_callouts(callouts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(c.get("callout_id", "")): c for c in callouts if c.get("callout_id")}


def merge_occurrences(batch_items: list[BatchItem]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in batch_items:
        if item.status != "ok":
            continue
        callouts = read_json(Path(item.callouts_json), [])
        mappings = read_json(Path(item.mapping_json), [])
        callout_by_id = index_callouts(callouts if isinstance(callouts, list) else [])
        if not isinstance(mappings, list):
            continue
        for m in mappings:
            if not isinstance(m, dict):
                continue
            callout_id = str(m.get("callout_id", ""))
            c = callout_by_id.get(callout_id, {})
            drawing_no = str(m.get("drawing_no") or c.get("drawing_no") or "")
            section_no = str(m.get("section_no") or c.get("section_no") or "").zfill(2)
            node = f"{drawing_no}/{section_no}" if drawing_no and section_no else ""
            occurrence_id = f"{item.source_stem}_{callout_id}"
            out.append(
                {
                    "occurrence_id": occurrence_id,
                    "source_dxf": item.source_dxf,
                    "source_stem": item.source_stem,
                    "node": node,
                    "drawing_no": drawing_no,
                    "section_no": section_no,
                    "callout_id": callout_id,
                    "mapping_status": m.get("status"),
                    "mapping_reason": m.get("reason", ""),
                    "placement_point": m.get("placement_point"),
                    "node_geom_count": m.get("node_geom_count"),
                    "node_origin": m.get("node_origin"),
                    "node_layout": m.get("node_layout"),
                    "callout_status": c.get("status"),
                    "circle_center": c.get("circle_center"),
                    "circle_radius": c.get("circle_radius"),
                    "cutline": c.get("cutline"),
                    "score": c.get("score"),
                    "review_lsp": item.lsp,
                    "review_debug_dxf": item.debug_dxf,
                }
            )
    return out


def make_report(batch_items: list[BatchItem], occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    status_counter = Counter(item.status for item in batch_items)
    mapping_status_counter = Counter(str(o.get("mapping_status")) for o in occurrences)
    by_source = defaultdict(lambda: Counter())
    node_counter = Counter()
    for o in occurrences:
        by_source[str(o.get("source_stem"))][str(o.get("mapping_status"))] += 1
        if o.get("mapping_status") == "ok":
            node_counter[str(o.get("node"))] += 1
    return {
        "summary": {
            "drawing_count": len(batch_items),
            "drawing_run_status_counter": dict(status_counter),
            "occurrence_count": len(occurrences),
            "mapping_status_counter": dict(mapping_status_counter),
            "ok_occurrence_count": sum(1 for o in occurrences if o.get("mapping_status") == "ok"),
            "unique_ok_node_count": len(node_counter),
        },
        "by_source": {k: dict(v) for k, v in sorted(by_source.items())},
        "ok_node_occurrence_counter": dict(sorted(node_counter.items())),
        "lsp_command_checks": [item.lsp_command_check for item in batch_items],
        "batch_items": [asdict(item) for item in batch_items],
    }


def write_review_guide(path: Path, batch_items: list[BatchItem]) -> None:
    lines: list[str] = []
    lines.append("Stage 01 有索引节点批量定位审核说明")
    lines.append("")
    lines.append("目标：先验证 node_4001.py 的索引节点定位逻辑能否泛化到所有大样图。")
    lines.append("")
    for idx, item in enumerate(batch_items, start=1):
        lines.append(f"{idx}. 图纸：{item.source_dxf}")
        lines.append(f"   输出目录：{item.out_dir}")
        lines.append(f"   LSP：{item.lsp}")
        lines.append(f"   调试 DXF：{item.debug_dxf}")
        lines.append("   CAD 审核步骤：")
        lines.append("   1) 打开对应 source_dxf")
        lines.append("   2) APPLOAD 加载上面的 LSP")
        lines.append("   3) 输入 ST_APPLY_NODES")
        lines.append("   4) 检查节点是否复制到索引标记剖切点")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Stage 01 审核版：批量运行 node_4001.py，对所有大样图生成索引节点复制 LSP，先验证有索引节点定位能否泛化。"
    )
    p.add_argument("--node-4001-py", default=DEFAULT_NODE_4001_PY, help="已验证可用的 node_4001.py 路径")
    p.add_argument("--detail-dxf", default=DEFAULT_DETAIL_DXF, help="轻量化节点图库 DXF")
    p.add_argument("--dxf-dir", default=DEFAULT_DXF_DIR, help="大样图所在目录")
    p.add_argument(
        "--dxf-globs",
        default="04.Parital Elevation 2026.03.18_4001-4009.dxf,04.Parital Elevation 2026.03.18_4010-4018.dxf",
        help="逗号分隔的 DXF 文件名或 glob",
    )
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="Stage 01 审核输出目录")
    p.add_argument("--python-exe", default=sys.executable, help="运行 node_4001.py 的 Python")
    p.add_argument("--verbose", action="store_true")
    p.add_argument(
        "--node-4001-extra-args",
        default="",
        help="传给 node_4001.py 的额外参数，使用 | 分隔。例如 --node-4001-extra-args \"--duplicate-placement-tol|30\"",
    )
    return p


def main() -> None:
    args = build_arg_parser().parse_args()
    node_4001_py = Path(args.node_4001_py)
    detail_dxf = Path(args.detail_dxf)
    dxf_dir = Path(args.dxf_dir)
    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    if not node_4001_py.exists():
        raise SystemExit(f"node_4001.py 不存在: {node_4001_py}")
    if not detail_dxf.exists():
        raise SystemExit(f"detail_dxf 不存在: {detail_dxf}")
    if not dxf_dir.exists():
        raise SystemExit(f"dxf_dir 不存在: {dxf_dir}")

    dxfs = resolve_dxfs(dxf_dir, args.dxf_globs)
    if not dxfs:
        raise SystemExit(f"没有匹配到 DXF: {args.dxf_globs}")

    extra_args = [x for x in str(args.node_4001_extra_args).split("|") if x]

    batch_items: list[BatchItem] = []
    for dxf in dxfs:
        batch_items.append(
            run_one(
                python_exe=args.python_exe,
                node_4001_py=node_4001_py,
                detail_dxf=detail_dxf,
                target_dxf=dxf,
                out_root=out_root,
                extra_args=extra_args,
                verbose=args.verbose,
            )
        )

    occurrences = merge_occurrences(batch_items)
    report = make_report(batch_items, occurrences)

    write_json(out_root / "stage_01_all_indexed_node_occurrences.json", occurrences)
    write_json(out_root / "stage_01_all_indexed_node_occurrences_report.json", report)
    write_json(out_root / "stage_01_lsp_manifest.json", [asdict(item) for item in batch_items])
    write_json(out_root / "stage_01_lsp_command_check.json", [item.lsp_command_check for item in batch_items])
    write_review_guide(out_root / "stage_01_review_guide.txt", batch_items)

    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("\n输出目录:", out_root)
    print("审核说明:", out_root / "stage_01_review_guide.txt")
    print("LSP 命令检查:", out_root / "stage_01_lsp_command_check.json")
    print("CAD 中先 APPLOAD 对应 LSP，再输入 ST_APPLY_NODES。")


if __name__ == "__main__":
    main()
