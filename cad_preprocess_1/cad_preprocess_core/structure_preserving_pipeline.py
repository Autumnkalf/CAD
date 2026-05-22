from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import ezdxf

GEOM_TYPES = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE", "HATCH"}
LINELIKE_GEOM_TYPES = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE"}
TEXTLIKE_TYPES = {
    "TEXT",
    "MTEXT",
    "DIMENSION",
    "LEADER",
    "MULTILEADER",
    "MLEADER",
    "ATTRIB",
    "ATTDEF",
    "SEQEND",
    "TABLE",
    "WIPEOUT",
}
TEXT_ID_LAYERS = {"WZ", "材料编号"}
FRAME_DROP_LINETYPES = {
    "CENTER",
    "CENTER2",
    "HIDDEN",
    "HIDDEN2",
    "DIVIDE",
    "MITTE2",
    "ACAD_ISO07W100",
    "DASHED",
}


@dataclass
class Config:
    root_layer: str = "BZ"
    marker_root_layer: str = "xx"
    keep_top_root_geom: bool = True
    keep_hatch: bool = False
    save_stage: bool = False
    no_cleanup: bool = False
    verbose: bool = False

    keep_frame_info: bool = True
    frame_keep_layers: set[str] = field(default_factory=lambda: {"0"})

    top_insert_passthrough_layers: set[str] = field(
        default_factory=lambda: {
            "REV",
            "REV_A",
        }
    )

    root_block_blacklist: set[str] = field(
        default_factory=lambda: {
            "20251126.19280376",
            "室内标志",
            "hickory Revision History",
        }
    )
    root_block_name_contains_blacklist: set[str] = field(
        default_factory=lambda: {
            "TITLE",
            "BORDER",
            "TABLE",
            "标志",
            "图签",
            "说明",
        }
    )

    drop_layers: set[str] = field(
        default_factory=lambda: {
            "REV",
            "REV_A",
            "S-DIM",
            "DIM",
            "DEFPOINTS",
            "CENTER",
            "SEAL",
            "JIAO",
            "INSUL",
            "GLAZING",
            "USER-F",
            "XX",
            "REN",
            "SCREW",
            "ZX",
            "TC",
        }
    )

    nested_block_blacklist: set[str] = field(
        default_factory=lambda: {
            "20251126.19280376",
            "hickory Revision History",
        }
    )
    nested_block_name_contains_blacklist: set[str] = field(
        default_factory=lambda: {
            "TITLE",
            "BORDER",
            "TABLE",
            "说明",
            "图签",
        }
    )

    # 最终白名单
    nested_keep_geom_layers: set[str] = field(
        default_factory=lambda: {
            "XC-J",
            "USER",
            "STEEL-CONTOUR",
            "PMI-DIE",
            "MS-TO",
            "MS-J",
            "LB",
            "GC",
            "WZ",
            "材料编号",
        }
    )

    protected_block_names: set[str] = field(
        default_factory=lambda: {
            "A$C095D1121",
            "尺寸分格点",
        }
    )

    min_length: float = 0.0
    dedup_tol: float = 0.0
    snap_tol: float = 0.0
    purge_unused_layers: bool = False


def upper(value) -> str:
    return str(value).upper() if value is not None else ""


def parse_csv_set(text: str) -> set[str]:
    if not text:
        return set()
    return {item.strip() for item in str(text).split(",") if item.strip()}


def parse_bool_text_set(text: str) -> set[str]:
    return {upper(x) for x in parse_csv_set(text)}


def log(msg: str, cfg: Config):
    if cfg.verbose:
        print(msg)


def is_geom(entity, keep_hatch: bool = False) -> bool:
    t = upper(entity.dxftype())
    if keep_hatch:
        return t in GEOM_TYPES
    return t in LINELIKE_GEOM_TYPES


def is_linelike_geom(entity) -> bool:
    return upper(entity.dxftype()) in LINELIKE_GEOM_TYPES


def entity_linetype(e) -> str:
    return upper(e.dxf.get("linetype", "BYLAYER"))


