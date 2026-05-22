# elevation_node_apply_stage06.py
# Stage 06: use elevation auto node candidates and detail-node geometry to generate a CAD-loadable LSP.
# Put this file in the same folder as node_4001.py, or keep node_4001.py importable.

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

try:
    import ezdxf
except ImportError as exc:
    ezdxf = None
    EZDXF_IMPORT_ERROR = exc
else:
    EZDXF_IMPORT_ERROR = None


def load_node_4001_module(path: Path | None = None):
    if path is None:
        here = Path(__file__).resolve().parent
        path = here / "node_4001.py"
    if not path.exists():
        try:
            import node_4001  # type: ignore
            return node_4001
        except Exception as exc:
            raise RuntimeError(
                "Cannot import node_4001.py. Put elevation_node_apply_stage06.py in the same folder as node_4001.py, "
                "or pass --node4001-py to the file."
            ) from exc
    spec = importlib.util.spec_from_file_location("node_4001", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load node_4001.py from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["node_4001"] = module
    spec.loader.exec_module(module)  # type: ignore[attr-defined]
    return module


@dataclass
class Placement:
    placement_id: str
    candidate_id: str
    node: str
    drawing_no: str
    section_no: str
    point: list[float]
    rule_key: str
    relation: str
    locator_type: str
    materials: list[str]
    rule_quality: str
    auto_usable: bool
    support_count: int
    mean_confidence: float
    node_origin: list[float]
    geom_count: int
    status: str
    reason: str = ""


def parse_csv_set(value: str) -> set[str]:
    return {x.strip() for x in str(value or "").split(",") if x.strip()}


def node_parts(node: str) -> tuple[str, str]:
    if "/" in node:
        a, b = node.split("/", 1)
        return a.strip(), b.strip().zfill(2)
    return node.strip(), "01"


def upper(value: str) -> str:
    return str(value or "").upper()


def bbox_from_geoms(n4, geoms: list[Any]):
    boxes = [g.bbox_obj for g in geoms]
    return n4.merge_bboxes(boxes) if boxes else None


def cluster_center(n4, cluster: list[Any]) -> tuple[float, float]:
    box = bbox_from_geoms(n4, cluster)
    if box is None:
        return cluster[0].center
    return box.center


def anchor_clusters(n4, geoms: list[Any], cfg: Any) -> list[dict[str, Any]]:
    anchors = [g for g in geoms if n4.is_anchor_geom(g, cfg)]
    clusters = n4.cluster_anchor_geoms(anchors, cfg)
    items = []
    for cl in clusters:
        box = bbox_from_geoms(n4, cl)
        if box is None:
            continue
        items.append({"center": box.center, "bbox": box, "geoms": cl})
    return items


def infer_layout_from_anchors(n4, region: Any, region_geoms: list[Any], section_no: str, cfg: Any) -> str:
    clusters = anchor_clusters(n4, region_geoms, cfg)
    if len(clusters) >= 4:
        return "four_quadrants"
    if len(clusters) == 3:
        # Treat three visible anchors as a quadrant-style detail. The slot still uses the section number.
        return "four_quadrants"
    if len(clusters) == 2:
        c0, c1 = clusters[0]["center"], clusters[1]["center"]
        if abs(c0[0] - c1[0]) >= abs(c0[1] - c1[1]):
            return "two_horizontal"
        return "two_vertical"
    rb = n4.BBox(*region.bbox)
    if section_no.zfill(2) in {"03", "04"}:
        return "four_quadrants"
    if section_no.zfill(2) in {"01", "02"} and rb.width >= rb.height * 1.2:
        return "two_horizontal"
    return "one"


def slot_bbox(n4, region_box: Any, layout: str, section_no: str):
    sx = section_no.zfill(2)
    midx = (region_box.minx + region_box.maxx) / 2.0
    midy = (region_box.miny + region_box.maxy) / 2.0
    if layout == "one":
        return region_box
    if layout == "two_horizontal":
        if sx == "02":
            return n4.BBox(midx, region_box.miny, region_box.maxx, region_box.maxy)
        return n4.BBox(region_box.minx, region_box.miny, midx, region_box.maxy)
    if layout == "two_vertical":
        if sx == "02":
            return n4.BBox(region_box.minx, region_box.miny, region_box.maxx, midy)
        return n4.BBox(region_box.minx, midy, region_box.maxx, region_box.maxy)
    if layout == "four_quadrants":
        if sx == "01":
            return n4.BBox(region_box.minx, midy, midx, region_box.maxy)
        if sx == "02":
            return n4.BBox(midx, midy, region_box.maxx, region_box.maxy)
        if sx == "03":
            return n4.BBox(region_box.minx, region_box.miny, midx, midy)
        if sx == "04":
            return n4.BBox(midx, region_box.miny, region_box.maxx, midy)
    return region_box


def select_detail_node(n4, region: Any, region_geoms: list[Any], section_no: str, cfg: Any, critical_layers: set[str] | None = None) -> tuple[list[Any], tuple[float, float] | None, str]:
    critical_layers = critical_layers or {"XC-J", "PMI-Die"}

    # First try anchor partition.  This is more stable than cutting by quadrant bbox
    # and keeps critical XC-J / PMI-Die geometry complete.
    selected, origin, layout, reason = expand_node_selection_by_anchor_partition(n4, region_geoms, section_no, cfg, critical_layers)
    if selected and origin is not None:
        return selected, origin, layout

    # Fallback to the older slot logic.
    layout = infer_layout_from_anchors(n4, region, region_geoms, section_no, cfg)
    rb = n4.BBox(*region.bbox)
    sb = slot_bbox(n4, rb, layout, section_no)
    selected = [g for g in region_geoms if sb.contains_point(g.center) or sb.intersects(g.bbox_obj)]

    origin, anchor_geoms = n4.detect_node_anchor(selected, cfg, reference_point=sb.center)
    if origin is None:
        clusters = anchor_clusters(n4, region_geoms, cfg)
        target = choose_anchor_cluster_for_section(clusters, layout, section_no)
        if target is not None:
            origin = target["center"]
            if not selected:
                w = 3500.0
                h = 4500.0
                win = n4.BBox(origin[0] - w / 2, origin[1] - h / 2, origin[0] + w / 2, origin[1] + h / 2)
                selected = [g for g in region_geoms if win.contains_point(g.center) or win.intersects(g.bbox_obj)]
        else:
            origin = sb.center

    selected = complete_critical_geometry_by_bbox(n4, selected, region_geoms, critical_layers, cfg)
    selected = apply_node_cleanup(n4, selected, cfg)
    return selected, origin, layout

def transform_geom(n4, geom: Any, dx: float, dy: float):
    typ = geom.type
    data = dict(geom.data)

    def pt(p):
        return [float(p[0]) + dx, float(p[1]) + dy]

    if typ == "LINE":
        data["start"] = pt(data["start"])
        data["end"] = pt(data["end"])
    elif typ in {"LWPOLYLINE", "POLYLINE"}:
        if "vertices" in data:
            vertices = []
            for v in data.get("vertices", []):
                vertices.append((float(v[0]) + dx, float(v[1]) + dy, float(v[2] or 0.0), float(v[3] or 0.0), float(v[4] or 0.0)))
            data["vertices"] = vertices
            data["points"] = [[v[0], v[1]] for v in vertices]
        else:
            data["points"] = [pt(p) for p in data.get("points", [])]
    elif typ in {"CIRCLE", "ARC"}:
        data["center"] = pt(data["center"])
    elif typ in {"TEXT", "MTEXT"}:
        data["point"] = pt(data["point"])
    else:
        return None

    bbox = [float(geom.bbox[0]) + dx, float(geom.bbox[1]) + dy, float(geom.bbox[2]) + dx, float(geom.bbox[3]) + dy]
    return n4.GeomRec(type=typ, layer=geom.layer, color=geom.color, data=data, bbox=bbox, handle=getattr(geom, "handle", ""))

def load_candidates(path: Path, args: argparse.Namespace) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise RuntimeError("candidates JSON must be a list")

    node_whitelist = parse_csv_set(args.node_whitelist)
    selected: list[dict[str, Any]] = []
    per_node: Counter[str] = Counter()
    for item in data:
        node = str(item.get("recommended_node") or item.get("node") or "").strip()
        if not node:
            continue
        if node_whitelist and node not in node_whitelist:
            continue
        if args.only_auto_usable and not bool(item.get("auto_usable", False)):
            continue
        if args.only_high_confidence and str(item.get("rule_quality", "")) != "high_confidence":
            continue
        if args.min_support > 0 and int(item.get("top_support_count") or 0) < args.min_support:
            continue
        if args.min_confidence > 0 and float(item.get("top_mean_confidence") or 0.0) < args.min_confidence:
            continue
        if args.max_per_node > 0 and per_node[node] >= args.max_per_node:
            continue
        if args.max_total > 0 and len(selected) >= args.max_total:
            break
        selected.append(item)
        per_node[node] += 1
    return selected


def lisp_str(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def fmt(value: float) -> str:
    return f"{float(value):.6f}"



def layer_color_map(doc) -> dict[str, int]:
    result: dict[str, int] = {}
    try:
        for layer in doc.layers:
            name = str(layer.dxf.name)
            color = int(layer.color or 7)
            if color < 0:
                color = abs(color)
            if color <= 0 or color > 255:
                color = 7
            result[upper(name)] = color
    except Exception:
        pass
    return result


def effective_color(geom: Any, layer_colors: dict[str, int]) -> int:
    try:
        color = int(geom.color) if geom.color is not None else 0
    except Exception:
        color = 0
    if 1 <= color <= 255:
        return color
    return int(layer_colors.get(upper(getattr(geom, "layer", "")), 7) or 7)


def is_critical_layer(layer: str, critical_layers: set[str]) -> bool:
    return upper(layer) in {upper(x) for x in critical_layers}


def is_radius_drop_circle(geom: Any, cfg: Any) -> bool:
    """Return True only for explicit CIRCLE entities that match the configured junk-circle filter."""
    if getattr(geom, "type", "") != "CIRCLE":
        return False
    drop_layers = {upper(x) for x in getattr(cfg, "node_drop_circle_layers", set())}
    if not drop_layers or upper(getattr(geom, "layer", "")) not in drop_layers:
        return False
    try:
        radius = float(getattr(geom, "data", {}).get("radius", 0.0) or 0.0)
    except Exception:
        radius = 0.0
    rmin = float(getattr(cfg, "node_drop_circle_radius_min", 0.0) or 0.0)
    rmax = float(getattr(cfg, "node_drop_circle_radius_max", 0.0) or 0.0)
    return (rmin <= 0.0 or radius >= rmin) and (rmax <= 0.0 or radius <= rmax)


def apply_node_cleanup(n4, geoms: list[Any], cfg: Any, frame_ratio: float = 0.92) -> list[Any]:
    """Remove known junk while preserving real component linework.

    Current cleanup is intentionally narrow: it removes only configured radius CIRCLEs
    on configured layers, then removes frame-like outer geometry. It does not remove
    XC-J / PMI-Die polylines or lines.
    """
    cleaned = [g for g in geoms if not is_radius_drop_circle(g, cfg)]
    try:
        cleaned = n4.remove_frame_like_geoms(cleaned, ratio=frame_ratio)
    except Exception:
        pass
    return cleaned


def complete_critical_geometry_by_bbox(n4, selected: list[Any], region_geoms: list[Any], critical_layers: set[str], cfg: Any) -> list[Any]:
    """Pull in adjacent XC-J / PMI-Die geometry that belongs to the same node.

    The pass uses the selected critical-layer bbox as a seed and expands it slightly.
    This catches component lines split across the initial anchor assignment without
    opening the selection to distant neighboring nodes.
    """
    if not selected:
        return selected
    seen = {getattr(g, "handle", "") for g in selected}
    out = list(selected)
    pad = max(30.0, float(getattr(cfg, "node_anchor_cluster_tol", 120.0) or 120.0) * 0.75)
    for _ in range(3):
        critical_selected = [g for g in out if is_critical_layer(getattr(g, "layer", ""), critical_layers)]
        if not critical_selected:
            break
        crit_box = n4.merge_bboxes([g.bbox_obj for g in critical_selected])
        if crit_box is None:
            break
        padded = n4.BBox(crit_box.minx - pad, crit_box.miny - pad, crit_box.maxx + pad, crit_box.maxy + pad)
        added = 0
        for g in region_geoms:
            h = getattr(g, "handle", "")
            if h in seen:
                continue
            if is_radius_drop_circle(g, cfg):
                continue
            if is_critical_layer(getattr(g, "layer", ""), critical_layers) and padded.intersects(g.bbox_obj):
                out.append(g)
                seen.add(h)
                added += 1
        if added == 0:
            break
    return out


def entity_to_geom_enhanced(n4, e, include_text: bool = False):
    """Create node_4001.GeomRec with extra LWPOLYLINE vertex data.

    The original node_4001 collector keeps only xy points for polylines.  For node
    copying this can lose bulge arcs and per-vertex width.  This enhanced version
    keeps xyseb data in data['vertices'] and still remains compatible with
    node_4001.build_node_regions().
    """
    try:
        t = upper(e.dxftype())
        layer = n4.entity_layer(e)
        color = n4.entity_color(e)
        handle = n4.entity_handle(e)

        if t == "LWPOLYLINE":
            vertices = []
            for p in e.get_points("xyseb"):
                vertices.append((float(p[0]), float(p[1]), float(p[2] or 0.0), float(p[3] or 0.0), float(p[4] or 0.0)))
            if len(vertices) < 2:
                return None
            pts = [(v[0], v[1]) for v in vertices]
            box = n4.bbox_from_points(pts)
            return n4.GeomRec(
                "LWPOLYLINE",
                layer,
                color,
                {"points": pts, "vertices": vertices, "closed": bool(getattr(e, "closed", False))},
                box.to_list(),
                handle,
            )

        if t == "POLYLINE":
            vertices = []
            for v in e.vertices:
                loc = v.dxf.location
                bulge = float(v.dxf.get("bulge", 0.0) or 0.0)
                sw = float(v.dxf.get("start_width", 0.0) or 0.0)
                ew = float(v.dxf.get("end_width", 0.0) or 0.0)
                vertices.append((float(loc[0]), float(loc[1]), sw, ew, bulge))
            if len(vertices) < 2:
                return None
            pts = [(v[0], v[1]) for v in vertices]
            box = n4.bbox_from_points(pts)
            return n4.GeomRec("LWPOLYLINE", layer, color, {"points": pts, "vertices": vertices, "closed": bool(getattr(e, "is_closed", False))}, box.to_list(), handle)

        geom = n4.entity_to_geom(e, include_text=include_text)
        return geom
    except Exception:
        return None


def collect_geoms_enhanced(n4, doc, include_text: bool = False) -> list[Any]:
    geoms: list[Any] = []
    keep_types = getattr(n4, "DEFAULT_NODE_KEEP_TYPES", {"LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC", "ELLIPSE", "SPLINE", "TEXT", "MTEXT"})
    for e in n4.iter_layout_entities_flat(doc.modelspace()):
        geom = entity_to_geom_enhanced(n4, e, include_text=include_text)
        if geom is not None and geom.type in keep_types:
            geoms.append(geom)
    return geoms


def choose_anchor_cluster_for_section(clusters: list[dict[str, Any]], layout: str, section_no: str) -> dict[str, Any] | None:
    if not clusters:
        return None
    sx = section_no.zfill(2)
    if len(clusters) == 1 or layout == "one":
        return clusters[0]

    xs = [c["center"][0] for c in clusters]
    ys = [c["center"][1] for c in clusters]
    mx = (min(xs) + max(xs)) / 2.0
    my = (min(ys) + max(ys)) / 2.0

    if layout == "four_quadrants":
        if sx == "01":
            desired = (mx - 1.0, my + 1.0)
        elif sx == "02":
            desired = (mx + 1.0, my + 1.0)
        elif sx == "03":
            desired = (mx - 1.0, my - 1.0)
        else:
            desired = (mx + 1.0, my - 1.0)
        return min(clusters, key=lambda c: (c["center"][0] - desired[0]) ** 2 + (c["center"][1] - desired[1]) ** 2)

    if layout == "two_horizontal":
        ordered = sorted(clusters, key=lambda c: c["center"][0])
        if sx == "02" and len(ordered) > 1:
            return ordered[1]
        return ordered[0]

    if layout == "two_vertical":
        ordered = sorted(clusters, key=lambda c: c["center"][1], reverse=True)
        if sx == "02" and len(ordered) > 1:
            return ordered[1]
        return ordered[0]

    return clusters[0]


def expand_node_selection_by_anchor_partition(n4, region_geoms: list[Any], section_no: str, cfg: Any, critical_layers: set[str]) -> tuple[list[Any], tuple[float, float] | None, str, str]:
    """Select a complete node by assigning geometry to the target USER anchor cluster.

    This protects XC-J and PMI-Die linework from being cut by a simple quadrant
    bounding box.  Geometry is assigned to the nearest USER anchor cluster.  When
    anchors are not available, callers fall back to the older slot-based method.
    """
    clusters = anchor_clusters(n4, region_geoms, cfg)
    if not clusters:
        return [], None, "", "no anchor clusters"

    # Infer layout from anchor distribution.
    if len(clusters) >= 3:
        layout = "four_quadrants"
    elif len(clusters) == 2:
        c0, c1 = clusters[0]["center"], clusters[1]["center"]
        layout = "two_horizontal" if abs(c0[0] - c1[0]) >= abs(c0[1] - c1[1]) else "two_vertical"
    else:
        layout = "one"

    target = choose_anchor_cluster_for_section(clusters, layout, section_no)
    if target is None:
        return [], None, layout, "no target anchor cluster"
    origin = target["center"]

    def nearest_cluster_index(g) -> int:
        gx, gy = g.center
        best_i = 0
        best_d = float("inf")
        for i, c in enumerate(clusters):
            cx, cy = c["center"]
            d = (gx - cx) ** 2 + (gy - cy) ** 2
            if d < best_d:
                best_i = i
                best_d = d
        return best_i

    target_i = clusters.index(target)
    selected = []
    target_handles = {getattr(g, "handle", "") for g in target.get("geoms", [])}
    for g in region_geoms:
        # USER anchor geoms are included only when copy_node_anchor is enabled.
        if upper(g.layer) in {upper(x) for x in cfg.node_anchor_layers}:
            if cfg.copy_node_anchor and getattr(g, "handle", "") in target_handles:
                selected.append(g)
            continue
        if nearest_cluster_index(g) == target_i:
            selected.append(g)

    # Critical layers get a second pass by bbox overlap with the selected critical bbox.
    # This catches long PMI-Die / XC-J polylines whose center is slightly closer to a
    # neighboring anchor but whose bbox belongs to this node.
    critical_selected = [g for g in selected if is_critical_layer(g.layer, critical_layers)]
    crit_box = n4.merge_bboxes([g.bbox_obj for g in critical_selected]) if critical_selected else None
    if crit_box is not None:
        pad = max(25.0, float(getattr(cfg, "node_anchor_cluster_tol", 120.0) or 120.0) * 0.5)
        padded = n4.BBox(crit_box.minx - pad, crit_box.miny - pad, crit_box.maxx + pad, crit_box.maxy + pad)
        seen = {getattr(g, "handle", "") for g in selected}
        for g in region_geoms:
            if getattr(g, "handle", "") in seen:
                continue
            if is_critical_layer(g.layer, critical_layers) and padded.intersects(g.bbox_obj):
                selected.append(g)
                seen.add(getattr(g, "handle", ""))

    selected = complete_critical_geometry_by_bbox(n4, selected, region_geoms, critical_layers, cfg)
    selected = apply_node_cleanup(n4, selected, cfg)
    return selected, origin, layout, ""


def write_lsp(
    n4,
    path: Path,
    placements: list[Placement],
    placement_geoms: dict[str, list[Any]],
    emit_markers: bool,
    layer_colors: dict[str, int] | None = None,
    label_height: float = 60.0,
    label_offset_x: float = 60.0,
    label_offset_y: float = 60.0,
) -> None:
    layer_colors = layer_colors or {}
    lines: list[str] = []
    lines.append("; Generated by elevation_node_apply_stage06.py")
    lines.append("(vl-load-com)")
    lines.append("(defun ST_MK_LAYER (name color / doc layers layerObj)")
    lines.append("  (if (not (tblsearch \"LAYER\" name))")
    lines.append("    (progn")
    lines.append("      (setq doc (vla-get-ActiveDocument (vlax-get-acad-object)))")
    lines.append("      (setq layers (vla-get-Layers doc))")
    lines.append("      (setq layerObj (vla-Add layers name))")
    lines.append("      (vla-put-Color layerObj color)")
    lines.append("    )")
    lines.append("  )")
    lines.append(")")
    lines.append("(defun ST_LINE (layer color x1 y1 x2 y2)")
    lines.append("  (entmakex (list '(0 . \"LINE\") (cons 8 layer) (cons 62 color) (cons 10 (list x1 y1 0.0)) (cons 11 (list x2 y2 0.0))))")
    lines.append(")")
    lines.append("(defun ST_CIRCLE (layer color x y r)")
    lines.append("  (entmakex (list '(0 . \"CIRCLE\") (cons 8 layer) (cons 62 color) (cons 10 (list x y 0.0)) (cons 40 r)))")
    lines.append(")")
    lines.append("(defun ST_ARC (layer color x y r a1 a2)")
    lines.append("  (entmakex (list '(0 . \"ARC\") (cons 8 layer) (cons 62 color) (cons 10 (list x y 0.0)) (cons 40 r) (cons 50 a1) (cons 51 a2)))")
    lines.append(")")
    lines.append("(defun ST_LWPOLYLINE (layer color closed pts / data)")
    lines.append("  (setq data (list '(0 . \"LWPOLYLINE\") (cons 100 \"AcDbEntity\") (cons 8 layer) (cons 62 color) (cons 100 \"AcDbPolyline\") (cons 90 (length pts)) (cons 70 closed)))")
    lines.append("  (foreach p pts (setq data (append data (list (cons 10 p)))))")
    lines.append("  (entmakex data)")
    lines.append(")")
    lines.append("(defun ST_LWPOLYLINE_EX (layer color closed verts / data v)")
    lines.append("  (setq data (list '(0 . \"LWPOLYLINE\") (cons 100 \"AcDbEntity\") (cons 8 layer) (cons 62 color) (cons 100 \"AcDbPolyline\") (cons 90 (length verts)) (cons 70 closed)))")
    lines.append("  (foreach v verts")
    lines.append("    (setq data (append data (list (cons 10 (list (nth 0 v) (nth 1 v))))))")
    lines.append("    (if (/= (nth 2 v) 0.0) (setq data (append data (list (cons 40 (nth 2 v))))))")
    lines.append("    (if (/= (nth 3 v) 0.0) (setq data (append data (list (cons 41 (nth 3 v))))))")
    lines.append("    (if (/= (nth 4 v) 0.0) (setq data (append data (list (cons 42 (nth 4 v))))))")
    lines.append("  )")
    lines.append("  (entmakex data)")
    lines.append(")")
    lines.append("(defun ST_TEXT (layer color x y h rot value)")
    lines.append("  (entmakex (list '(0 . \"TEXT\") (cons 8 layer) (cons 62 color) (cons 10 (list x y 0.0)) (cons 40 h) (cons 1 value) (cons 50 rot)))")
    lines.append(")")
    lines.append("(defun c:ST_CLEAR_ELEVATION_NODES (/ ss)")
    lines.append("  (setq ss (ssget \"X\" (list (cons 8 \"ST_ELEV_NODE_*\"))))")
    lines.append("  (if ss (command \"_.ERASE\" ss \"\"))")
    lines.append("  (princ \"\\nST elevation node overlay marker layers cleared. Node geometry on original layers remains.\")")
    lines.append("  (princ)")
    lines.append(")")
    lines.append("(defun c:ST_APPLY_ELEVATION_NODES (/)")
    lines.append("  (command \"_.UNDO\" \"_BE\")")
    lines.append("  (ST_MK_LAYER \"ST_ELEV_NODE_MARKER\" 1)")
    lines.append("  (ST_MK_LAYER \"ST_ELEV_NODE_LABEL\" 2)")

    for p in placements:
        if p.status != "ok":
            continue
        if emit_markers:
            x, y = p.point
            lines.append(f"  (ST_CIRCLE \"ST_ELEV_NODE_MARKER\" 1 {fmt(x)} {fmt(y)} 10.000000)")
            lines.append(f"  (ST_TEXT \"ST_ELEV_NODE_LABEL\" 2 {fmt(x + label_offset_x)} {fmt(y + label_offset_y)} {fmt(label_height)} 0.0 \"{lisp_str(p.node)}\")")
        for geom in placement_geoms.get(p.placement_id, []):
            layer = str(geom.layer or "ST_ELEV_NODE_GEOM")
            color = effective_color(geom, layer_colors)
            lines.append(f"  (ST_MK_LAYER \"{lisp_str(layer)}\" {color})")
            emit_lsp_geom(lines, geom, color)

    lines.append("  (command \"_.UNDO\" \"_E\")")
    lines.append("  (princ \"\\nST elevation node overlay finished.\")")
    lines.append("  (princ)")
    lines.append(")")
    lines.append("(defun c:ST_APPLY_ELEV_NODES () (c:ST_APPLY_ELEVATION_NODES))")
    lines.append("(princ \"\\nST elevation LSP loaded. Command: ST_APPLY_ELEVATION_NODES or ST_APPLY_ELEV_NODES.\")")
    lines.append("(princ)")
    path.write_text("\n".join(lines), encoding="utf-8")

def emit_lsp_geom(lines: list[str], geom: Any, color: int) -> None:
    layer = lisp_str(str(geom.layer or "ST_ELEV_NODE_GEOM"))
    typ = geom.type
    data = geom.data
    if typ == "LINE":
        s = data["start"]
        e = data["end"]
        lines.append(f"  (ST_LINE \"{layer}\" {color} {fmt(s[0])} {fmt(s[1])} {fmt(e[0])} {fmt(e[1])})")
    elif typ in {"LWPOLYLINE", "POLYLINE"}:
        if data.get("vertices"):
            verts = data.get("vertices", [])
            if len(verts) < 2:
                return
            closed = 1 if data.get("closed") else 0
            verts_lisp = " ".join(f"(list {fmt(v[0])} {fmt(v[1])} {fmt(v[2])} {fmt(v[3])} {fmt(v[4])})" for v in verts)
            lines.append(f"  (ST_LWPOLYLINE_EX \"{layer}\" {color} {closed} (list {verts_lisp}))")
        else:
            pts = data.get("points", [])
            if len(pts) < 2:
                return
            closed = 1 if data.get("closed") else 0
            pts_lisp = " ".join(f"(list {fmt(p[0])} {fmt(p[1])})" for p in pts)
            lines.append(f"  (ST_LWPOLYLINE \"{layer}\" {color} {closed} (list {pts_lisp}))")
    elif typ == "CIRCLE":
        c = data["center"]
        lines.append(f"  (ST_CIRCLE \"{layer}\" {color} {fmt(c[0])} {fmt(c[1])} {fmt(data['radius'])})")
    elif typ == "ARC":
        c = data["center"]
        a1 = math.radians(float(data.get("start_angle", 0.0)))
        a2 = math.radians(float(data.get("end_angle", 0.0)))
        lines.append(f"  (ST_ARC \"{layer}\" {color} {fmt(c[0])} {fmt(c[1])} {fmt(data['radius'])} {fmt(a1)} {fmt(a2)})")
    elif typ in {"TEXT", "MTEXT"}:
        p = data["point"]
        h = float(data.get("height", 1.0))
        rot = float(data.get("rotation", 0.0))
        text = lisp_str(str(data.get("text", "")))
        lines.append(f"  (ST_TEXT \"{layer}\" {color} {fmt(p[0])} {fmt(p[1])} {fmt(h)} {fmt(rot)} \"{text}\")")

def write_debug_dxf(n4, path: Path, placements: list[Placement], placement_geoms: dict[str, list[Any]]) -> None:
    if ezdxf is None:
        return
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    for layer, color in [("ST_ELEV_NODE_MARKER", 1), ("ST_ELEV_NODE_LABEL", 2)]:
        if layer not in doc.layers:
            doc.layers.add(layer, color=color)
    for p in placements:
        x, y = p.point
        msp.add_circle((x, y), radius=10, dxfattribs={"layer": "ST_ELEV_NODE_MARKER", "color": 1})
        msp.add_text(p.node, dxfattribs={"layer": "ST_ELEV_NODE_LABEL", "height": 18, "color": 2}).set_placement((x + 15, y + 15))
        for geom in placement_geoms.get(p.placement_id, []):
            try:
                n4.add_geom_to_debug_dxf(msp, geom, geom.layer)
            except Exception:
                pass
    doc.saveas(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 06 elevation node apply LSP generator")
    parser.add_argument("--detail-dxf", default=r"E:\yan0\幕墙设计\output\05.Detail 2026.03.18_preprocessed.dxf")
    parser.add_argument("--candidates-json", default=r"E:\yan0\幕墙设计\output\elevation_auto_node_candidates\stage_05_elevation_auto_node_candidates.json")
    parser.add_argument("--out-dir", default=r"E:\yan0\幕墙设计\output\elevation_node_apply")
    parser.add_argument("--node4001-py", default="")
    parser.add_argument("--node-keep-layers", default="PMI-Die,USER,XC,XC-J")
    parser.add_argument("--node-anchor-layers", default="USER")
    parser.add_argument("--node-drop-circle-layers", default="XC-J")
    parser.add_argument("--node-drop-circle-radius-min", type=float, default=15.0)
    parser.add_argument("--node-drop-circle-radius-max", type=float, default=25.0)
    parser.add_argument("--max-per-node", type=int, default=20)
    parser.add_argument("--max-total", type=int, default=300)
    parser.add_argument("--min-support", type=int, default=2)
    parser.add_argument("--min-confidence", type=float, default=0.90)
    parser.add_argument("--node-whitelist", default="")
    parser.add_argument("--only-auto-usable", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--only-high-confidence", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--emit-copy-markers", action="store_true")
    parser.add_argument("--emit-node-labels", action="store_true")
    parser.add_argument("--label-height", type=float, default=60.0)
    parser.add_argument("--label-offset-x", type=float, default=60.0)
    parser.add_argument("--label-offset-y", type=float, default=60.0)
    parser.add_argument("--critical-node-layers", default="XC-J,PMI-Die")
    parser.add_argument("--no-debug-dxf", action="store_true")
    args = parser.parse_args()

    if EZDXF_IMPORT_ERROR is not None:
        raise SystemExit(f"ezdxf is required: {EZDXF_IMPORT_ERROR}")

    n4 = load_node_4001_module(Path(args.node4001_py) if args.node4001_py else None)

    detail_dxf = Path(args.detail_dxf)
    candidates_json = Path(args.candidates_json)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = n4.Config(detail_dxf=detail_dxf, target_dxf=detail_dxf, out_dir=out_dir)
    cfg.node_keep_layers = parse_csv_set(args.node_keep_layers)
    cfg.node_anchor_layers = parse_csv_set(args.node_anchor_layers)
    cfg.node_drop_circle_layers = parse_csv_set(args.node_drop_circle_layers)
    cfg.node_drop_circle_radius_min = float(args.node_drop_circle_radius_min)
    cfg.node_drop_circle_radius_max = float(args.node_drop_circle_radius_max)
    cfg.copy_node_anchor = True
    cfg.include_node_text = False
    cfg.node_anchor_cluster_tol = 120.0
    cfg.exclude_large_frame_ratio = 0.86
    cfg.detail_title_min_height = 0.0

    doc = ezdxf.readfile(str(detail_dxf))
    detail_texts, _circles, _segments = n4.collect_texts_circles_segments(doc, flatten_inserts=True)
    detail_geoms = collect_geoms_enhanced(n4, doc, include_text=cfg.include_node_text)
    detail_layer_colors = layer_color_map(doc)
    regions, assigned_geoms = n4.build_node_regions(detail_texts, detail_geoms, cfg)

    candidates = load_candidates(candidates_json, args)

    cache: dict[str, tuple[list[Any], tuple[float, float] | None, str, str]] = {}
    placements: list[Placement] = []
    placement_geoms: dict[str, list[Any]] = {}
    missing: list[dict[str, Any]] = []
    per_node_counter: Counter[str] = Counter()
    critical_layers = parse_csv_set(args.critical_node_layers)

    for i, cand in enumerate(candidates, start=1):
        node = str(cand.get("recommended_node") or cand.get("node") or "")
        drawing_no, section_no = node_parts(node)
        point = cand.get("point") or []
        if len(point) < 2:
            missing.append({"candidate_id": cand.get("candidate_id"), "node": node, "reason": "missing point"})
            continue
        cache_key = f"{drawing_no}/{section_no}"
        if cache_key not in cache:
            region = regions.get(drawing_no)
            geoms = assigned_geoms.get(drawing_no, [])
            if region is None or not geoms:
                cache[cache_key] = ([], None, "missing", "node drawing not found in detail DXF")
            else:
                selected, origin, layout = select_detail_node(n4, region, geoms, section_no, cfg, critical_layers=critical_layers)
                reason = ""
                if not selected:
                    reason = "no node geoms selected"
                if origin is None:
                    reason = "no USER anchor or fallback origin"
                cache[cache_key] = (selected, origin, layout, reason)

        base_geoms, origin, layout, reason = cache[cache_key]
        placement_id = f"P{i:05d}_{drawing_no}_{section_no}"
        if not base_geoms or origin is None:
            missing.append({"candidate_id": cand.get("candidate_id"), "node": node, "reason": reason or "missing geometry"})
            placements.append(Placement(
                placement_id=placement_id,
                candidate_id=str(cand.get("candidate_id", "")),
                node=node,
                drawing_no=drawing_no,
                section_no=section_no,
                point=[float(point[0]), float(point[1])],
                rule_key=str(cand.get("rule_key", "")),
                relation=str(cand.get("relation", "")),
                locator_type=str(cand.get("locator_type", "")),
                materials=list(cand.get("materials", [])),
                rule_quality=str(cand.get("rule_quality", "")),
                auto_usable=bool(cand.get("auto_usable", False)),
                support_count=int(cand.get("top_support_count") or 0),
                mean_confidence=float(cand.get("top_mean_confidence") or 0.0),
                node_origin=list(origin) if origin else [],
                geom_count=0,
                status="failed",
                reason=reason,
            ))
            continue

        dx = float(point[0]) - float(origin[0])
        dy = float(point[1]) - float(origin[1])
        t_geoms = []
        for geom in base_geoms:
            tg = transform_geom(n4, geom, dx, dy)
            if tg is not None:
                t_geoms.append(tg)

        placement_geoms[placement_id] = t_geoms
        per_node_counter[node] += 1
        placements.append(Placement(
            placement_id=placement_id,
            candidate_id=str(cand.get("candidate_id", "")),
            node=node,
            drawing_no=drawing_no,
            section_no=section_no,
            point=[float(point[0]), float(point[1])],
            rule_key=str(cand.get("rule_key", "")),
            relation=str(cand.get("relation", "")),
            locator_type=str(cand.get("locator_type", "")),
            materials=list(cand.get("materials", [])),
            rule_quality=str(cand.get("rule_quality", "")),
            auto_usable=bool(cand.get("auto_usable", False)),
            support_count=int(cand.get("top_support_count") or 0),
            mean_confidence=float(cand.get("top_mean_confidence") or 0.0),
            node_origin=[float(origin[0]), float(origin[1])],
            geom_count=len(t_geoms),
            status="ok",
            reason="",
        ))

    lsp_path = out_dir / "stage_06_elevation_node_apply.lsp"
    placements_path = out_dir / "stage_06_selected_node_placements.json"
    report_path = out_dir / "stage_06_elevation_node_apply_report.json"
    debug_path = out_dir / "stage_06_elevation_node_apply_preview.dxf"

    ok_placements = [p for p in placements if p.status == "ok"]
    write_lsp(n4, lsp_path, ok_placements, placement_geoms, emit_markers=(args.emit_copy_markers or args.emit_node_labels), layer_colors=detail_layer_colors, label_height=args.label_height, label_offset_x=args.label_offset_x, label_offset_y=args.label_offset_y)
    placements_path.write_text(json.dumps([asdict(p) for p in placements], ensure_ascii=False, indent=2), encoding="utf-8")

    report = {
        "input": {
            "detail_dxf": str(detail_dxf),
            "candidates_json": str(candidates_json),
        },
        "output": {
            "lsp": str(lsp_path),
            "placements_json": str(placements_path),
            "report_json": str(report_path),
            "preview_dxf": str(debug_path),
        },
        "config": {
            "max_per_node": args.max_per_node,
            "max_total": args.max_total,
            "min_support": args.min_support,
            "min_confidence": args.min_confidence,
            "only_auto_usable": args.only_auto_usable,
            "only_high_confidence": args.only_high_confidence,
            "node_whitelist": sorted(parse_csv_set(args.node_whitelist)),
            "node_keep_layers": sorted(cfg.node_keep_layers),
            "node_anchor_layers": sorted(cfg.node_anchor_layers),
            "node_drop_circle_layers": sorted(cfg.node_drop_circle_layers),
            "node_drop_circle_radius_min": args.node_drop_circle_radius_min,
            "node_drop_circle_radius_max": args.node_drop_circle_radius_max,
            "critical_node_layers": sorted(critical_layers),
            "emit_copy_markers": bool(args.emit_copy_markers or args.emit_node_labels),
        },
        "counts": {
            "candidate_input_count": len(json.loads(candidates_json.read_text(encoding="utf-8"))),
            "candidate_selected_count": len(candidates),
            "placement_count": len(placements),
            "placement_ok_count": len(ok_placements),
            "placement_failed_count": len(placements) - len(ok_placements),
            "detail_region_count": len(regions),
            "total_lsp_geom_count": sum(len(v) for v in placement_geoms.values()),
        },
        "placement_counter_by_node": dict(per_node_counter),
        "missing": missing[:200],
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.no_debug_dxf:
        write_debug_dxf(n4, debug_path, ok_placements, placement_geoms)

    print(json.dumps(report["counts"], ensure_ascii=False, indent=2))
    print(f"LSP: {lsp_path}")
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()
