from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import ezdxf
except ImportError as exc:
    raise SystemExit("请先安装 ezdxf: pip install ezdxf") from exc


DEFAULT_MATERIAL_PREFIXES = ("SG", "VG", "AL")
DEFAULT_MATERIAL_EXTRA_LAYERS = ("xx",)
DEFAULT_EDGE_MATERIAL_LAYERS = ("xx",)
DEFAULT_MATERIAL_EXCLUDE_LAYERS = (
    "USER-F", "JIAO", "TC", "TC1", "SEAL", "pj",
    "型材填充", "A-DETL-GENF-2", "PMI-Die", "XC", "XC-J",
)


def upper(value: Any) -> str:
    return str(value).upper() if value is not None else ""


def norm_layer(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def layer_key(value: Any) -> str:
    return upper(norm_layer(value))


def parse_csv_list(text: str | None) -> list[str]:
    if not text:
        return []
    return [item.strip() for item in str(text).split(",") if item.strip()]


def parse_csv_tuple(text: str | None, fallback: tuple[str, ...]) -> tuple[str, ...]:
    items = parse_csv_list(text)
    return tuple(items) if items else fallback


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class BBox:
    minx: float
    miny: float
    maxx: float
    maxy: float

    @property
    def width(self) -> float:
        return self.maxx - self.minx

    @property
    def height(self) -> float:
        return self.maxy - self.miny

    @property
    def center(self) -> tuple[float, float]:
        return ((self.minx + self.maxx) / 2.0, (self.miny + self.maxy) / 2.0)

    def to_list(self) -> list[float]:
        return [self.minx, self.miny, self.maxx, self.maxy]


@dataclass
class MaterialRegion:
    id: int
    layer: str
    bbox: BBox
    center: tuple[float, float]
    handle: str


@dataclass
class RuleCandidate:
    rule_key: str
    relation: str
    materials: list[str]
    locator_type: str
    edge_sides: list[str]
    recommended_nodes: list[dict[str, Any]]
    auto_usable: bool
    rule_quality: str


@dataclass
class Config:
    elevation_dxf: Path
    rule_json: Path
    out_dir: Path
    material_layer_prefixes: tuple[str, ...]
    material_extra_layers: tuple[str, ...]
    material_exclude_layers: tuple[str, ...]
    edge_material_layers: tuple[str, ...]
    include_all_hatch_layers: bool
    use_review_rules: bool
    rule_mode: str
    include_conflict_rules: bool
    min_overlap_abs: float
    min_overlap_ratio: float
    max_boundary_gap: float
    merge_tolerance: float
    max_candidates_per_rule: int
    debug_radius: float
    make_debug_dxf: bool
    verbose: bool


def is_material_layer(layer: str, cfg: Config) -> bool:
    layer_clean = norm_layer(layer)
    layer_u = upper(layer_clean)
    if not layer_u:
        return False
    if layer_u in {layer_key(x) for x in cfg.material_exclude_layers}:
        return False
    if cfg.include_all_hatch_layers:
        return True
    if layer_u in {layer_key(x) for x in cfg.material_extra_layers}:
        return True
    prefixes = tuple(upper(x) for x in cfg.material_layer_prefixes if str(x).strip())
    if any(layer_u.startswith(p) for p in prefixes):
        return True
    material_words = ("GLASS", "SPANDREL", "ALUM", "PANEL")
    return any(word in layer_u for word in material_words)


def edge_sides_for(relation: str, materials: list[str], edge_layers: set[str]) -> list[str]:
    out: list[str] = []
    if len(materials) < 2:
        return out
    a, b = layer_key(materials[0]), layer_key(materials[1])
    if relation == "left_right":
        if a in edge_layers:
            out.append("left")
        if b in edge_layers:
            out.append("right")
    elif relation == "top_bottom":
        if a in edge_layers:
            out.append("top")
        if b in edge_layers:
            out.append("bottom")
    return out


def safe_pair(value: Any) -> tuple[float, float] | None:
    try:
        return (float(value[0]), float(value[1]))
    except Exception:
        return None


def points_bbox(points: list[tuple[float, float]]) -> BBox | None:
    if not points:
        return None
    return BBox(
        min(p[0] for p in points),
        min(p[1] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )


def edge_points(edge: Any, arc_steps: int = 16) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    try:
        if hasattr(edge, "start") and hasattr(edge, "end"):
            s = safe_pair(edge.start)
            e = safe_pair(edge.end)
            if s:
                pts.append(s)
            if e:
                pts.append(e)
            return pts
    except Exception:
        pass
    try:
        edge_type = upper(getattr(edge, "EDGE_TYPE", ""))
        if edge_type == "ARC":
            center = safe_pair(edge.center)
            radius = float(edge.radius)
            start_angle = math.radians(float(edge.start_angle))
            end_angle = math.radians(float(edge.end_angle))
            if center is None:
                return pts
            if end_angle < start_angle:
                end_angle += math.tau
            for i in range(arc_steps + 1):
                t = start_angle + (end_angle - start_angle) * i / arc_steps
                pts.append((center[0] + radius * math.cos(t), center[1] + radius * math.sin(t)))
            return pts
    except Exception:
        pass
    for attr in ("control_points", "fit_points", "points"):
        try:
            values = getattr(edge, attr, None)
            if values:
                for p in values:
                    q = safe_pair(p)
                    if q:
                        pts.append(q)
                if pts:
                    return pts
        except Exception:
            pass
    return pts


def hatch_points(hatch: Any) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    try:
        for path in hatch.paths:
            vertices = getattr(path, "vertices", None)
            if vertices:
                for vertex in vertices:
                    p = safe_pair(vertex)
                    if p:
                        pts.append(p)
            edges = getattr(path, "edges", None)
            if edges:
                for edge in edges:
                    pts.extend(edge_points(edge))
    except Exception:
        pass
    return pts


def entity_layer(e: Any) -> str:
    try:
        return str(e.dxf.get("layer", ""))
    except Exception:
        return ""


def entity_handle(e: Any) -> str:
    try:
        return str(e.dxf.handle)
    except Exception:
        return ""


def inherit_layer(child_layer: str, parent_layer: str) -> str:
    if upper(child_layer) == "0" and parent_layer:
        return parent_layer
    return child_layer


def set_entity_layer_safe(e: Any, layer: str) -> Any:
    try:
        if layer:
            e.dxf.layer = layer
    except Exception:
        pass
    return e


def iter_entity_flat_recursive(e: Any, parent_layer: str = "", depth: int = 0, max_depth: int = 12):
    if not getattr(e, "is_alive", True):
        return
    t = upper(e.dxftype())
    raw_layer = entity_layer(e)
    effective_layer = inherit_layer(raw_layer, parent_layer)
    if t == "INSERT":
        if depth >= max_depth:
            return
        try:
            for ve in e.virtual_entities():
                if upper(ve.dxftype()) in {"ATTDEF", "ATTRIB", "TEXT", "MTEXT"}:
                    continue
                ve_layer = inherit_layer(entity_layer(ve), effective_layer)
                ve = set_entity_layer_safe(ve, ve_layer)
                yield from iter_entity_flat_recursive(ve, effective_layer, depth + 1, max_depth)
        except Exception:
            return
        return
    yield set_entity_layer_safe(e, effective_layer)


def iter_modelspace_entities_flat(doc: Any):
    for e in doc.modelspace():
        yield from iter_entity_flat_recursive(e, parent_layer="", depth=0, max_depth=12)


def extract_material_regions(dxf_path: Path, cfg: Config) -> tuple[list[MaterialRegion], dict[str, Any]]:
    doc = ezdxf.readfile(dxf_path)
    regions: list[MaterialRegion] = []
    all_counter: Counter[str] = Counter()
    material_counter: Counter[str] = Counter()
    skipped_small = 0
    rid = 0
    for e in iter_modelspace_entities_flat(doc):
        if upper(e.dxftype()) != "HATCH":
            continue
        layer = norm_layer(entity_layer(e))
        all_counter[layer] += 1
        if not is_material_layer(layer, cfg):
            continue
        pts = hatch_points(e)
        bbox = points_bbox(pts)
        if bbox is None:
            continue
        if bbox.width < 10.0 or bbox.height < 10.0:
            skipped_small += 1
            continue
        rid += 1
        material_counter[layer] += 1
        regions.append(MaterialRegion(
            id=rid,
            layer=layer,
            bbox=bbox,
            center=bbox.center,
            handle=entity_handle(e),
        ))
    catalog = {
        "all_hatch_layer_count": len(all_counter),
        "material_layer_count": len(material_counter),
        "material_region_count": len(regions),
        "skipped_small_hatch_count": skipped_small,
        "all_hatch_layer_counter": dict(sorted(all_counter.items())),
        "material_layer_counter": dict(sorted(material_counter.items())),
        "material_layers": sorted(material_counter.keys()),
    }
    return regions, catalog


def normalize_rule_entry(rule_key: str, row: dict[str, Any], cfg: Config) -> RuleCandidate | None:
    relation = str(row.get("relation") or "")
    if relation not in {"left_right", "top_bottom"}:
        return None
    materials = [norm_layer(x) for x in row.get("materials") or row.get("glass_pair") or []]
    if len(materials) != 2:
        return None
    auto_usable = bool(row.get("auto_usable", False))
    raw_quality = str(row.get("rule_quality") or ("high_confidence" if auto_usable else "review"))
    q_lower = raw_quality.lower()

    # Rule loading policy:
    # auto: only high-confidence automatic rules.
    # auto_review: automatic rules plus non-conflict review rules, usually single_support_review.
    # all_indexed: every rule built from indexed detail drawings, including conflict_review.
    mode = (cfg.rule_mode or "auto").lower()
    if mode == "auto":
        if not auto_usable:
            return None
    elif mode == "auto_review":
        if ("conflict" in q_lower) and not cfg.include_conflict_rules:
            return None
    elif mode == "all_indexed":
        pass
    else:
        if not auto_usable:
            return None

    recs = row.get("recommended_nodes") or []
    if not isinstance(recs, list) or not recs:
        node = row.get("recommended_node") or row.get("node")
        if node:
            recs = [{"recommended_node": node, "node": node, "support_count": row.get("support_count", 0)}]
    if not recs:
        return None
    # Keep the strongest recommendation first. The original JSON usually already
    # follows this order, but sorting makes downstream behaviour stable.
    def rec_rank(r: dict[str, Any]) -> tuple[float, float, str]:
        return (
            float(r.get("support_count") or 0),
            float(r.get("mean_confidence") or 0),
            str(r.get("recommended_node") or r.get("node") or ""),
        )
    recs = sorted([r for r in recs if isinstance(r, dict)], key=rec_rank, reverse=True)
    edge_layers = {layer_key(x) for x in cfg.edge_material_layers}
    locator_type = str(row.get("locator_type") or "")
    if locator_type in {"two_material_boundary", "two_glass_boundary", ""}:
        locator_type = "material_material_boundary"
    edge_sides = row.get("edge_sides") if isinstance(row.get("edge_sides"), list) else []
    if any(layer_key(x) in edge_layers for x in materials):
        locator_type = "edge_material_boundary"
        edge_sides = edge_sides_for(relation, materials, edge_layers)
    return RuleCandidate(
        rule_key=rule_key,
        relation=relation,
        materials=materials,
        locator_type=locator_type,
        edge_sides=[str(x) for x in edge_sides],
        recommended_nodes=recs,
        auto_usable=auto_usable,
        rule_quality=raw_quality,
    )


def load_rules(path: Path, cfg: Config) -> dict[str, RuleCandidate]:
    data = load_json(path)
    rules: dict[str, RuleCandidate] = {}
    if isinstance(data, dict):
        items = data.items()
    elif isinstance(data, list):
        items = [(str(row.get("rule_key") or row.get("glass_pair_key") or ""), row) for row in data if isinstance(row, dict)]
    else:
        items = []
    for key, row in items:
        if not isinstance(row, dict):
            continue
        rule_key = str(row.get("rule_key") or key)
        rc = normalize_rule_entry(rule_key, row, cfg)
        if rc:
            rules[rule_key] = rc
    return rules


def overlap_1d(a0: float, a1: float, b0: float, b1: float) -> tuple[float, float, float]:
    start = max(a0, b0)
    end = min(a1, b1)
    return start, end, max(0.0, end - start)


def enough_overlap(overlap: float, span_a: float, span_b: float, cfg: Config) -> bool:
    if overlap < cfg.min_overlap_abs:
        return False
    denom = max(1.0, min(abs(span_a), abs(span_b)))
    return (overlap / denom) >= cfg.min_overlap_ratio


def candidate_score(gap: float, overlap: float, center_delta: float) -> float:
    return float(gap) + abs(center_delta) * 0.02 - min(overlap, 2500.0) * 0.01


def top_recommended_node(rule: RuleCandidate) -> str:
    if not rule.recommended_nodes:
        return ""
    r = rule.recommended_nodes[0]
    return str(r.get("recommended_node") or r.get("node") or "")


def top_support(rule: RuleCandidate) -> int:
    if not rule.recommended_nodes:
        return 0
    try:
        return int(rule.recommended_nodes[0].get("support_count") or 0)
    except Exception:
        return 0


def top_confidence(rule: RuleCandidate) -> float:
    if not rule.recommended_nodes:
        return 0.0
    try:
        return float(rule.recommended_nodes[0].get("mean_confidence") or 0.0)
    except Exception:
        return 0.0


def add_candidate(
    out: list[dict[str, Any]],
    rule: RuleCandidate,
    relation: str,
    left_or_top: MaterialRegion,
    right_or_bottom: MaterialRegion,
    point: tuple[float, float],
    boundary_gap: float,
    overlap: float,
    score: float,
) -> None:
    out.append({
        "candidate_id": "",
        "point": [round(point[0], 6), round(point[1], 6)],
        "relation": relation,
        "materials": rule.materials,
        "rule_key": rule.rule_key,
        "locator_type": rule.locator_type,
        "edge_sides": rule.edge_sides,
        "recommended_node": top_recommended_node(rule),
        "recommended_nodes": rule.recommended_nodes[:5],
        "rule_quality": rule.rule_quality,
        "auto_usable": rule.auto_usable,
        "top_support_count": top_support(rule),
        "top_mean_confidence": round(top_confidence(rule), 4),
        "boundary_gap": round(boundary_gap, 4),
        "overlap": round(overlap, 4),
        "score": round(score, 4),
        "selected_region_ids": [left_or_top.id, right_or_bottom.id],
        "selected_region_layers": [left_or_top.layer, right_or_bottom.layer],
        "selected_region_bboxes": [left_or_top.bbox.to_list(), right_or_bottom.bbox.to_list()],
        "source": "elevation_material_boundary_match",
    })


def find_boundary_candidates(regions: list[MaterialRegion], rules: dict[str, RuleCandidate], cfg: Config) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    by_minx = sorted(regions, key=lambda r: r.bbox.minx)
    n = len(by_minx)
    for i, left in enumerate(by_minx):
        lb = left.bbox
        j = i + 1
        while j < n and by_minx[j].bbox.minx <= lb.maxx + cfg.max_boundary_gap:
            right = by_minx[j]
            rb = right.bbox
            gap = rb.minx - lb.maxx
            if gap >= -20.0 and gap <= cfg.max_boundary_gap:
                oy0, oy1, oy = overlap_1d(lb.miny, lb.maxy, rb.miny, rb.maxy)
                if enough_overlap(oy, lb.height, rb.height, cfg):
                    key = f"left_right::{left.layer} -> {right.layer}"
                    rule = rules.get(key)
                    if rule:
                        px = (lb.maxx + rb.minx) / 2.0
                        py = (oy0 + oy1) / 2.0
                        sc = candidate_score(gap, oy, left.center[1] - right.center[1])
                        add_candidate(candidates, rule, "left_right", left, right, (px, py), gap, oy, sc)
            j += 1

    by_miny = sorted(regions, key=lambda r: r.bbox.miny)
    n = len(by_miny)
    for i, bottom in enumerate(by_miny):
        bb = bottom.bbox
        j = i + 1
        while j < n and by_miny[j].bbox.miny <= bb.maxy + cfg.max_boundary_gap:
            top = by_miny[j]
            tb = top.bbox
            gap = tb.miny - bb.maxy
            if gap >= -20.0 and gap <= cfg.max_boundary_gap:
                ox0, ox1, ox = overlap_1d(bb.minx, bb.maxx, tb.minx, tb.maxx)
                if enough_overlap(ox, bb.width, tb.width, cfg):
                    # The rule relation stores top first, bottom second.
                    key = f"top_bottom::{top.layer} -> {bottom.layer}"
                    rule = rules.get(key)
                    if rule:
                        px = (ox0 + ox1) / 2.0
                        py = (bb.maxy + tb.miny) / 2.0
                        sc = candidate_score(gap, ox, top.center[0] - bottom.center[0])
                        add_candidate(candidates, rule, "top_bottom", top, bottom, (px, py), gap, ox, sc)
            j += 1
    return candidates


def candidate_rank(c: dict[str, Any]) -> tuple[int, int, float, float]:
    return (
        1 if c.get("auto_usable") else 0,
        int(c.get("top_support_count") or 0),
        float(c.get("top_mean_confidence") or 0.0),
        -float(c.get("score") or 0.0),
    )


def dedupe_candidates(candidates: list[dict[str, Any]], cfg: Config) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    tol = max(cfg.merge_tolerance, 1.0)
    for c in candidates:
        x, y = c["point"]
        key = (
            c["rule_key"],
            int(round(x / tol)),
            int(round(y / tol)),
        )
        old = groups.get(key)
        if old is None or candidate_rank(c) > candidate_rank(old):
            groups[key] = c
    out = list(groups.values())
    out.sort(key=lambda c: (str(c.get("recommended_node") or ""), str(c.get("relation") or ""), c["point"][0], c["point"][1]))

    per_rule_count: Counter[str] = Counter()
    limited: list[dict[str, Any]] = []
    for c in out:
        key = c["rule_key"]
        if per_rule_count[key] >= cfg.max_candidates_per_rule:
            continue
        per_rule_count[key] += 1
        c["candidate_id"] = f"C{len(limited) + 1:05d}_{str(c.get('recommended_node') or 'NODE').replace('/', '_')}"
        limited.append(c)
    return limited


def candidate_debug_layer(c: dict[str, Any]) -> str:
    q = str(c.get("rule_quality") or "").lower()
    if c.get("auto_usable"):
        if c.get("locator_type") == "edge_material_boundary":
            return "ST_AUTO_EDGE"
        return "ST_AUTO_HIGH"
    if "conflict" in q:
        return "ST_REVIEW_CONFLICT"
    if "single" in q:
        return "ST_REVIEW_SINGLE"
    if c.get("locator_type") == "edge_material_boundary":
        return "ST_REVIEW_EDGE"
    return "ST_REVIEW_OTHER"


def make_debug_dxf(path: Path, candidates: list[dict[str, Any]], cfg: Config) -> None:
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    layers = {
        "ST_AUTO_HIGH": 3,
        "ST_AUTO_EDGE": 5,
        "ST_REVIEW_SINGLE": 2,
        "ST_REVIEW_EDGE": 6,
        "ST_REVIEW_CONFLICT": 1,
        "ST_REVIEW_OTHER": 30,
    }
    for name, color in layers.items():
        try:
            doc.layers.add(name, color=color)
        except Exception:
            pass
    for c in candidates:
        x, y = c["point"]
        layer = candidate_debug_layer(c)
        try:
            msp.add_circle((x, y), radius=cfg.debug_radius, dxfattribs={"layer": layer})
            mats = c.get("materials") or ["", ""]
            label = f"{c.get('recommended_node')}\n{c.get('rule_quality')}\n{c.get('relation')}\n{mats[0]} -> {mats[1]}"
            msp.add_text(label, dxfattribs={"height": cfg.debug_radius * 0.65, "layer": layer}).set_placement((x + cfg.debug_radius * 1.3, y + cfg.debug_radius * 1.3))
        except Exception:
            continue
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(path)


def build_report(candidates: list[dict[str, Any]], regions: list[MaterialRegion], rules: dict[str, RuleCandidate], material_catalog: dict[str, Any], cfg: Config) -> dict[str, Any]:
    by_node = Counter(str(c.get("recommended_node") or "") for c in candidates)
    by_rule = Counter(str(c.get("rule_key") or "") for c in candidates)
    by_locator = Counter(str(c.get("locator_type") or "") for c in candidates)
    by_relation = Counter(str(c.get("relation") or "") for c in candidates)
    by_quality = Counter(str(c.get("rule_quality") or "") for c in candidates)
    rule_quality_counter = Counter(r.rule_quality for r in rules.values())
    auto_count = sum(1 for c in candidates if c.get("auto_usable"))
    return {
        "input": {
            "elevation_dxf": str(cfg.elevation_dxf),
            "rule_json": str(cfg.rule_json),
        },
        "output": {
            "candidates_json": str(cfg.out_dir / "stage_05_elevation_auto_node_candidates.json"),
            "report_json": str(cfg.out_dir / "stage_05_elevation_auto_node_candidates_report.json"),
            "debug_dxf": str(cfg.out_dir / "stage_05_elevation_auto_node_candidates_debug.dxf") if cfg.make_debug_dxf else None,
        },
        "config": {
            "material_layer_prefixes": list(cfg.material_layer_prefixes),
            "material_extra_layers": list(cfg.material_extra_layers),
            "edge_material_layers": list(cfg.edge_material_layers),
            "use_review_rules": cfg.use_review_rules,
            "rule_mode": cfg.rule_mode,
            "include_conflict_rules": cfg.include_conflict_rules,
            "min_overlap_abs": cfg.min_overlap_abs,
            "min_overlap_ratio": cfg.min_overlap_ratio,
            "max_boundary_gap": cfg.max_boundary_gap,
            "merge_tolerance": cfg.merge_tolerance,
            "max_candidates_per_rule": cfg.max_candidates_per_rule,
        },
        "counts": {
            "material_region_count": len(regions),
            "loaded_rule_count": len(rules),
            "candidate_count": len(candidates),
            "auto_candidate_count": auto_count,
            "review_candidate_count": len(candidates) - auto_count,
        },
        "candidate_counter_by_node": dict(sorted(by_node.items())),
        "candidate_counter_by_locator_type": dict(sorted(by_locator.items())),
        "candidate_counter_by_relation": dict(sorted(by_relation.items())),
        "candidate_counter_by_rule_quality": dict(sorted(by_quality.items())),
        "loaded_rule_counter_by_quality": dict(sorted(rule_quality_counter.items())),
        "top_rule_counter": dict(by_rule.most_common(50)),
        "material_catalog": material_catalog,
    }


def run(cfg: Config) -> dict[str, Any]:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    rules = load_rules(cfg.rule_json, cfg)
    regions, material_catalog = extract_material_regions(cfg.elevation_dxf, cfg)
    raw_candidates = find_boundary_candidates(regions, rules, cfg)
    candidates = dedupe_candidates(raw_candidates, cfg)
    out_candidates = cfg.out_dir / "stage_05_elevation_auto_node_candidates.json"
    out_report = cfg.out_dir / "stage_05_elevation_auto_node_candidates_report.json"
    out_debug = cfg.out_dir / "stage_05_elevation_auto_node_candidates_debug.dxf"
    report = build_report(candidates, regions, rules, material_catalog, cfg)
    write_json(out_candidates, candidates)
    write_json(out_report, report)
    if cfg.make_debug_dxf:
        make_debug_dxf(out_debug, candidates, cfg)
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="根据材料边界规则，在无索引立面图上生成节点候选点。支持 auto / auto_review / all_indexed 规则加载模式。")
    p.add_argument("--elevation-dxf", default=r"E:\yan0\幕墙设计\input\02.Elevation 2026.03.18.dxf")
    p.add_argument("--rule-json", default=r"E:\yan0\幕墙设计\output\indexed_node_glass_locator\stage_04_glass_to_node_rule_library.json")
    p.add_argument("--out-dir", default=r"E:\yan0\幕墙设计\output\elevation_auto_node_candidates")
    p.add_argument("--material-layer-prefixes", default="SG,VG,AL")
    p.add_argument("--material-extra-layers", default="xx")
    p.add_argument("--edge-material-layers", default="xx")
    p.add_argument("--material-exclude-layers", default=",".join(DEFAULT_MATERIAL_EXCLUDE_LAYERS))
    p.add_argument("--include-all-hatch-layers", action="store_true")
    p.add_argument("--rule-mode", choices=["auto", "auto_review", "all_indexed"], default=None,
                   help="规则加载模式。auto 只用高置信规则；auto_review 加载高置信和非冲突复核规则；all_indexed 加载全部索引推理规则。")
    p.add_argument("--use-review-rules", action="store_true", help="兼容旧参数。等价于 --rule-mode auto_review。")
    p.add_argument("--include-conflict-rules", action="store_true", help="在 auto_review 模式下也加载 conflict_review 规则。")
    p.add_argument("--min-overlap-abs", type=float, default=250.0)
    p.add_argument("--min-overlap-ratio", type=float, default=0.05)
    p.add_argument("--max-boundary-gap", type=float, default=220.0)
    p.add_argument("--merge-tolerance", type=float, default=120.0)
    p.add_argument("--max-candidates-per-rule", type=int, default=5000)
    p.add_argument("--debug-radius", type=float, default=180.0)
    p.add_argument("--no-debug-dxf", action="store_true")
    p.add_argument("--verbose", action="store_true")
    return p


def main() -> None:
    args = build_arg_parser().parse_args()
    rule_mode = args.rule_mode
    if rule_mode is None:
        rule_mode = "auto_review" if bool(args.use_review_rules) else "auto"

    cfg = Config(
        elevation_dxf=Path(args.elevation_dxf),
        rule_json=Path(args.rule_json),
        out_dir=Path(args.out_dir),
        material_layer_prefixes=parse_csv_tuple(args.material_layer_prefixes, DEFAULT_MATERIAL_PREFIXES),
        material_extra_layers=parse_csv_tuple(args.material_extra_layers, DEFAULT_MATERIAL_EXTRA_LAYERS),
        material_exclude_layers=parse_csv_tuple(args.material_exclude_layers, DEFAULT_MATERIAL_EXCLUDE_LAYERS),
        edge_material_layers=parse_csv_tuple(args.edge_material_layers, DEFAULT_EDGE_MATERIAL_LAYERS),
        include_all_hatch_layers=bool(args.include_all_hatch_layers),
        use_review_rules=bool(args.use_review_rules),
        rule_mode=str(rule_mode),
        include_conflict_rules=bool(args.include_conflict_rules),
        min_overlap_abs=float(args.min_overlap_abs),
        min_overlap_ratio=float(args.min_overlap_ratio),
        max_boundary_gap=float(args.max_boundary_gap),
        merge_tolerance=float(args.merge_tolerance),
        max_candidates_per_rule=int(args.max_candidates_per_rule),
        debug_radius=float(args.debug_radius),
        make_debug_dxf=not bool(args.no_debug_dxf),
        verbose=bool(args.verbose),
    )
    report = run(cfg)
    print(json.dumps(report.get("counts", {}), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