def count_layout_entities(layout) -> dict:
    c = Counter()
    for e in layout:
        if e.is_alive:
            c[upper(e.dxftype())] += 1
    return dict(c)


def name_matches_blacklist(name: str, exacts: Iterable[str], contains_set: Iterable[str]) -> bool:
    name_u = upper(name)
    exacts_u = {upper(x) for x in exacts}
    contains_u = {upper(x) for x in contains_set}
    if name_u in exacts_u:
        return True
    for token in contains_u:
        if token and token in name_u:
            return True
    return False


def line_length(e) -> float | None:
    t = upper(e.dxftype())
    try:
        if t == "LINE":
            s = e.dxf.start
            p = e.dxf.end
            return math.hypot(p[0] - s[0], p[1] - s[1])
        if t == "LWPOLYLINE":
            pts = list(e.get_points("xy"))
            if len(pts) < 2:
                return 0.0
            total = 0.0
            for i in range(len(pts) - 1):
                total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
            if e.closed:
                total += math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
            return total
        if t == "POLYLINE":
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
            if len(pts) < 2:
                return 0.0
            total = 0.0
            for i in range(len(pts) - 1):
                total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
            return total
    except Exception:
        return None
    return None


def delete_non_root_modelspace_entities(msp, cfg: Config) -> dict:

    stats = Counter()
    kept_root_block_names = Counter()
    kept_frame_block_names = Counter()
    kept_protected_block_names = Counter()

    root_layer_u = upper(cfg.root_layer)
    marker_root_layer_u = upper(cfg.marker_root_layer)
    frame_keep_layers_u = {upper(x) for x in cfg.frame_keep_layers}
    keep_layers_u = {upper(x) for x in cfg.nested_keep_geom_layers}
    protected_blocks_u = {upper(x) for x in cfg.protected_block_names}
    passthrough_layers_u = {upper(x) for x in cfg.top_insert_passthrough_layers}

    for e in list(msp):
        if not e.is_alive:
            continue

        t = upper(e.dxftype())
        layer = upper(e.dxf.get("layer", ""))
        keep = False

        # 保护定位标记块
        if t == "INSERT":
            name = upper(e.dxf.get("name", ""))
            if name in protected_blocks_u or layer == marker_root_layer_u:
                keep = True
                kept_protected_block_names[f"{layer}:{name}"] += 1

        # 顶层 REV / REV_A 上的块引用先放行
        if not keep and t == "INSERT" and layer in passthrough_layers_u:
            keep = True
            kept_root_block_names[f"{layer}:{upper(e.dxf.get('name', ''))}"] += 1

        # 顶层 BZ 根块
        if not keep and layer == root_layer_u:
            if t == "INSERT":
                name = e.dxf.get("name", "")
                if not name_matches_blacklist(name, cfg.root_block_blacklist, cfg.root_block_name_contains_blacklist):
                    keep = True
                    kept_root_block_names[f"{layer}:{upper(name)}"] += 1
            elif cfg.keep_top_root_geom and is_linelike_geom(e):
                keep = True

        # 顶层白名单层
        if not keep and layer in keep_layers_u:
            if layer in TEXT_ID_LAYERS:
                if t in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"} or t == "INSERT":
                    keep = True
                else:
                    stats[f"drop_text_layer_non_text:{layer}:{t}"] += 1
            else:
                if is_linelike_geom(e) or t == "INSERT" or (cfg.keep_hatch and t == "HATCH"):
                    keep = True
                else:
                    stats[f"drop_whitelist_non_geom:{layer}:{t}"] += 1

        # 图框 0 层
        if not keep and cfg.keep_frame_info and layer in frame_keep_layers_u:
            if t == "INSERT":
                keep = True
                kept_frame_block_names[f"{layer}:{upper(e.dxf.get('name', ''))}"] += 1
            elif t in TEXTLIKE_TYPES:
                stats["drop_frame_top_annotation"] += 1
            elif is_linelike_geom(e):
                # 顶层 0 层虚线直接删
                if entity_linetype(e) in FRAME_DROP_LINETYPES:
                    stats[f"drop_frame_top_dash:{entity_linetype(e)}:{t}"] += 1
                else:
                    keep = True
            elif t == "HATCH" and cfg.keep_hatch:
                keep = True
            else:
                stats[f"drop_frame_top_other:{t}"] += 1

        if keep:
            stats[f"keep:{layer}:{t}"] += 1
            continue

        try:
            msp.delete_entity(e)
            stats[f"delete:{layer}:{t}"] += 1
        except Exception:
            stats[f"delete_failed:{layer}:{t}"] += 1

    msp.purge()
    return {
        "stats": dict(stats),
        "kept_root_block_names": dict(kept_root_block_names),
        "kept_frame_block_names": dict(kept_frame_block_names),
        "kept_protected_block_names": dict(kept_protected_block_names),
    }


def collect_referenced_block_names_from_modelspace(msp) -> set[str]:
    names = set()
    for e in msp:
        if e.is_alive and upper(e.dxftype()) == "INSERT":
            names.add(upper(e.dxf.get("name", "")))
    return names


def expand_block_closure(doc, seed_names: Iterable[str]) -> set[str]:
    todo = [upper(x) for x in seed_names if x]
    seen = set()

    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            block = doc.blocks.get(name)
        except Exception:
            continue
        if block is None:
            continue
        for e in block:
            if not e.is_alive:
                continue
            if upper(e.dxftype()) == "INSERT":
                child = upper(e.dxf.get("name", ""))
                if child and child not in seen:
                    todo.append(child)
    return seen


def sanitize_block(block, cfg: Config, is_frame_block: bool = False) -> dict:
    removed = Counter()
    kept = Counter()

    block_name = upper(block.name)
    protected_blocks_u = {upper(x) for x in cfg.protected_block_names}
    drop_layers_u = {upper(x) for x in cfg.drop_layers}
    keep_layers_u = {upper(x) for x in cfg.nested_keep_geom_layers}
    frame_layers_u = {upper(x) for x in cfg.frame_keep_layers}
    nested_block_blacklist_u = {upper(x) for x in cfg.nested_block_blacklist}
    nested_contains_u = {upper(x) for x in cfg.nested_block_name_contains_blacklist}

    in_protected_block = block_name in protected_blocks_u

    for e in list(block):
        if not e.is_alive:
            continue

        t = upper(e.dxftype())
        layer = upper(e.dxf.get("layer", ""))
        ltype = entity_linetype(e)

        # 保护块：只保留核心图元和子块
        if in_protected_block:
            if t in TEXTLIKE_TYPES:
                block.delete_entity(e)
                removed[f"protected_drop_text:{t}"] += 1
                continue
            if t == "INSERT":
                kept["PROTECTED_INSERT"] += 1
                continue
            if is_geom(e, keep_hatch=True):
                kept[f"PROTECTED_{t}"] += 1
                continue
            block.delete_entity(e)
            removed[f"protected_drop_other:{t}"] += 1
            continue

        # 图框块：只保留 0 层图框信息，同时也允许保留白名单层内容
        if is_frame_block:
            if t in TEXTLIKE_TYPES:
                block.delete_entity(e)
                removed[f"frame_text:{t}"] += 1
                continue

            if t == "INSERT":
                name = upper(e.dxf.get("name", ""))
                if name in protected_blocks_u:
                    kept["FRAME_KEEP_PROTECTED_INSERT"] += 1
                    continue
                if name_matches_blacklist(name, nested_block_blacklist_u, nested_contains_u):
                    block.delete_entity(e)
                    removed[f"frame_drop_black_insert:{name}"] += 1
                    continue
                # 图框块里，其它 insert 留下，子块后续仍会净化
                kept["FRAME_INSERT"] += 1
                continue

            if layer in keep_layers_u:
                if layer in TEXT_ID_LAYERS:
                    if t in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
                        kept[f"FRAME_KEEP_TEXT_ID:{layer}:{t}"] += 1
                        continue
                    block.delete_entity(e)
                    removed[f"frame_drop_text_layer_non_text:{layer}:{t}"] += 1
                    continue
                if is_linelike_geom(e):
                    kept[f"FRAME_KEEP_GEOM:{layer}:{t}"] += 1
                    continue
                if t == "HATCH" and cfg.keep_hatch:
                    kept[f"FRAME_KEEP_HATCH:{layer}"] += 1
                    continue
                block.delete_entity(e)
                removed[f"frame_drop_whitelist_non_geom:{layer}:{t}"] += 1
                continue

            if layer in frame_layers_u:
                if is_linelike_geom(e):
                    if ltype in FRAME_DROP_LINETYPES:
                        block.delete_entity(e)
                        removed[f"frame_drop_dash:{ltype}:{t}"] += 1
                        continue
                    kept[f"FRAME_{t}"] += 1
                    continue
                if t == "HATCH" and cfg.keep_hatch:
                    kept["FRAME_HATCH"] += 1
                    continue
                block.delete_entity(e)
                removed[f"frame_drop_non_geom:{layer}:{t}"] += 1
                continue

            if layer in drop_layers_u:
                block.delete_entity(e)
                removed[f"frame_drop_layer:{layer}:{t}"] += 1
                continue

            block.delete_entity(e)
            removed[f"frame_drop_other:{layer}:{t}"] += 1
            continue

        # 普通节点块
        if t in TEXTLIKE_TYPES:
            # 编号层例外保留文字
            if layer in TEXT_ID_LAYERS and t in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
                kept[f"KEEP_TEXT_ID:{layer}:{t}"] += 1
                continue
            block.delete_entity(e)
            removed[f"drop_text:{layer}:{t}"] += 1
            continue

        if t == "INSERT":
            name = upper(e.dxf.get("name", ""))
            if name in protected_blocks_u:
                kept["KEEP_PROTECTED_SUBBLOCK"] += 1
                continue
            if name_matches_blacklist(name, nested_block_blacklist_u, nested_contains_u):
                block.delete_entity(e)
                removed[f"drop_black_insert:{name}"] += 1
                continue
            # 其他 insert 保留，递归后按子块内部层再净化
            kept["INSERT"] += 1
            continue

        if layer in drop_layers_u:
            block.delete_entity(e)
            removed[f"drop_layer:{layer}:{t}"] += 1
            continue

        if layer in TEXT_ID_LAYERS:
            block.delete_entity(e)
            removed[f"drop_non_text_in_text_layer:{layer}:{t}"] += 1
            continue

        if layer in keep_layers_u:
            if is_linelike_geom(e):
                kept[f"KEEP_GEOM:{layer}:{t}"] += 1
                continue
            if t == "HATCH" and cfg.keep_hatch:
                kept[f"KEEP_HATCH:{layer}"] += 1
                continue
            block.delete_entity(e)
            removed[f"drop_whitelist_non_geom:{layer}:{t}"] += 1
            continue

        # 普通节点块里的 0 层不保留，用户最终规则只保留图框 0 层
        if layer == "0":
            block.delete_entity(e)
            removed[f"drop_zero_non_frame:{t}"] += 1
            continue

        if t == "HATCH":
            block.delete_entity(e)
            removed["drop_hatch"] += 1
            continue

        block.delete_entity(e)
        removed[f"drop_other:{layer}:{t}"] += 1

    block.purge()
    return {"removed": dict(removed), "kept": dict(kept)}


def sanitize_referenced_blocks(doc, referenced, cfg: Config, frame_closure: set[str]) -> dict:
    stats = {}
    frame_closure_u = {upper(x) for x in frame_closure}

    for name in sorted({upper(x) for x in referenced}):
        try:
            block = doc.blocks.get(name)
        except Exception:
            continue
        if block is None:
            continue
        stats[name] = sanitize_block(block, cfg, is_frame_block=(name in frame_closure_u))
    return stats


def dedup_modelspace_lines(msp, tol: float) -> int:
    if tol <= 0:
        return 0
    seen = set()
    removed = 0
    for e in list(msp):
        if not e.is_alive or upper(e.dxftype()) != "LINE":
            continue
        s = e.dxf.start
        p = e.dxf.end
        q1 = (round(s[0] / tol), round(s[1] / tol))
        q2 = (round(p[0] / tol), round(p[1] / tol))
        key = tuple(sorted((q1, q2))) + (upper(e.dxf.get("layer", "")),)
        if key in seen:
            msp.delete_entity(e)
            removed += 1
        else:
            seen.add(key)
    msp.purge()
    return removed


def remove_short_modelspace_entities(msp, min_length: float) -> int:
    if min_length <= 0:
        return 0
    removed = 0
    for e in list(msp):
        if not e.is_alive or not is_linelike_geom(e):
            continue
        L = line_length(e)
        if L is not None and L < min_length:
            msp.delete_entity(e)
            removed += 1
    msp.purge()
    return removed


def run_pipeline(cfg: Config, input_path: Path, output_path: Path) -> dict:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.readfile(str(input_path))
    msp = doc.modelspace()
    report: dict = {
        "input": str(input_path),
        "output": str(output_path),
        "config": {
            "root_layer": cfg.root_layer,
            "marker_root_layer": cfg.marker_root_layer,
            "keep_top_root_geom": cfg.keep_top_root_geom,
            "keep_hatch": cfg.keep_hatch,
            "keep_frame_info": cfg.keep_frame_info,
            "frame_keep_layers": sorted(cfg.frame_keep_layers),
            "drop_layers": sorted(cfg.drop_layers),
            "root_block_blacklist": sorted(cfg.root_block_blacklist),
            "root_block_name_contains_blacklist": sorted(cfg.root_block_name_contains_blacklist),
            "nested_block_blacklist": sorted(cfg.nested_block_blacklist),
            "nested_block_name_contains_blacklist": sorted(cfg.nested_block_name_contains_blacklist),
            "nested_keep_geom_layers": sorted(cfg.nested_keep_geom_layers),
            "protected_block_names": sorted(cfg.protected_block_names),
            "min_length": cfg.min_length,
            "snap_tol": cfg.snap_tol,
            "dedup_tol": cfg.dedup_tol,
            "purge_unused_layers": cfg.purge_unused_layers,
        },
        "before_modelspace_entity_counter": count_layout_entities(msp),
    }

    top = delete_non_root_modelspace_entities(msp, cfg)
    report["top_filter"] = top
    log(f"[top-filter] kept roots: {top['kept_root_block_names']}", cfg)

    seed_names = collect_referenced_block_names_from_modelspace(msp)
    seed_names |= {upper(x) for x in cfg.protected_block_names}
    frame_seed_names = {
        key.split(":", 1)[1]
        for key in top.get("kept_frame_block_names", {}).keys()
        if ":" in key and key.split(":", 1)[1]
    }
    frame_seed_names |= {
        key.split(":", 1)[1]
        for key in top.get("kept_protected_block_names", {}).keys()
        if ":" in key and key.split(":", 1)[1]
    }

    referenced = expand_block_closure(doc, seed_names)
    frame_closure = expand_block_closure(doc, frame_seed_names)
    report["referenced_blocks"] = sorted(referenced)
    report["frame_closure"] = sorted(frame_closure)

    sanitize_stats = sanitize_referenced_blocks(doc, referenced, cfg, frame_closure=frame_closure)
    report["sanitize_blocks"] = sanitize_stats

    report["before_stage_modelspace_entity_counter"] = count_layout_entities(msp)
    if cfg.save_stage:
        stage_path = output_path.with_name(output_path.stem + "_stage.dxf")
        doc.saveas(str(stage_path))
        report["stage_output"] = str(stage_path)

    cleanup_stats = {}
    if not cfg.no_cleanup:
        cleanup_stats["removed_short"] = remove_short_modelspace_entities(msp, cfg.min_length)
        cleanup_stats["dedup_lines"] = dedup_modelspace_lines(msp, cfg.dedup_tol)
    report["cleanup"] = cleanup_stats

    report["before_layer_purge_modelspace_entity_counter"] = count_layout_entities(msp)
    report["layer_purge_stats"] = {
        "removed": [],
        "failed": [],
        "skipped": True,
    }

    doc.saveas(str(output_path))
    report["after_modelspace_entity_counter"] = count_layout_entities(msp)

    report_path = output_path.with_suffix(".json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[save] {output_path}", cfg)
    log(f"[report] {report_path}", cfg)
    return report


def build_arg_parser():
    p = argparse.ArgumentParser()
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=True)

    p.add_argument("--root-layer", default="BZ")
    p.add_argument("--marker-root-layer", default="xx")
    p.add_argument("--root-block-blacklist", default="20251126.19280376,hickory Revision History,室内标志")
    p.add_argument("--root-block-name-contains-blacklist", default="TITLE,BORDER,TABLE,标志,图签,说明")

    p.add_argument("--drop-layers", default="REV,REV_A,S-DIM,DIM,DEFPOINTS,CENTER,SEAL,JIAO,INSUL,GLAZING,USER-F,XX,REN,SCREW,ZX,TC")
    p.add_argument("--nested-block-blacklist", default="20251126.19280376,hickory Revision History")
    p.add_argument("--nested-block-name-contains-blacklist", default="TITLE,BORDER,TABLE,说明,图签")
    p.add_argument("--nested-keep-geom-layers", default="XC-J,WZ,USER,Steel-Contour,PMI-Die,MS-TO,MS-J,LB,GC,材料编号")
    p.add_argument("--protected-block-names", default="A$C095D1121,尺寸分格点")

    p.add_argument("--keep-top-root-geom", action="store_true", default=True)
    p.add_argument("--keep-frame-info", action="store_true", default=True)
    p.add_argument("--frame-keep-layers", default="0")
    p.add_argument("--top-insert-passthrough-layers", default="REV,REV_A")
    p.add_argument("--keep-hatch", action="store_true")
    p.add_argument("--save-stage", action="store_true")
    p.add_argument("--no-cleanup", action="store_true")
    p.add_argument("--verbose", action="store_true")

    p.add_argument("--min-length", type=float, default=0.0)
    p.add_argument("--snap-tol", type=float, default=0.0)
    p.add_argument("--dedup-tol", type=float, default=0.0)
    p.add_argument("--purge-unused-layers", action="store_true")
    return p


def main():
    args = build_arg_parser().parse_args()
    cfg = Config(
        top_insert_passthrough_layers=parse_csv_set(args.top_insert_passthrough_layers),
        root_layer=args.root_layer,
        marker_root_layer=args.marker_root_layer,
        keep_top_root_geom=args.keep_top_root_geom,
        keep_hatch=args.keep_hatch,
        keep_frame_info=args.keep_frame_info,
        frame_keep_layers=parse_csv_set(args.frame_keep_layers),
        save_stage=args.save_stage,
        no_cleanup=args.no_cleanup,
        verbose=args.verbose,
        root_block_blacklist=parse_csv_set(args.root_block_blacklist),
        root_block_name_contains_blacklist=parse_bool_text_set(args.root_block_name_contains_blacklist),
        drop_layers=parse_csv_set(args.drop_layers),
        nested_block_blacklist=parse_csv_set(args.nested_block_blacklist),
        nested_block_name_contains_blacklist=parse_bool_text_set(args.nested_block_name_contains_blacklist),
        nested_keep_geom_layers=parse_csv_set(args.nested_keep_geom_layers),
        protected_block_names=parse_csv_set(args.protected_block_names),
        min_length=args.min_length,
        snap_tol=args.snap_tol,
        dedup_tol=args.dedup_tol,
        purge_unused_layers=args.purge_unused_layers,
    )
    run_pipeline(cfg, Path(args.input), Path(args.output))


if __name__ == "__main__":
    main()
