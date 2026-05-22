from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict, Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

try:
    import ezdxf
except ImportError as exc:
    raise SystemExit("请先安装 ezdxf: pip install ezdxf") from exc


NUMERIC_2D_TOL = 1e-9
DEFAULT_NODE_KEEP_TYPES = {"LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC", "ELLIPSE", "SPLINE", "TEXT", "MTEXT", "INSERT"}
LINE_TYPES = {"LINE", "LWPOLYLINE", "POLYLINE"}
TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB"}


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

    def expand(self, value: float) -> "BBox":
        return BBox(self.minx - value, self.miny - value, self.maxx + value, self.maxy + value)

    def contains_point(self, p: tuple[float, float]) -> bool:
        return self.minx <= p[0] <= self.maxx and self.miny <= p[1] <= self.maxy

    def intersects(self, other: "BBox") -> bool:
        return not (self.maxx < other.minx or self.minx > other.maxx or self.maxy < other.miny or self.miny > other.maxy)

    def to_list(self) -> list[float]:
        return [self.minx, self.miny, self.maxx, self.maxy]


@dataclass
class TextRec:
    text: str
    clean: str
    x: float
    y: float
    height: float
    rotation: float
    layer: str
    color: int | None
    dxftype: str

    @property
    def point(self) -> tuple[float, float]:
        return (self.x, self.y)


@dataclass
class CircleRec:
    x: float
    y: float
    r: float
    layer: str
    color: int | None
    handle: str

    @property
    def center(self) -> tuple[float, float]:
        return (self.x, self.y)


@dataclass
class SegmentRec:
    x1: float
    y1: float
    x2: float
    y2: float
    layer: str
    color: int | None
    source_type: str
    handle: str
    start_width: float = 0.0
    end_width: float = 0.0
    const_width: float = 0.0

    @property
    def p1(self) -> tuple[float, float]:
        return (self.x1, self.y1)

    @property
    def p2(self) -> tuple[float, float]:
        return (self.x2, self.y2)

    @property
    def length(self) -> float:
        return dist(self.p1, self.p2)

    @property
    def display_width(self) -> float:
        return max(
            abs(float(self.start_width or 0.0)),
            abs(float(self.end_width or 0.0)),
            abs(float(self.const_width or 0.0)),
        )



@dataclass
class GeomRec:
    type: str
    layer: str
    color: int | None
    data: dict[str, Any]
    bbox: list[float]
    handle: str = ""

    @property
    def bbox_obj(self) -> BBox:
        return BBox(*self.bbox)

    @property
    def center(self) -> tuple[float, float]:
        return self.bbox_obj.center


@dataclass
class CalloutRec:
    callout_id: str
    drawing_no: str
    section_no: str
    circle_center: list[float]
    circle_radius: float
    section_text_point: list[float]
    drawing_text_point: list[float]
    cutline: dict[str, Any] | None
    placement_point: list[float]
    score: float
    status: str


@dataclass
class NodeRegion:
    drawing_no: str
    title_point: list[float]
    bbox: list[float]
    geom_count: int
    text_height: float


@dataclass
class MappingRec:
    callout_id: str
    drawing_no: str
    section_no: str
    placement_point: list[float]
    node_geom_count: int
    node_origin: list[float]
    node_layout: str
    status: str
    reason: str = ""


@dataclass
class Config:
    detail_dxf: Path
    target_dxf: Path
    out_dir: Path
    node_scale: float = 1.0
    node_rotation_deg: float = 0.0
    callout_min_radius: float = 10.0
    callout_max_radius: float = 5000.0
    text_inside_radius_factor: float = 1.35
    text_near_radius_factor: float = 2.25
    drawing_no_min: int = 5000
    drawing_no_max: int = 5999
    callout_layers: set[str] = field(default_factory=set)
    callout_block_names: set[str] = field(default_factory=set)
    callout_section_tags: set[str] = field(default_factory=lambda: {"1"})
    callout_drawing_tags: set[str] = field(default_factory=lambda: {"PE-101"})
    allow_text_pair_callouts: bool = False
    cutline_layers: set[str] = field(default_factory=set)
    cutline_colors: set[int] = field(default_factory=lambda: {1})
    cutline_widths: set[float] = field(default_factory=set)
    cutline_width_tol: float = 1.0
    cutline_max_radius_factor: float = 6.0
    cutline_min_length_factor: float = 1.2
    cutline_min_length_abs: float = 250.0
    cutline_max_length_abs: float = 800.0
    target_intersection_layers: set[str] = field(default_factory=lambda: {"ZX", "Joint"})
    target_intersection_extend: float = 8000.0
    target_intersection_snap_tol: float = 180.0
    target_intersection_min_length: float = 20.0
    target_intersection_max_candidates: int = 20
    duplicate_placement_tol: float = 50.0
    node_layout: str = "auto"
    node_keep_layers: set[str] = field(default_factory=set)
    node_drop_layers: set[str] = field(default_factory=set)
    node_drop_circle_layers: set[str] = field(default_factory=set)
    node_drop_circle_radius_min: float = 0.0
    node_drop_circle_radius_max: float = 0.0
    emit_anchor_insert_marker: bool = False
    node_anchor_layers: set[str] = field(default_factory=set)
    node_anchor_block_names: set[str] = field(default_factory=set)
    node_anchor_insert_layers: set[str] = field(default_factory=lambda: {"USER", "BZ", "0"})
    node_anchor_cluster_tol: float = 120.0
    node_anchor_window_width: float = 0.0
    node_anchor_window_height: float = 0.0
    node_anchor_window_left: float = 0.0
    node_anchor_window_right: float = 0.0
    node_anchor_window_up: float = 0.0
    node_anchor_window_down: float = 0.0
    copy_node_anchor: bool = False
    node_frame_layers: set[str] = field(default_factory=lambda: {"0"})
    node_hidden_layers: set[str] = field(default_factory=set)
    respect_hidden_layers: bool = True
    node_max_line_length: float = 0.0
    node_max_geom_width: float = 0.0
    node_max_geom_height: float = 0.0
    detail_title_min_height: float = 0.0
    exclude_large_frame_ratio: float = 0.86
    include_node_text: bool = False
    make_debug_dxf: bool = True
    max_lsp_entities_per_node: int = 3000


def upper(value: Any) -> str:
    return str(value).upper() if value is not None else ""


def parse_csv_set(text: str | None) -> set[str]:
    if not text:
        return set()
    return {item.strip() for item in str(text).split(",") if item.strip()}


def parse_int_set(text: str | None) -> set[int]:
    values = set()
    for item in parse_csv_set(text):
        try:
            values.add(int(item))
        except ValueError:
            pass
    return values

def parse_float_set(text: str | None) -> set[float]:
    values = set()
    for item in parse_csv_set(text):
        try:
            values.add(float(item))
        except ValueError:
            pass
    return values


def clean_text(text: str) -> str:
    if text is None:
        return ""
    value = str(text)
    value = value.replace("\\P", " ").replace("\n", " ").replace("\r", " ")
    value = re.sub(r"\{[^;]*;", "", value)
    value = value.replace("}", "")
    value = value.strip()
    value = re.sub(r"\s+", "", value)
    return value


def numeric_text(text: str) -> str:
    m = re.search(r"\d+", clean_text(text))
    return m.group(0) if m else ""

def extract_drawing_no(value: str, cfg: Config) -> str:
    text = clean_text(value)
    for m in re.findall(r"\d{4}", text):
        n = int(m)
        if cfg.drawing_no_min <= n <= cfg.drawing_no_max:
            return m
    return ""

def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def point_to_segment_distance(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    denom = vx * vx + vy * vy
    if denom <= NUMERIC_2D_TOL:
        return dist(p, a)
    t = max(0.0, min(1.0, (wx * vx + wy * vy) / denom))
    proj = (ax + t * vx, ay + t * vy)
    return dist(p, proj)


def segment_projection_t(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    denom = vx * vx + vy * vy
    if denom <= NUMERIC_2D_TOL:
        return 0.0
    return ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / denom


def segment_intersection(s1: SegmentRec, s2: SegmentRec, tol: float = 1e-6) -> tuple[float, float] | None:
    x1, y1, x2, y2 = s1.x1, s1.y1, s1.x2, s1.y2
    x3, y3, x4, y4 = s2.x1, s2.y1, s2.x2, s2.y2
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(den) < tol:
        return None
    px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / den
    py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / den
    if min(x1, x2) - tol <= px <= max(x1, x2) + tol and min(y1, y2) - tol <= py <= max(y1, y2) + tol:
        if min(x3, x4) - tol <= px <= max(x3, x4) + tol and min(y3, y4) - tol <= py <= max(y3, y4) + tol:
            return (px, py)
    return None


def bbox_from_points(points: Iterable[tuple[float, float]]) -> BBox | None:
    pts = list(points)
    if not pts:
        return None
    return BBox(min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))


def merge_bboxes(boxes: Iterable[BBox]) -> BBox | None:
    box_list = list(boxes)
    if not box_list:
        return None
    return BBox(
        min(b.minx for b in box_list),
        min(b.miny for b in box_list),
        max(b.maxx for b in box_list),
        max(b.maxy for b in box_list),
    )


# --- Node copy geometry policy -------------------------------------------------
# XC-J and PMI-Die are profile geometry layers. They must be selected and copied
# as complete entities once they belong to the selected USER anchor.
# LB, GC, MS-TO and MS-J are kept, but they are clipped to the selected node
# boundary so long steel/aluminum guide lines are not copied across the facade.
def primary_profile_layers() -> set[str]:
    return {"XC-J", "PMI-DIE"}


def secondary_clip_layers() -> set[str]:
    return {"LB", "GC", "MS-TO", "MS-J"}


def protected_frame_layers() -> set[str]:
    # These layers should not be removed by frame-like filters.
    return {"XC-J", "PMI-DIE", "USER"}


def configured_node_layers(cfg: Config) -> set[str]:
    return {upper(x) for x in cfg.node_keep_layers}


def bbox_distance_to_point(box: BBox, p: tuple[float, float]) -> float:
    px, py = p
    if box.minx <= px <= box.maxx:
        dx = 0.0
    else:
        dx = min(abs(px - box.minx), abs(px - box.maxx))
    if box.miny <= py <= box.maxy:
        dy = 0.0
    else:
        dy = min(abs(py - box.miny), abs(py - box.maxy))
    return math.hypot(dx, dy)


def bbox_gap(a: BBox, b: BBox) -> float:
    if a.intersects(b):
        return 0.0
    if a.maxx < b.minx:
        dx = b.minx - a.maxx
    elif b.maxx < a.minx:
        dx = a.minx - b.maxx
    else:
        dx = 0.0
    if a.maxy < b.miny:
        dy = b.miny - a.maxy
    elif b.maxy < a.miny:
        dy = a.miny - b.maxy
    else:
        dy = 0.0
    return math.hypot(dx, dy)


def geom_belongs_to_anchor_by_bbox(
    geom: GeomRec,
    origin: tuple[float, float],
    all_centers: list[tuple[float, float]],
    cfg: Config,
    tol: float | None = None,
) -> bool:
    if not all_centers or len(all_centers) <= 1:
        return True
    if tol is None:
        tol = max(float(cfg.node_anchor_cluster_tol or 0.0) * 2.0, 240.0)
    d0 = bbox_distance_to_point(geom.bbox_obj, origin)
    nearest = min(bbox_distance_to_point(geom.bbox_obj, c) for c in all_centers)
    return d0 <= nearest + tol


def clip_line_to_bbox(
    p1: tuple[float, float],
    p2: tuple[float, float],
    box: BBox,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    # Liang-Barsky line clipping.
    x1, y1 = p1
    x2, y2 = p2
    dx = x2 - x1
    dy = y2 - y1
    p = [-dx, dx, -dy, dy]
    q = [x1 - box.minx, box.maxx - x1, y1 - box.miny, box.maxy - y1]
    u1, u2 = 0.0, 1.0
    for pi, qi in zip(p, q):
        if abs(pi) <= 1e-12:
            if qi < 0:
                return None
            continue
        r = qi / pi
        if pi < 0:
            if r > u2:
                return None
            if r > u1:
                u1 = r
        else:
            if r < u1:
                return None
            if r < u2:
                u2 = r
    if u2 < u1:
        return None
    a = (x1 + u1 * dx, y1 + u1 * dy)
    b = (x1 + u2 * dx, y1 + u2 * dy)
    if dist(a, b) <= 1e-6:
        return None
    return a, b


def clip_secondary_geom_to_boundary(geom: GeomRec, boundary: BBox) -> list[GeomRec]:
    layer_u = upper(geom.layer)
    if layer_u not in secondary_clip_layers():
        return [geom]
    if not geom.bbox_obj.intersects(boundary):
        return []

    if geom.type == "LINE":
        clipped = clip_line_to_bbox(tuple(geom.data["start"]), tuple(geom.data["end"]), boundary)
        if clipped is None:
            return []
        a, b = clipped
        box = bbox_from_points([a, b])
        if box is None:
            return []
        data = {"start": a, "end": b, "clipped_from": geom.handle}
        return [GeomRec("LINE", geom.layer, geom.color, data, box.to_list(), geom.handle)]

    if geom.type == "LWPOLYLINE":
        pts = [tuple(p) for p in geom.data.get("points", [])]
        if len(pts) < 2:
            return []
        out: list[GeomRec] = []
        segs = list(zip(pts[:-1], pts[1:]))
        if geom.data.get("closed") and len(pts) > 2:
            segs.append((pts[-1], pts[0]))
        for idx, (a0, b0) in enumerate(segs):
            clipped = clip_line_to_bbox(a0, b0, boundary)
            if clipped is None:
                continue
            a, b = clipped
            box = bbox_from_points([a, b])
            if box is None:
                continue
            out.append(GeomRec(
                "LINE",
                geom.layer,
                geom.color,
                {"start": a, "end": b, "clipped_from": geom.handle, "segment_index": idx},
                box.to_list(),
                geom.handle,
            ))
        return out

    # For non-linear secondary entities, keep only if the center is inside the selected node boundary.
    if boundary.contains_point(geom.center):
        return [geom]
    return []


def unique_geoms(geoms: list[GeomRec]) -> list[GeomRec]:
    out: list[GeomRec] = []
    seen: set[tuple[Any, ...]] = set()
    for g in geoms:
        if g.handle:
            key = ("handle", g.handle, g.type, g.layer, tuple(round(v, 6) for v in g.bbox))
        else:
            key = (g.type, g.layer, json.dumps(g.data, sort_keys=True, ensure_ascii=False, default=str))
        if key in seen:
            continue
        seen.add(key)
        out.append(g)
    return out


def expand_complete_primary_profiles(
    all_geoms: list[GeomRec],
    selected_geoms: list[GeomRec],
    origin: tuple[float, float],
    all_centers: list[tuple[float, float]],
    window: BBox | None,
    cfg: Config,
) -> list[GeomRec]:
    profile_layers = primary_profile_layers()
    selected = list(selected_geoms)
    selected_ids = {id(g) for g in selected}

    # If a section boundary is provided, primary profiles are selected by that boundary,
    # not by nearest USER anchor. This is the key rule: XC-J and PMI-Die must remain
    # complete inside the current node section. Only secondary layers are clipped later.
    if window is not None:
        for g in all_geoms:
            if id(g) in selected_ids:
                continue
            if upper(g.layer) not in profile_layers:
                continue
            if g.bbox_obj.intersects(window):
                selected.append(g)
                selected_ids.add(id(g))

    search_boundary = window.expand(800.0) if window else None
    gap_tol = max(float(cfg.node_anchor_cluster_tol or 0.0) * 1.5, 180.0)

    # Iteratively grow the profile component from the already selected node body.
    changed = True
    while changed:
        changed = False
        selected_profile_boxes = [g.bbox_obj for g in selected if upper(g.layer) in profile_layers]
        selected_anchor_boxes = [g.bbox_obj for g in selected if upper(g.layer) == "USER"]
        seed_boxes = selected_profile_boxes or selected_anchor_boxes
        if not seed_boxes:
            break

        for g in all_geoms:
            if id(g) in selected_ids:
                continue
            layer_u = upper(g.layer)
            if layer_u not in profile_layers:
                continue
            if search_boundary is not None and not g.bbox_obj.intersects(search_boundary):
                continue
            if not geom_belongs_to_anchor_by_bbox(g, origin, all_centers, cfg, tol=max(gap_tol * 2.0, 300.0)):
                continue
            if min(bbox_gap(g.bbox_obj, b) for b in seed_boxes) <= gap_tol:
                selected.append(g)
                selected_ids.add(id(g))
                changed = True

    return unique_geoms(selected)


def add_clipped_secondary_geoms(
    all_geoms: list[GeomRec],
    selected_geoms: list[GeomRec],
    origin: tuple[float, float],
    all_centers: list[tuple[float, float]],
    window: BBox | None,
    cfg: Config,
) -> list[GeomRec]:
    # Keep profiles complete. Only LB / GC / MS-TO / MS-J are clipped.
    selected_without_secondary = [g for g in selected_geoms if upper(g.layer) not in secondary_clip_layers()]
    profile_boxes = [g.bbox_obj for g in selected_without_secondary if upper(g.layer) in primary_profile_layers()]
    anchor_boxes = [g.bbox_obj for g in selected_without_secondary if upper(g.layer) == "USER"]
    base_box = merge_bboxes(profile_boxes or anchor_boxes)
    if base_box is None:
        base_box = window
    if base_box is None:
        return selected_without_secondary

    # Secondary members are allowed slightly beyond the profile envelope, then clipped.
    boundary = base_box.expand(450.0)
    out = list(selected_without_secondary)
    for g in all_geoms:
        layer_u = upper(g.layer)
        if layer_u not in secondary_clip_layers():
            continue
        if not g.bbox_obj.intersects(boundary):
            continue
        if not geom_belongs_to_anchor_by_bbox(g, origin, all_centers, cfg, tol=300.0):
            continue
        out.extend(clip_secondary_geom_to_boundary(g, boundary))
    return unique_geoms(out)


def finalize_node_copy_geoms(
    all_geoms: list[GeomRec],
    selected_geoms: list[GeomRec],
    origin: tuple[float, float],
    all_centers: list[tuple[float, float]],
    window: BBox | None,
    cfg: Config,
) -> list[GeomRec]:
    complete = expand_complete_primary_profiles(all_geoms, selected_geoms, origin, all_centers, window, cfg)
    complete = add_clipped_secondary_geoms(all_geoms, complete, origin, all_centers, window, cfg)
    return unique_geoms(complete)


def entity_color(e) -> int | None:
    try:
        color = int(e.dxf.get("color", 256))
        if color == 256:
            return None
        return color
    except Exception:
        return None


def entity_layer(e) -> str:
    try:
        return str(e.dxf.get("layer", ""))
    except Exception:
        return ""


def entity_handle(e) -> str:
    try:
        return str(e.dxf.handle)
    except Exception:
        return ""


def entity_is_invisible(e) -> bool:
    try:
        return int(e.dxf.get("invisible", 0) or 0) != 0
    except Exception:
        return False


def text_insert_point(e) -> tuple[float, float]:
    for key in ("insert", "location", "align_point"):
        try:
            p = e.dxf.get(key)
            if p is not None:
                return (float(p[0]), float(p[1]))
        except Exception:
            pass
    return (0.0, 0.0)


def text_height(e) -> float:
    try:
        return float(e.dxf.get("height", 1.0))
    except Exception:
        return 1.0


def text_rotation(e) -> float:
    try:
        return math.radians(float(e.dxf.get("rotation", 0.0)))
    except Exception:
        return 0.0


def get_text_string(e) -> str:
    try:
        if upper(e.dxftype()) == "MTEXT":
            return e.plain_text()
        return str(e.dxf.get("text", ""))
    except Exception:
        return ""


def inherit_layer(child_layer: str, parent_layer: str) -> str:
    child_u = upper(child_layer)
    if child_u == "0" and parent_layer:
        return parent_layer
    return child_layer


def set_entity_layer_safe(e, layer: str):
    try:
        if layer:
            e.dxf.layer = layer
    except Exception:
        pass
    return e


def iter_entity_flat_recursive(e, parent_layer: str = "", depth: int = 0, max_depth: int = 12):
    if not getattr(e, "is_alive", True):
        return

    t = upper(e.dxftype())
    raw_layer = entity_layer(e)
    effective_layer = inherit_layer(raw_layer, parent_layer)

    if t == "INSERT":
        insert_layer = effective_layer

        # Keep the INSERT itself so node anchor blocks such as 尺寸分格点 can be used as real anchors.
        yield set_entity_layer_safe(e, insert_layer)

        # 关键：优先读取块参照当前属性值。
        # 这里读到的更可能是 01 / 5008。
        try:
            for attrib in getattr(e, "attribs", []):
                attrib_layer = inherit_layer(entity_layer(attrib), insert_layer)
                yield set_entity_layer_safe(attrib, attrib_layer)
        except Exception:
            pass

        if depth >= max_depth:
            yield set_entity_layer_safe(e, insert_layer)
            return

        # 再展开块内几何。这里主要用于取圆、线、剖切线。
        # ATTDEF 是默认属性定义，跳过，避免读到 1 / PE-101。
        try:
            for ve in e.virtual_entities():
                if upper(ve.dxftype()) == "ATTDEF":
                    continue

                ve_layer = inherit_layer(entity_layer(ve), insert_layer)
                ve = set_entity_layer_safe(ve, ve_layer)

                yield from iter_entity_flat_recursive(
                    ve,
                    parent_layer=insert_layer,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
        except Exception:
            yield set_entity_layer_safe(e, insert_layer)

        return

    yield set_entity_layer_safe(e, effective_layer)


def iter_layout_entities_flat(layout):
    for e in layout:
        yield from iter_entity_flat_recursive(e, parent_layer="", depth=0, max_depth=12)

def collect_texts_circles_segments(doc, flatten_inserts: bool = True) -> tuple[list[TextRec], list[CircleRec], list[SegmentRec]]:
    texts: list[TextRec] = []
    circles: list[CircleRec] = []
    segments: list[SegmentRec] = []
    msp = doc.modelspace()
    iterator = iter_layout_entities_flat(msp) if flatten_inserts else iter(msp)

    for e in iterator:
        if entity_is_invisible(e):
            continue
        t = upper(e.dxftype())
        layer = entity_layer(e)
        color = entity_color(e)
        handle = entity_handle(e)

        if t in TEXT_TYPES:
            x, y = text_insert_point(e)
            raw = get_text_string(e)
            texts.append(TextRec(
                text=raw,
                clean=clean_text(raw),
                x=x,
                y=y,
                height=text_height(e),
                rotation=text_rotation(e),
                layer=layer,
                color=color,
                dxftype=t,
            ))
            continue

        if t == "CIRCLE":
            try:
                c = e.dxf.center
                r = float(e.dxf.radius)
                circles.append(CircleRec(float(c[0]), float(c[1]), r, layer, color, handle))
            except Exception:
                pass
            continue

        if t == "LINE":
            try:
                s = e.dxf.start
                p = e.dxf.end
                segments.append(SegmentRec(
                    float(s[0]),
                    float(s[1]),
                    float(p[0]),
                    float(p[1]),
                    layer,
                    color,
                    t,
                    handle,
                    0.0,
                    0.0,
                    0.0,
                ))
            except Exception:
                pass
            continue

        if t == "LWPOLYLINE":
            try:
                const_width = float(e.dxf.get("const_width", 0.0) or 0.0)

                # xyseb = x, y, start_width, end_width, bulge
                pts = [
                    (
                        float(p[0]),
                        float(p[1]),
                        float(p[2] or 0.0),
                        float(p[3] or 0.0),
                        float(p[4] or 0.0),
                    )
                    for p in e.get_points("xyseb")
                ]

                for i in range(len(pts) - 1):
                    x1, y1, sw, ew, _bulge = pts[i]
                    x2, y2 = pts[i + 1][0], pts[i + 1][1]
                    segments.append(SegmentRec(
                        x1,
                        y1,
                        x2,
                        y2,
                        layer,
                        color,
                        t,
                        handle,
                        sw,
                        ew,
                        const_width,
                    ))

                if getattr(e, "closed", False) and len(pts) > 2:
                    x1, y1, sw, ew, _bulge = pts[-1]
                    x2, y2 = pts[0][0], pts[0][1]
                    segments.append(SegmentRec(
                        x1,
                        y1,
                        x2,
                        y2,
                        layer,
                        color,
                        t,
                        handle,
                        sw,
                        ew,
                        const_width,
                    ))

            except Exception:
                pass
            continue

        if t == "POLYLINE":
            try:
                pts = [(float(v.dxf.location[0]), float(v.dxf.location[1])) for v in e.vertices]
                for i in range(len(pts) - 1):
                    segments.append(SegmentRec(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], layer, color, t, handle))
            except Exception:
                pass

    return texts, circles, segments


def entity_to_geom(e, include_text: bool = False) -> GeomRec | None:
    if entity_is_invisible(e):
        return None
    t = upper(e.dxftype())
    layer = entity_layer(e)
    color = entity_color(e)
    handle = entity_handle(e)

    try:
        if t == "LINE":
            s = e.dxf.start
            p = e.dxf.end
            pts = [(float(s[0]), float(s[1])), (float(p[0]), float(p[1]))]
            box = bbox_from_points(pts)
            return GeomRec(t, layer, color, {"start": pts[0], "end": pts[1]}, box.to_list(), handle)

        if t == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            if len(pts) < 2:
                return None
            box = bbox_from_points(pts)
            return GeomRec(t, layer, color, {"points": pts, "closed": bool(getattr(e, "closed", False))}, box.to_list(), handle)

        if t == "POLYLINE":
            pts = [(float(v.dxf.location[0]), float(v.dxf.location[1])) for v in e.vertices]
            if len(pts) < 2:
                return None
            box = bbox_from_points(pts)
            return GeomRec("LWPOLYLINE", layer, color, {"points": pts, "closed": False}, box.to_list(), handle)

        if t == "CIRCLE":
            c = e.dxf.center
            r = float(e.dxf.radius)
            box = BBox(float(c[0]) - r, float(c[1]) - r, float(c[0]) + r, float(c[1]) + r)
            return GeomRec(t, layer, color, {"center": (float(c[0]), float(c[1])), "radius": r}, box.to_list(), handle)

        if t == "ARC":
            c = e.dxf.center
            r = float(e.dxf.radius)
            box = BBox(float(c[0]) - r, float(c[1]) - r, float(c[0]) + r, float(c[1]) + r)
            return GeomRec(t, layer, color, {
                "center": (float(c[0]), float(c[1])),
                "radius": r,
                "start_angle": float(e.dxf.start_angle),
                "end_angle": float(e.dxf.end_angle),
            }, box.to_list(), handle)

        if t == "ELLIPSE":
            pts = approximate_ellipse(e, steps=72)
            if len(pts) < 2:
                return None
            box = bbox_from_points(pts)
            return GeomRec("LWPOLYLINE", layer, color, {"points": pts, "closed": False}, box.to_list(), handle)

        if t == "SPLINE":
            pts = approximate_spline(e, steps=96)
            if len(pts) < 2:
                return None
            box = bbox_from_points(pts)
            return GeomRec("LWPOLYLINE", layer, color, {"points": pts, "closed": False}, box.to_list(), handle)

        if t == "INSERT":
            x, y = text_insert_point(e)
            name = ""
            try:
                name = str(e.dxf.get("name", ""))
            except Exception:
                pass
            box = BBox(x - 5.0, y - 5.0, x + 5.0, y + 5.0)
            return GeomRec(t, layer, color, {"insert": (x, y), "name": name}, box.to_list(), handle)

        if include_text and t in {"TEXT", "MTEXT"}:
            x, y = text_insert_point(e)
            h = text_height(e)
            box = BBox(x, y, x + h * max(1.0, len(get_text_string(e)) * 0.55), y + h)
            return GeomRec(t, layer, color, {
                "point": (x, y),
                "height": h,
                "rotation": text_rotation(e),
                "text": get_text_string(e),
            }, box.to_list(), handle)

    except Exception:
        return None
    return None


def approximate_ellipse(e, steps: int = 72) -> list[tuple[float, float]]:
    try:
        c = e.dxf.center
        major = e.dxf.major_axis
        ratio = float(e.dxf.ratio)
        start = float(e.dxf.get("start_param", 0.0))
        end = float(e.dxf.get("end_param", math.tau))
        mx, my = float(major[0]), float(major[1])
        minor = (-my * ratio, mx * ratio)
        pts = []
        count = max(8, steps)
        for i in range(count + 1):
            t = start + (end - start) * i / count
            x = float(c[0]) + mx * math.cos(t) + minor[0] * math.sin(t)
            y = float(c[1]) + my * math.cos(t) + minor[1] * math.sin(t)
            pts.append((x, y))
        return pts
    except Exception:
        return []


def approximate_spline(e, steps: int = 96) -> list[tuple[float, float]]:
    try:
        pts = [(float(p[0]), float(p[1])) for p in e.flattening(distance=1.0, segments=steps)]
        return pts
    except Exception:
        try:
            return [(float(p[0]), float(p[1])) for p in e.control_points]
        except Exception:
            return []


def collect_geoms(doc, include_text: bool = False) -> list[GeomRec]:
    geoms: list[GeomRec] = []
    for e in iter_layout_entities_flat(doc.modelspace()):
        geom = entity_to_geom(e, include_text=include_text)
        if geom is not None and geom.type in DEFAULT_NODE_KEEP_TYPES:
            geoms.append(geom)
    return geoms


def is_drawing_no(value: str, cfg: Config) -> bool:
    return extract_drawing_no(value, cfg) != ""

def is_section_no(value: str) -> bool:
    digits = numeric_text(value)
    return digits in {"1", "2", "3", "4", "01", "02", "03", "04"}

def match_cutline_width(seg: SegmentRec, cfg: Config) -> bool:
    if not cfg.cutline_widths:
        return True

    w = seg.display_width
    for target_w in cfg.cutline_widths:
        if abs(w - target_w) <= cfg.cutline_width_tol:
            return True

    return False


def callout_block_name(e) -> str:
    try:
        return upper(e.dxf.get("name", ""))
    except Exception:
        return ""


def attrib_tag_value_map(insert) -> dict[str, Any]:
    values: dict[str, Any] = {}
    try:
        attribs = list(getattr(insert, "attribs", []))
    except Exception:
        attribs = []
    for a in attribs:
        try:
            tag = upper(a.dxf.get("tag", ""))
            if tag:
                values[tag] = a
        except Exception:
            pass
    return values


def first_attrib_by_tags(attr_map: dict[str, Any], tags: set[str]):
    tags_u = {upper(t) for t in tags}
    for tag in tags_u:
        if tag in attr_map:
            return attr_map[tag]
    return None


def collect_block_callouts(doc, segments: list[SegmentRec], cfg: Config) -> list[CalloutRec]:
    """Read real index blocks from INSERT attributes.

    Current project rule:
    block name = horizontal
    section tag = 1, value like 01
    drawing tag = PE-101, value like 5008
    """
    block_names = {upper(x) for x in cfg.callout_block_names}
    layer_filter = {upper(x) for x in cfg.callout_layers}
    out: list[CalloutRec] = []
    seen: set[tuple[str, str, float, float]] = set()

    def scan_layout(layout, parent_layer: str = "", depth: int = 0) -> None:
        if depth > 8:
            return
        for e in layout:
            if not getattr(e, "is_alive", True):
                continue
            if upper(e.dxftype()) != "INSERT":
                continue

            raw_layer = entity_layer(e)
            effective_layer = inherit_layer(raw_layer, parent_layer)
            name = callout_block_name(e)

            # Do not make block name a hard gate.
            # In this project the visible block name may be horizontal / vertical-1,
            # while AutoCAD can expose dynamic blocks as anonymous names such as *Uxxx in DXF.
            # The reliable identifiers are the attribute tags: section tag 1 and drawing tag PE-101 / DT-101.
            # We still keep block_names as a preference for debugging, but any INSERT carrying both
            # required attributes is allowed. This restores the previous working behavior where 4001
            # callouts were detected.
            name_matches = (not block_names) or (name in block_names)

            if layer_filter and upper(effective_layer) not in layer_filter and name_matches:
                # A matching-name index block on a filtered-out layer should be skipped.
                continue

            attr_map = attrib_tag_value_map(e)
            sec_attr = first_attrib_by_tags(attr_map, cfg.callout_section_tags)
            drw_attr = first_attrib_by_tags(attr_map, cfg.callout_drawing_tags)
            if sec_attr is None or drw_attr is None:
                # If this INSERT is a container block, continue into its block definition.
                # This is important for nested dynamic blocks, but does not replace attribute scanning.
                try:
                    block = doc.blocks.get(e.dxf.name)
                    scan_layout(block, effective_layer, depth + 1)
                except Exception:
                    pass
                continue

            sec_clean = clean_text(get_text_string(sec_attr))
            drw_clean = clean_text(get_text_string(drw_attr))
            if not is_section_no(sec_clean):
                continue
            drawing_no = extract_drawing_no(drw_clean, cfg)
            if not drawing_no:
                continue
            section_no = numeric_text(sec_clean).zfill(2)

            sx, sy = text_insert_point(sec_attr)
            dx, dy = text_insert_point(drw_attr)
            try:
                ip = e.dxf.insert
                cx, cy = float(ip[0]), float(ip[1])
            except Exception:
                cx = (sx + dx) / 2.0
                cy = (sy + dy) / 2.0
            h = max(text_height(sec_attr), text_height(drw_attr), 1.0)
            # Use a conservative symbol radius only for filtering inside the callout symbol.
            # Dynamic block attributes can have large text height, so do not let h*4 dominate.
            r = max(dist((sx, sy), (dx, dy)) * 0.75, h * 1.5, 120.0)

            key = (drawing_no, section_no, round(cx, 1), round(cy, 1))
            if key in seen:
                continue
            seen.add(key)

            pseudo = CircleRec(cx, cy, r, effective_layer, entity_color(e), entity_handle(e))
            cutline, placement, score, status = find_cutline_and_placement(pseudo, segments, cfg)
            out.append(CalloutRec(
                callout_id=f"B{len(out) + 1:04d}_{drawing_no}_{section_no}",
                drawing_no=drawing_no,
                section_no=section_no,
                circle_center=[cx, cy],
                circle_radius=r,
                section_text_point=[sx, sy],
                drawing_text_point=[dx, dy],
                cutline=cutline,
                placement_point=[placement[0], placement[1]],
                score=score,
                status="block_" + status,
            ))

    scan_layout(doc.modelspace())
    out.sort(key=lambda c: (c.drawing_no, c.section_no, c.circle_center[1], c.circle_center[0]))
    return out


def find_callouts(
    texts: list[TextRec],
    circles: list[CircleRec],
    segments: list[SegmentRec],
    cfg: Config,
) -> list[CalloutRec]:
    callouts: list[CalloutRec] = []
    seen = set()

    callout_layer_filter = {upper(x) for x in cfg.callout_layers}
    if callout_layer_filter:
        texts = [t for t in texts if upper(t.layer) in callout_layer_filter]

    for idx, circle in enumerate(circles):
        if not (cfg.callout_min_radius <= circle.r <= cfg.callout_max_radius):
            continue

        center = circle.center
        inside_limit = circle.r * cfg.text_inside_radius_factor
        near_limit = circle.r * cfg.text_near_radius_factor
        nearby = [t for t in texts if dist(t.point, center) <= near_limit]
        if not nearby:
            continue

        sections = [t for t in nearby if is_section_no(t.clean)]
        drawings = [t for t in nearby if is_drawing_no(t.clean, cfg)]
        if not sections or not drawings:
            continue

        def section_score(t: TextRec) -> float:
            d = dist(t.point, center)
            vertical_bonus = -0.25 * circle.r if t.y >= circle.y else 0.0
            inside_penalty = 0.0 if d <= inside_limit else circle.r
            return d + inside_penalty + vertical_bonus

        def drawing_score(t: TextRec) -> float:
            d = dist(t.point, center)
            vertical_bonus = -0.25 * circle.r if t.y <= circle.y else 0.0
            inside_penalty = 0.0 if d <= inside_limit else circle.r
            return d + inside_penalty + vertical_bonus

        sec = min(sections, key=section_score)
        drw = min(drawings, key=drawing_score)
        drawing_no = extract_drawing_no(drw.clean, cfg)
        section_no = numeric_text(sec.clean).zfill(2)

        key = (round(circle.x, 3), round(circle.y, 3), drawing_no, section_no)
        if key in seen:
            continue
        seen.add(key)

        cutline, placement, cut_score, status = find_cutline_and_placement(circle, segments, cfg)

        callouts.append(CalloutRec(
            callout_id=f"C{idx + 1:04d}_{drawing_no}_{section_no}",
            drawing_no=drawing_no,
            section_no=section_no,
            circle_center=[circle.x, circle.y],
            circle_radius=circle.r,
            section_text_point=[sec.x, sec.y],
            drawing_text_point=[drw.x, drw.y],
            cutline=cutline,
            placement_point=[placement[0], placement[1]],
            score=cut_score,
            status=status,
        ))

    callouts.sort(key=lambda c: (c.drawing_no, c.section_no, c.circle_center[1], c.circle_center[0]))
    return callouts


def find_callouts_by_text_pairs(
    texts: list[TextRec],
    segments: list[SegmentRec],
    cfg: Config,
) -> list[CalloutRec]:
    callouts: list[CalloutRec] = []
    seen = set()

    callout_layer_filter = {upper(x) for x in cfg.callout_layers}
    if callout_layer_filter:
        texts = [t for t in texts if upper(t.layer) in callout_layer_filter]

    drawings = [t for t in texts if is_drawing_no(t.clean, cfg)]
    sections = [t for t in texts if is_section_no(t.clean)]

    for drw in drawings:
        candidates: list[tuple[float, TextRec]] = []

        for sec in sections:
            dx = abs(sec.x - drw.x)
            dy = sec.y - drw.y
            h = max(drw.height, sec.height, 1.0)

            max_dx = h * 10.0
            min_dy = h * 0.2
            max_dy = h * 14.0

            if dx <= max_dx and min_dy <= dy <= max_dy:
                score = dx + abs(dy - h * 3.0)
                candidates.append((score, sec))

        if not candidates:
            continue

        candidates.sort(key=lambda item: item[0])
        sec = candidates[0][1]

        drawing_no = extract_drawing_no(drw.clean, cfg)
        section_no = numeric_text(sec.clean).zfill(2)

        key = (round(drw.x, 2), round(drw.y, 2), drawing_no, section_no)
        if key in seen:
            continue
        seen.add(key)

        cx = (drw.x + sec.x) / 2.0
        cy = (drw.y + sec.y) / 2.0
        r = max(dist(drw.point, sec.point) * 0.75, max(drw.height, sec.height, 1.0) * 4.0, 20.0)

        pseudo_circle = CircleRec(
            x=cx,
            y=cy,
            r=r,
            layer="ST_TEXT_PAIR_CALLOUT",
            color=None,
            handle="",
        )

        cutline, placement, cut_score, status = find_cutline_and_placement(pseudo_circle, segments, cfg)

        callouts.append(CalloutRec(
            callout_id=f"T{len(callouts) + 1:04d}_{drawing_no}_{section_no}",
            drawing_no=drawing_no,
            section_no=section_no,
            circle_center=[cx, cy],
            circle_radius=r,
            section_text_point=[sec.x, sec.y],
            drawing_text_point=[drw.x, drw.y],
            cutline=cutline,
            placement_point=[placement[0], placement[1]],
            score=cut_score,
            status="text_pair_" + status,
        ))

    callouts.sort(key=lambda c: (c.drawing_no, c.section_no, c.circle_center[1], c.circle_center[0]))
    return callouts


def ray_segment_intersection(
    origin: tuple[float, float],
    direction: tuple[float, float],
    seg: SegmentRec,
    max_t: float,
    tol: float = 1e-6,
) -> tuple[float, float, float] | None:
    ox, oy = origin
    dx, dy = direction
    sx, sy = seg.x1, seg.y1
    vx, vy = seg.x2 - seg.x1, seg.y2 - seg.y1
    den = dx * (-vy) - dy * (-vx)
    if abs(den) < tol:
        return None
    qx, qy = sx - ox, sy - oy
    t = (qx * (-vy) - qy * (-vx)) / den
    u = (dx * qy - dy * qx) / den
    if t < -tol or t > max_t + tol:
        return None
    if u < -tol or u > 1.0 + tol:
        return None
    return (ox + dx * t, oy + dy * t, t)



def infinite_line_segment_intersection(
    origin: tuple[float, float],
    direction: tuple[float, float],
    seg: SegmentRec,
    max_abs_t: float,
    tol: float = 1e-6,
) -> tuple[float, float, float] | None:
    """Intersection between an infinite axis and a finite segment.

    t is signed distance along direction from origin.
    This is used for callout symbol centerlines, where the visible WZ line inside
    the callout block only defines an axis. The real target can be on either side.
    """
    ox, oy = origin
    dx, dy = direction
    sx, sy = seg.x1, seg.y1
    vx, vy = seg.x2 - seg.x1, seg.y2 - seg.y1
    den = dx * (-vy) - dy * (-vx)
    if abs(den) < tol:
        return None
    qx, qy = sx - ox, sy - oy
    t = (qx * (-vy) - qy * (-vx)) / den
    u = (dx * qy - dy * qx) / den
    if abs(t) > max_abs_t + tol:
        return None
    if u < -tol or u > 1.0 + tol:
        return None
    return (ox + dx * t, oy + dy * t, t)

def is_callout_symbol_chord(seg: SegmentRec, circle: CircleRec) -> bool:
    center = circle.center
    d_mid = point_to_segment_distance(center, seg.p1, seg.p2)
    d1 = dist(center, seg.p1)
    d2 = dist(center, seg.p2)
    r = max(float(circle.r or 0.0), 1.0)
    return d_mid <= max(r * 0.08, 20.0) and max(d1, d2) <= r * 1.08


def find_cutline_and_placement(
    circle: CircleRec,
    segments: list[SegmentRec],
    cfg: Config,
) -> tuple[dict[str, Any] | None, tuple[float, float], float, str]:
    center = circle.center
    layer_filter = {upper(x) for x in cfg.cutline_layers}
    color_filter = set(cfg.cutline_colors)
    target_layers = {upper(x) for x in cfg.target_intersection_layers}
    min_len = max(float(cfg.cutline_min_length_abs or 0.0), 20.0)
    max_len = float(cfg.cutline_max_length_abs or 0.0)
    search_r = max(circle.r * cfg.cutline_max_radius_factor, 1200.0)

    cut_candidates: list[tuple[float, SegmentRec, int]] = []
    rejected_symbol_chords = 0

    for seg in segments:
        layer_u = upper(seg.layer)
        if layer_filter and layer_u not in layer_filter:
            continue
        if color_filter and seg.color is not None and seg.color not in color_filter:
            continue
        if seg.length < min_len:
            continue
        if max_len > 0.0 and seg.length > max_len:
            continue
        if seg.display_width > 0.5:
            continue

        dx = abs(seg.x2 - seg.x1)
        dy = abs(seg.y2 - seg.y1)
        long_side = max(dx, dy)
        short_side = min(dx, dy)
        if long_side <= 1e-9:
            continue
        if short_side / long_side > 0.20:
            continue

        if is_callout_symbol_chord(seg, circle):
            rejected_symbol_chords += 1
            continue

        d1 = dist(center, seg.p1)
        d2 = dist(center, seg.p2)
        near_d = min(d1, d2)
        far_d = max(d1, d2)
        line_d = point_to_segment_distance(center, seg.p1, seg.p2)

        # The real WZ cutline extension has one end near the symbol and the other end going outward.
        if near_d > search_r and line_d > search_r:
            continue
        if far_d <= max(circle.r * 0.80, 100.0):
            continue

        score = 0.0
        score += min(near_d, line_d) / max(circle.r, 1.0)
        if far_d >= circle.r * 1.05:
            score -= 2.0
        if line_d <= circle.r * 0.20 or near_d <= circle.r * 1.50:
            score -= 1.0
        if seg.color in color_filter:
            score -= 0.5
        cut_candidates.append((score, seg, rejected_symbol_chords))

    if not cut_candidates:
        cutline = {
            "role": "no_wz_extension_cutline",
            "rejected_symbol_chords": rejected_symbol_chords,
            "intersection_candidates": [],
            "near_target_probe": [],
        }
        return cutline, center, 9999.0, "no_wz_extension_cutline"

    target_segments = []
    for other in segments:
        other_layer = upper(other.layer)
        if target_layers and other_layer not in target_layers:
            continue
        if other.length < float(cfg.target_intersection_min_length or 0.0):
            continue
        target_segments.append(other)

    best_result: tuple[float, SegmentRec, tuple[float, float], list[dict[str, Any]], list[dict[str, Any]]] | None = None

    for cut_score, cut, _ in sorted(cut_candidates, key=lambda x: x[0])[:80]:
        d1 = dist(center, cut.p1)
        d2 = dist(center, cut.p2)
        far = cut.p1 if d1 >= d2 else cut.p2
        vx = far[0] - center[0]
        vy = far[1] - center[1]
        vlen = math.hypot(vx, vy)
        if vlen <= 1e-9:
            continue
        direction = (vx / vlen, vy / vlen)
        max_t = max(float(cfg.target_intersection_extend or 0.0), vlen + float(cfg.target_intersection_snap_tol or 0.0), 2000.0)

        # Dynamic callout blocks often expose the internal horizontal divider as a WZ line.
        # That line gives the correct axis, but its two endpoints do not reliably indicate the facade side.
        # In this case we evaluate both sides of the WZ axis and prefer a target at a practical distance
        # from the callout symbol, so the node is less likely to be placed on the circle or triangle edge.
        cut_axis_distance = point_to_segment_distance(center, cut.p1, cut.p2)
        chord_like_axis = (
            cut_axis_distance <= max(circle.r * 0.20, 80.0)
            and cut.length <= max(circle.r * 2.75, 900.0)
        )
        preferred_t = min(max(circle.r * 2.30, 650.0), 1200.0)
        inside_symbol_t = max(circle.r * 1.22, 180.0)

        inters: list[dict[str, Any]] = []
        probes: list[dict[str, Any]] = []

        for other in target_segments:
            other_layer = upper(other.layer)
            layer_penalty = 0.0 if other_layer == "ZX" else 80.0

            if chord_like_axis:
                axis_ip = infinite_line_segment_intersection(center, direction, other, max_t)
                if axis_ip is not None:
                    px, py, t_axis = axis_ip
                    abs_t = abs(t_axis)
                    # Keep a small number of inside-symbol candidates in the debug list,
                    # but penalize them heavily so real facade intersections win.
                    symbol_penalty = 0.0
                    if abs_t <= inside_symbol_t:
                        symbol_penalty = 900.0 + (inside_symbol_t - abs_t)
                    far_penalty = 0.0
                    if abs_t > max_t * 0.92:
                        far_penalty = 250.0
                    score = abs(abs_t - preferred_t) + symbol_penalty + far_penalty + layer_penalty
                    inters.append({
                        "kind": "axis_segment",
                        "point": [px, py],
                        "layer": other.layer,
                        "type": other.source_type,
                        "color": other.color,
                        "length": other.length,
                        "ray_t": t_axis,
                        "abs_axis_t": abs_t,
                        "cutline_far_t": vlen,
                        "distance_to_cutline_far_end": abs(abs_t - vlen),
                        "extension_distance": max(0.0, abs_t - vlen),
                        "preferred_axis_t": preferred_t,
                        "inside_symbol_penalty": symbol_penalty,
                        "score": score,
                        "x1": other.x1,
                        "y1": other.y1,
                        "x2": other.x2,
                        "y2": other.y2,
                    })
                    continue

            direct_ip = segment_intersection(cut, other)
            if direct_ip is not None:
                if dist(direct_ip, center) > max(circle.r * 1.02, 80.0):
                    t_direct = max(0.0, (direct_ip[0] - center[0]) * direction[0] + (direct_ip[1] - center[1]) * direction[1])
                    end_distance = abs(t_direct - vlen)
                    score = end_distance + layer_penalty
                    inters.append({
                        "kind": "direct_segment",
                        "point": [direct_ip[0], direct_ip[1]],
                        "layer": other.layer,
                        "type": other.source_type,
                        "color": other.color,
                        "length": other.length,
                        "ray_t": t_direct,
                        "cutline_far_t": vlen,
                        "distance_to_cutline_far_end": end_distance,
                        "extension_distance": 0.0,
                        "score": score,
                        "x1": other.x1,
                        "y1": other.y1,
                        "x2": other.x2,
                        "y2": other.y2,
                    })
                    continue
            ip_t = ray_segment_intersection(center, direction, other, max_t)
            if ip_t is not None:
                px, py, t = ip_t
                if dist((px, py), center) <= max(circle.r * 1.02, 80.0):
                    continue
                end_distance = abs(t - vlen)
                extension_distance = max(0.0, t - vlen)
                score = end_distance + extension_distance * 0.25 + layer_penalty
                inters.append({
                    "kind": "ray_segment",
                    "point": [px, py],
                    "layer": other.layer,
                    "type": other.source_type,
                    "color": other.color,
                    "length": other.length,
                    "ray_t": t,
                    "cutline_far_t": vlen,
                    "distance_to_cutline_far_end": end_distance,
                    "extension_distance": extension_distance,
                    "score": score,
                    "x1": other.x1,
                    "y1": other.y1,
                    "x2": other.x2,
                    "y2": other.y2,
                })
                continue

            # diagnostic only: nearby target lines that almost touch the axis or ray
            a = other.p1
            b = other.p2
            da = abs((a[0] - center[0]) * direction[1] - (a[1] - center[1]) * direction[0])
            db = abs((b[0] - center[0]) * direction[1] - (b[1] - center[1]) * direction[0])
            d_ray = min(da, db, point_to_segment_distance(center, a, b))
            if d_ray <= float(cfg.target_intersection_snap_tol or 0.0):
                probes.append({
                    "distance_to_ray": d_ray,
                    "layer": other.layer,
                    "type": other.source_type,
                    "color": other.color,
                    "length": other.length,
                    "x1": other.x1,
                    "y1": other.y1,
                    "x2": other.x2,
                    "y2": other.y2,
                })

        inters.sort(key=lambda d: d.get("score", 0.0))
        probes.sort(key=lambda d: d.get("distance_to_ray", 0.0))
        if inters:
            point = tuple(inters[0]["point"])
            total_score = cut_score + inters[0].get("score", 0.0) / max(circle.r, 1.0)
            if best_result is None or total_score < best_result[0]:
                best_result = (total_score, cut, point, inters[: int(cfg.target_intersection_max_candidates or 20)], probes[:20])

    if best_result is None:
        cut_score, cut, _ = sorted(cut_candidates, key=lambda x: x[0])[0]
        cutline = {
            "x1": cut.x1,
            "y1": cut.y1,
            "x2": cut.x2,
            "y2": cut.y2,
            "layer": cut.layer,
            "color": cut.color,
            "source_type": cut.source_type,
            "handle": cut.handle,
            "length": cut.length,
            "display_width": cut.display_width,
            "role": "wz_extension_ray_no_target_intersection",
            "rejected_symbol_chords": rejected_symbol_chords,
            "intersection_candidates": [],
            "near_target_probe": [],
        }
        return cutline, center, cut_score, "no_target_intersection"

    total_score, cut, point, inters, probes = best_result
    cutline = {
        "x1": cut.x1,
        "y1": cut.y1,
        "x2": cut.x2,
        "y2": cut.y2,
        "layer": cut.layer,
        "color": cut.color,
        "source_type": cut.source_type,
        "handle": cut.handle,
        "length": cut.length,
        "display_width": cut.display_width,
        "role": "wz_extension_ray",
        "rejected_symbol_chords": rejected_symbol_chords,
        "intersection_candidates": inters,
        "near_target_probe": probes,
    }
    return cutline, point, total_score, "target_intersection_detected"

def select_detail_title_texts(texts: list[TextRec], cfg: Config) -> dict[str, TextRec]:
    by_no: dict[str, list[TextRec]] = defaultdict(list)
    for t in texts:
        if cfg.detail_title_min_height > 0 and t.height < cfg.detail_title_min_height:
            continue
        drawing_no = extract_drawing_no(t.clean, cfg)
        if drawing_no:
            by_no[drawing_no].append(t)

    selected: dict[str, TextRec] = {}
    for drawing_no, items in by_no.items():
        items.sort(key=lambda t: (t.height, -abs(t.x), -abs(t.y)), reverse=True)
        selected[drawing_no] = items[0]
    return selected


def build_node_regions(detail_texts: list[TextRec], detail_geoms: list[GeomRec], cfg: Config) -> tuple[dict[str, NodeRegion], dict[str, list[GeomRec]]]:
    titles = select_detail_title_texts(detail_texts, cfg)
    if not titles:
        return {}, {}

    keep_layers = {upper(x) for x in cfg.node_keep_layers}
    drop_layers = {upper(x) for x in cfg.node_drop_layers}
    filtered_geoms = []
    for geom in detail_geoms:
        layer_u = upper(geom.layer)
        if drop_layers and layer_u in drop_layers:
            continue
        if should_drop_circle_geom(geom, cfg) and not is_anchor_geom(geom, cfg):
            continue
        if keep_layers and layer_u not in keep_layers and not is_anchor_geom(geom, cfg):
            continue
        if not cfg.include_node_text and geom.type in {"TEXT", "MTEXT"}:
            continue
        filtered_geoms.append(geom)

    title_items = list(titles.items())
    assigned: dict[str, list[GeomRec]] = {drawing_no: [] for drawing_no in titles}
    for geom in filtered_geoms:
        c = geom.center
        drawing_no, title = min(title_items, key=lambda item: dist(c, item[1].point))
        assigned[drawing_no].append(geom)

    regions: dict[str, NodeRegion] = {}
    pruned_assigned: dict[str, list[GeomRec]] = {}
    for drawing_no, geoms in assigned.items():
        title = titles[drawing_no]
        boxes = [g.bbox_obj for g in geoms]
        box = merge_bboxes(boxes)
        if box is None:
            box = BBox(title.x - 10.0, title.y - 10.0, title.x + 10.0, title.y + 10.0)
        # Do not remove configured node layers here. Secondary layers such as LB / GC / MS-TO / MS-J
        # may contain long members; they are clipped later during node copy, not deleted here.
        node_layers_u = configured_node_layers(cfg)
        pruned = [
            g for g in geoms
            if upper(g.layer) in node_layers_u
            or is_anchor_geom(g, cfg)
            or not is_large_frame_geom(g, box, cfg.exclude_large_frame_ratio)
        ]
        pruned_box = merge_bboxes([g.bbox_obj for g in pruned]) or box
        regions[drawing_no] = NodeRegion(
            drawing_no=drawing_no,
            title_point=[title.x, title.y],
            bbox=pruned_box.to_list(),
            geom_count=len(pruned),
            text_height=title.height,
        )
        pruned_assigned[drawing_no] = pruned

    return regions, pruned_assigned


def is_large_frame_geom(geom: GeomRec, region_box: BBox, ratio: float) -> bool:
    if ratio <= 0:
        return False
    gb = geom.bbox_obj
    rw = max(region_box.width, 1.0)
    rh = max(region_box.height, 1.0)
    gw = gb.width
    gh = gb.height
    if geom.type == "LWPOLYLINE" and bool(geom.data.get("closed")):
        return gw >= rw * ratio and gh >= rh * ratio
    if geom.type == "LINE":
        horizontal_border = gw >= rw * ratio and gh <= rh * 0.03
        vertical_border = gh >= rh * ratio and gw <= rw * 0.03
        return horizontal_border or vertical_border
    return False


def decide_layout(drawing_no: str, section_no: str, region: NodeRegion, callouts_by_drawing: dict[str, list[CalloutRec]], cfg: Config) -> str:
    if cfg.node_layout != "auto":
        return cfg.node_layout

    sections = sorted({
        int(c.section_no)
        for c in callouts_by_drawing.get(drawing_no, [])
        if str(c.section_no).isdigit()
    })
    max_section = max(sections) if sections else 1
    box = BBox(*region.bbox)

    # 关键修正：5000 这类三节点节点图通常是上部 01/02 左右分布，
    # 03 为下部完整节点。不能把 03 当成四象限的左下角裁掉，
    # 否则 5000/03、5022/01 一类节点会丢失左右型材。
    if max_section == 3 and 3 in sections:
        return "three_top_two_bottom_full"

    if max_section >= 4 or section_no in {"04"}:
        return "four_quadrants"

    if max_section == 2 or (section_no in {"01", "02"} and box.width >= box.height * 1.2):
        return "two_horizontal"

    return "one"


def slot_bbox(region_box: BBox, layout: str, section_no: str) -> BBox:
    sx = section_no.zfill(2)
    midx = (region_box.minx + region_box.maxx) / 2.0
    midy = (region_box.miny + region_box.maxy) / 2.0

    if layout == "one":
        return region_box

    if layout == "two_horizontal":
        if sx == "02":
            return BBox(midx, region_box.miny, region_box.maxx, region_box.maxy)
        return BBox(region_box.minx, region_box.miny, midx, region_box.maxy)

    # 三节点布局：01 左上，02 右上，03 下方完整节点。
    # 03 不再裁成左下四分之一。
    if layout == "three_top_two_bottom_full":
        if sx == "01":
            return BBox(region_box.minx, midy, midx, region_box.maxy)
        if sx == "02":
            return BBox(midx, midy, region_box.maxx, region_box.maxy)
        if sx == "03":
            return BBox(region_box.minx, region_box.miny, region_box.maxx, midy)
        return region_box

    if layout == "four_quadrants":
        if sx == "01":
            return BBox(region_box.minx, midy, midx, region_box.maxy)
        if sx == "02":
            return BBox(midx, midy, region_box.maxx, region_box.maxy)
        if sx == "03":
            return BBox(region_box.minx, region_box.miny, midx, midy)
        if sx == "04":
            return BBox(midx, region_box.miny, region_box.maxx, midy)

    return region_box

def select_node_geoms(region: NodeRegion, geoms: list[GeomRec], section_no: str, layout: str) -> tuple[list[GeomRec], tuple[float, float]]:
    rb = BBox(*region.bbox)
    sb = slot_bbox(rb, layout, section_no)
    selected = [g for g in geoms if sb.contains_point(g.center) or sb.intersects(g.bbox_obj)]
    if not selected:
        return [], sb.center
    box = merge_bboxes([g.bbox_obj for g in selected]) or sb
    return selected, box.center

def is_anchor_geom(geom: GeomRec, cfg: Config) -> bool:
    anchor_layers = {upper(x) for x in cfg.node_anchor_layers}
    if anchor_layers and upper(geom.layer) in anchor_layers:
        return True
    if geom.type == "INSERT":
        block_names = {upper(x) for x in cfg.node_anchor_block_names}
        insert_layers = {upper(x) for x in cfg.node_anchor_insert_layers}
        name = upper(geom.data.get("name", ""))
        layer = upper(geom.layer)
        if block_names and name in block_names and (not insert_layers or layer in insert_layers):
            return True
    return False


def cluster_anchor_geoms(
    anchor_geoms: list[GeomRec],
    cfg: Config,
) -> list[list[GeomRec]]:
    if not anchor_geoms:
        return []

    tol = max(float(cfg.node_anchor_cluster_tol or 0.0), 1.0)
    clusters: list[list[GeomRec]] = []

    for geom in anchor_geoms:
        gp = geom.center
        best_i: int | None = None
        best_d = float("inf")

        for i, cluster in enumerate(clusters):
            box = merge_bboxes([g.bbox_obj for g in cluster])
            if box is None:
                continue
            d = dist(gp, box.center)
            if d < best_d:
                best_d = d
                best_i = i

        if best_i is not None and best_d <= tol:
            clusters[best_i].append(geom)
        else:
            clusters.append([geom])

    return clusters


def detect_node_anchor(
    geoms: list[GeomRec],
    cfg: Config,
    reference_point: tuple[float, float] | None = None,
) -> tuple[tuple[float, float] | None, list[GeomRec]]:
    anchor_geoms = [g for g in geoms if is_anchor_geom(g, cfg)]
    if not anchor_geoms:
        return None, []

    clusters = cluster_anchor_geoms(anchor_geoms, cfg)
    if not clusters:
        return None, []

    if reference_point is None:
        box = merge_bboxes([g.bbox_obj for g in geoms])
        reference_point = box.center if box else anchor_geoms[0].center

    def cluster_score(cluster: list[GeomRec]) -> float:
        box = merge_bboxes([g.bbox_obj for g in cluster])
        if box is None:
            return float("inf")
        return dist(box.center, reference_point)

    best_cluster = min(clusters, key=cluster_score)
    best_box = merge_bboxes([g.bbox_obj for g in best_cluster])
    if best_box is None:
        return None, []

    return best_box.center, best_cluster


def anchor_window_bbox(origin: tuple[float, float], cfg: Config) -> BBox | None:
    """Return the extraction window around a node anchor.

    The USER anchor in the detail drawing is usually near the lower reference point of the node,
    so the default window is intentionally biased upward. If explicit left, right, up, or down
    distances are provided, those override the width and height defaults.
    """
    left = float(cfg.node_anchor_window_left or 0.0)
    right = float(cfg.node_anchor_window_right or 0.0)
    up = float(cfg.node_anchor_window_up or 0.0)
    down = float(cfg.node_anchor_window_down or 0.0)

    if left > 0.0 or right > 0.0 or up > 0.0 or down > 0.0:
        w = float(cfg.node_anchor_window_width or 0.0)
        h = float(cfg.node_anchor_window_height or 0.0)
        if left <= 0.0:
            left = w / 2.0 if w > 0.0 else 3000.0
        if right <= 0.0:
            right = w / 2.0 if w > 0.0 else left
        if up <= 0.0:
            up = h * 0.85 if h > 0.0 else 6000.0
        if down <= 0.0:
            down = h * 0.15 if h > 0.0 else 1000.0
        return BBox(origin[0] - left, origin[1] - down, origin[0] + right, origin[1] + up)

    w = float(cfg.node_anchor_window_width or 0.0)
    h = float(cfg.node_anchor_window_height or 0.0)
    if w <= 0.0 and h <= 0.0:
        return None
    if w <= 0.0:
        w = h
    if h <= 0.0:
        h = w

    # Default: marker is below the node, so keep more space above it.
    left = w / 2.0
    right = w / 2.0
    up = h * 0.85
    down = h * 0.15
    return BBox(origin[0] - left, origin[1] - down, origin[0] + right, origin[1] + up)


def filter_geoms_by_window(geoms: list[GeomRec], window: BBox | None) -> list[GeomRec]:
    if window is None:
        return geoms
    return [g for g in geoms if window.contains_point(g.center) or window.intersects(g.bbox_obj)]


def remove_anchor_geoms(
    geoms: list[GeomRec],
    cfg: Config,
) -> list[GeomRec]:
    if cfg.copy_node_anchor:
        return geoms
    return [g for g in geoms if not is_anchor_geom(g, cfg)]


def remove_frame_like_geoms(
    geoms: list[GeomRec],
    ratio: float = 0.92,
    critical_layers: set[str] | None = None,
) -> list[GeomRec]:
    if not geoms:
        return geoms

    critical_layers = critical_layers or set()
    box = merge_bboxes([g.bbox_obj for g in geoms])
    if box is None:
        return geoms

    rw = max(box.width, 1.0)
    rh = max(box.height, 1.0)
    cleaned: list[GeomRec] = []

    for geom in geoms:
        layer_u = upper(geom.layer)
        # XC-J / PMI-Die / USER must not be treated as frame garbage.
        # LB / GC / MS-TO / MS-J are not protected here; they are clipped by node boundary.
        if layer_u in critical_layers:
            cleaned.append(geom)
            continue

        gb = geom.bbox_obj
        gw = gb.width
        gh = gb.height

        is_closed_frame = geom.type == "LWPOLYLINE" and bool(geom.data.get("closed")) and gw >= rw * ratio and gh >= rh * ratio
        is_long_border_line = geom.type == "LINE" and (
            (gw >= rw * ratio and gh <= rh * 0.015) or
            (gh >= rh * ratio and gw <= rw * 0.015)
        )

        if is_closed_frame or is_long_border_line:
            continue
        cleaned.append(geom)

    return cleaned

def get_hidden_layer_names(doc) -> set[str]:
    hidden: set[str] = set()
    try:
        layers = doc.layers
    except Exception:
        return hidden

    for layer in layers:
        try:
            name = str(layer.dxf.name)
        except Exception:
            continue

        is_hidden = False
        try:
            color = int(layer.dxf.get("color", 7) or 7)
            if color < 0:
                is_hidden = True
        except Exception:
            pass

        try:
            flags = int(layer.dxf.get("flags", 0) or 0)
            if flags & 1:
                is_hidden = True
        except Exception:
            pass

        for method_name in ("is_off", "is_frozen"):
            try:
                method = getattr(layer, method_name, None)
                if callable(method) and method():
                    is_hidden = True
            except Exception:
                pass

        if is_hidden:
            hidden.add(upper(name))

    return hidden


def geom_length_for_filter(geom: GeomRec) -> float:
    try:
        if geom.type == "LINE":
            return dist(tuple(geom.data["start"]), tuple(geom.data["end"]))
        if geom.type == "LWPOLYLINE":
            pts = [tuple(p) for p in geom.data.get("points", [])]
            return sum(dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
        if geom.type in {"CIRCLE", "ARC"}:
            return abs(float(geom.data.get("radius", 0.0))) * 2.0
    except Exception:
        return 0.0
    return 0.0


def should_drop_circle_geom(geom: GeomRec, cfg: Config) -> bool:
    if geom.type != "CIRCLE":
        return False
    layers = {upper(x) for x in cfg.node_drop_circle_layers}
    if layers and upper(geom.layer) not in layers:
        return False
    try:
        radius = abs(float(geom.data.get("radius", 0.0) or 0.0))
    except Exception:
        return False
    rmin = float(cfg.node_drop_circle_radius_min or 0.0)
    rmax = float(cfg.node_drop_circle_radius_max or 0.0)
    return (rmin <= 0.0 or radius >= rmin) and (rmax <= 0.0 or radius <= rmax)


def filter_node_body_geoms(geoms: list[GeomRec], cfg: Config) -> list[GeomRec]:
    """Keep only node body geometry after anchor extraction.

    The detail drawing keeps frame metadata on layer 0. This function removes those frame
    layers, anchor markers, text unless explicitly requested, and any remaining frame-like
    entities.
    """
    frame_layers = {upper(x) for x in cfg.node_frame_layers}
    kept: list[GeomRec] = []

    for geom in geoms:
        layer_u = upper(geom.layer)

        is_anchor = is_anchor_geom(geom, cfg)

        if frame_layers and layer_u in frame_layers and not is_anchor:
            continue

        if should_drop_circle_geom(geom, cfg) and not is_anchor:
            continue

        if not cfg.include_node_text and geom.type in {"TEXT", "MTEXT"}:
            continue

        if is_anchor and not cfg.copy_node_anchor:
            continue

        gb = geom.bbox_obj
        if cfg.node_max_geom_width > 0 and gb.width > cfg.node_max_geom_width:
            continue
        if cfg.node_max_geom_height > 0 and gb.height > cfg.node_max_geom_height:
            continue
        if cfg.node_max_line_length > 0 and geom_length_for_filter(geom) > cfg.node_max_line_length:
            continue

        kept.append(geom)

    return remove_frame_like_geoms(kept, critical_layers=protected_frame_layers())


def anchor_cluster_center(cluster: list[GeomRec]) -> tuple[float, float]:
    box = merge_bboxes([g.bbox_obj for g in cluster])
    return box.center if box else cluster[0].center


def select_anchor_cluster_for_section(
    geoms: list[GeomRec],
    section_no: str,
    cfg: Config,
) -> tuple[tuple[float, float] | None, list[GeomRec]]:
    anchor_geoms = [g for g in geoms if is_anchor_geom(g, cfg)]
    clusters = cluster_anchor_geoms(anchor_geoms, cfg)
    if not clusters:
        return None, []

    section = int(section_no) if str(section_no).isdigit() else 1

    if len(clusters) == 1:
        center = anchor_cluster_center(clusters[0])
        return center, clusters[0]

    centers = [(anchor_cluster_center(c), c) for c in clusters]

    if len(centers) == 2:
        centers.sort(key=lambda item: item[0][0])
        idx = 0 if section <= 1 else 1
        return centers[idx][0], centers[idx][1]

    # Four-node layout: 01 top-left, 02 top-right, 03 bottom-left, 04 bottom-right.
    centers.sort(key=lambda item: (-item[0][1], item[0][0]))
    idx = max(0, min(section - 1, len(centers) - 1))
    return centers[idx][0], centers[idx][1]


def select_node_geoms_from_anchor(
    geoms: list[GeomRec],
    section_no: str,
    cfg: Config,
    section_boundary: BBox | None = None,
) -> tuple[list[GeomRec], tuple[float, float] | None, list[GeomRec], BBox | None]:
    origin, anchor_geoms = select_anchor_cluster_for_section(geoms, section_no, cfg)
    if origin is None:
        return [], None, [], None

    # Use the node section boundary from the preprocessed node region as the geometry boundary.
    # Do not use the USER anchor window as the final profile boundary, because 5000/03 and
    # 5022/01 have profiles extending far to both sides of the USER anchor.
    if section_boundary is not None:
        window = section_boundary.expand(40.0)
    else:
        window = anchor_window_bbox(origin, cfg)

    local = filter_geoms_by_window(geoms, window)

    # Limit anchor debug geometry to the selected USER cluster. Do not use this step to
    # exclude profile geometry.
    origin2, anchor_geoms2 = detect_node_anchor(local, cfg, reference_point=origin)
    if origin2 is not None:
        origin = origin2
        anchor_geoms = anchor_geoms2
        if section_boundary is not None:
            window = section_boundary.expand(40.0)
            local = filter_geoms_by_window(geoms, window)
        else:
            window = anchor_window_bbox(origin, cfg)
            local = filter_geoms_by_window(geoms, window)

    all_anchor_geoms = [g for g in geoms if is_anchor_geom(g, cfg)]
    all_clusters = cluster_anchor_geoms(all_anchor_geoms, cfg)
    all_centers = [anchor_cluster_center(c) for c in all_clusters]

    if len(all_centers) > 1:
        filtered_local: list[GeomRec] = []
        for g in local:
            layer_u = upper(g.layer)

            if is_anchor_geom(g, cfg):
                if dist(g.center, origin) <= max(cfg.node_anchor_cluster_tol * 1.5, 50.0):
                    filtered_local.append(g)
                continue

            # Primary profile layers are selected by section boundary, not nearest anchor.
            # This keeps complete XC-J / PMI-Die profiles for multi-part nodes.
            if section_boundary is not None and layer_u in primary_profile_layers():
                if g.bbox_obj.intersects(window):
                    filtered_local.append(g)
                continue

            # Secondary layers are allowed into local selection, but final copy will clip them
            # to the profile envelope in add_clipped_secondary_geoms().
            if section_boundary is not None and layer_u in secondary_clip_layers():
                if g.bbox_obj.intersects(window):
                    filtered_local.append(g)
                continue

            if geom_belongs_to_anchor_by_bbox(g, origin, all_centers, cfg):
                filtered_local.append(g)
        local = filtered_local

    body = filter_node_body_geoms(local, cfg)

    body = finalize_node_copy_geoms(
        all_geoms=geoms,
        selected_geoms=body,
        origin=origin,
        all_centers=all_centers,
        window=window,
        cfg=cfg,
    )
    return body, origin, anchor_geoms, window

def transform_point(p: tuple[float, float], origin: tuple[float, float], target: tuple[float, float], scale: float, rot_rad: float) -> tuple[float, float]:
    x = (p[0] - origin[0]) * scale
    y = (p[1] - origin[1]) * scale
    cr = math.cos(rot_rad)
    sr = math.sin(rot_rad)
    return (target[0] + x * cr - y * sr, target[1] + x * sr + y * cr)


def transformed_geom(geom: GeomRec, origin: tuple[float, float], target: tuple[float, float], scale: float, rot_deg: float) -> GeomRec:
    rot_rad = math.radians(rot_deg)
    data = dict(geom.data)
    typ = geom.type

    if typ == "LINE":
        s = transform_point(tuple(data["start"]), origin, target, scale, rot_rad)
        e = transform_point(tuple(data["end"]), origin, target, scale, rot_rad)
        pts = [s, e]
        box = bbox_from_points(pts)
        return GeomRec(typ, geom.layer, geom.color, {"start": s, "end": e}, box.to_list(), geom.handle)

    if typ == "LWPOLYLINE":
        pts = [transform_point(tuple(p), origin, target, scale, rot_rad) for p in data.get("points", [])]
        box = bbox_from_points(pts) or BBox(target[0], target[1], target[0], target[1])
        return GeomRec(typ, geom.layer, geom.color, {"points": pts, "closed": bool(data.get("closed", False))}, box.to_list(), geom.handle)

    if typ in {"CIRCLE", "ARC"}:
        c = transform_point(tuple(data["center"]), origin, target, scale, rot_rad)
        radius = abs(float(data["radius"]) * scale)
        new_data = dict(data)
        new_data["center"] = c
        new_data["radius"] = radius
        if typ == "ARC":
            new_data["start_angle"] = float(data.get("start_angle", 0.0)) + rot_deg
            new_data["end_angle"] = float(data.get("end_angle", 0.0)) + rot_deg
        box = BBox(c[0] - radius, c[1] - radius, c[0] + radius, c[1] + radius)
        return GeomRec(typ, geom.layer, geom.color, new_data, box.to_list(), geom.handle)

    if typ == "INSERT":
        p = transform_point(tuple(data.get("insert", geom.center)), origin, target, scale, rot_rad)
        box = BBox(p[0] - 5.0, p[1] - 5.0, p[0] + 5.0, p[1] + 5.0)
        new_data = dict(data)
        new_data["insert"] = p
        return GeomRec(typ, geom.layer, geom.color, new_data, box.to_list(), geom.handle)

    if typ in {"TEXT", "MTEXT"}:
        p = transform_point(tuple(data["point"]), origin, target, scale, rot_rad)
        new_data = dict(data)
        new_data["point"] = p
        new_data["height"] = abs(float(data.get("height", 1.0)) * scale)
        new_data["rotation"] = float(data.get("rotation", 0.0)) + rot_rad
        box = BBox(p[0], p[1], p[0] + new_data["height"], p[1] + new_data["height"])
        return GeomRec(typ, geom.layer, geom.color, new_data, box.to_list(), geom.handle)

    return geom


def lisp_str(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def fmt(value: float) -> str:
    if not math.isfinite(value):
        return "0.0"
    return f"{value:.6f}"



def lsp_layer_name(name: str) -> str:
    value = str(name or "0")
    return value if value.strip() else "0"


def lsp_color_value(color: int | None) -> int:
    try:
        if color is None:
            return 7
        c = int(color)
        if 1 <= c <= 255:
            return c
    except Exception:
        pass
    return 7


def write_lsp(path: Path, mappings: list[MappingRec], callout_to_geoms: dict[str, list[GeomRec]], cfg: Config) -> None:
    lines: list[str] = []
    lines.append("; Generated by node_lsp.py")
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
    lines.append("(defun ST_ENT_COLOR (data color)")
    lines.append("  (if color (append data (list (cons 62 color))) data)")
    lines.append(")")
    lines.append("(defun ST_LINE (layer color x1 y1 x2 y2)")
    lines.append("  (entmakex (ST_ENT_COLOR (list '(0 . \"LINE\") (cons 8 layer) (cons 10 (list x1 y1 0.0)) (cons 11 (list x2 y2 0.0))) color))")
    lines.append(")")
    lines.append("(defun ST_CIRCLE (layer color x y r)")
    lines.append("  (entmakex (ST_ENT_COLOR (list '(0 . \"CIRCLE\") (cons 8 layer) (cons 10 (list x y 0.0)) (cons 40 r)) color))")
    lines.append(")")
    lines.append("(defun ST_ARC (layer color x y r a1 a2)")
    lines.append("  (entmakex (ST_ENT_COLOR (list '(0 . \"ARC\") (cons 8 layer) (cons 10 (list x y 0.0)) (cons 40 r) (cons 50 a1) (cons 51 a2)) color))")
    lines.append(")")
    lines.append("(defun ST_LWPOLYLINE (layer color closed pts / data)")
    lines.append("  (setq data (list '(0 . \"LWPOLYLINE\") (cons 100 \"AcDbEntity\") (cons 8 layer) (cons 100 \"AcDbPolyline\") (cons 90 (length pts)) (cons 70 closed)))")
    lines.append("  (foreach p pts (setq data (append data (list (cons 10 p)))))")
    lines.append("  (entmakex (ST_ENT_COLOR data color))")
    lines.append(")")
    lines.append("(defun ST_TEXT (layer color x y h rot value)")
    lines.append("  (entmakex (ST_ENT_COLOR (list '(0 . \"TEXT\") (cons 8 layer) (cons 10 (list x y 0.0)) (cons 40 h) (cons 1 value) (cons 50 rot)) color))")
    lines.append(")")
    lines.append("(defun c:ST_CLEAR_STAGE4 (/ ss)")
    lines.append("  (setq ss (ssget \"X\" (list (cons 8 \"ST_NODE_COPY_MARKER,XC-J,USER,PMI-Die,MS-TO,MS-J,LB,GC\"))))")
    lines.append("  (if ss (command \"_.ERASE\" ss \"\"))")
    lines.append("  (princ \"\\nST_STAGE4 old overlay cleared.\")")
    lines.append("  (princ)")
    lines.append(")")
    lines.append("(defun c:ST_APPLY_NODES (/)")
    lines.append("  (command \"_.UNDO\" \"_BE\")")

    layers: dict[str, int] = {"ST_NODE_COPY_MARKER": 1}
    for mapping in mappings:
        if mapping.status != "ok":
            continue
        for geom in callout_to_geoms.get(mapping.callout_id, []):
            layers[lsp_layer_name(geom.layer)] = lsp_color_value(geom.color)
    for lname, color in sorted(layers.items()):
        lines.append(f"  (ST_MK_LAYER \"{lisp_str(lname)}\" {color})")

    for mapping in mappings:
        if mapping.status != "ok":
            continue
        px, py = mapping.placement_point
        lines.append(f"  (ST_CIRCLE \"ST_NODE_COPY_MARKER\" 1 {fmt(px)} {fmt(py)} {fmt(12.0 * cfg.node_scale)})")
        lines.append(f"  (ST_TEXT \"ST_NODE_COPY_MARKER\" 2 {fmt(px + 15.0 * cfg.node_scale)} {fmt(py + 15.0 * cfg.node_scale)} {fmt(12.0 * cfg.node_scale)} 0.0 \"{lisp_str(mapping.drawing_no + '/' + mapping.section_no)}\")")
        geoms = callout_to_geoms.get(mapping.callout_id, [])
        if len(geoms) > cfg.max_lsp_entities_per_node:
            geoms = geoms[:cfg.max_lsp_entities_per_node]
        for geom in geoms:
            emit_lsp_geom(lines, geom, cfg)

    lines.append("  (command \"_.UNDO\" \"_E\")")
    lines.append("  (princ \"\\nST_STAGE4 node overlay finished.\")")
    lines.append("  (princ)")
    lines.append(")")
    lines.append("(princ \"\\nType ST_APPLY_NODES to create overlay. Type ST_CLEAR_STAGE4 to clear overlay.\")")
    lines.append("(princ)")
    path.write_text("\n".join(lines), encoding="utf-8")


def emit_lsp_geom(lines: list[str], geom: GeomRec, cfg: Config) -> None:
    typ = geom.type
    data = geom.data
    layer_lisp = lisp_str(lsp_layer_name(geom.layer))
    color_lisp = "nil" if geom.color is None else str(lsp_color_value(geom.color))
    if typ == "LINE":
        s = data["start"]
        e = data["end"]
        lines.append(f"  (ST_LINE \"{layer_lisp}\" {color_lisp} {fmt(s[0])} {fmt(s[1])} {fmt(e[0])} {fmt(e[1])})")
        return
    if typ == "LWPOLYLINE":
        pts = data.get("points", [])
        if len(pts) < 2:
            return
        closed = 1 if data.get("closed") else 0
        pts_lisp = " ".join(f"(list {fmt(p[0])} {fmt(p[1])})" for p in pts)
        lines.append(f"  (ST_LWPOLYLINE \"{layer_lisp}\" {color_lisp} {closed} (list {pts_lisp}))")
        return
    if typ == "CIRCLE":
        c = data["center"]
        lines.append(f"  (ST_CIRCLE \"{layer_lisp}\" {color_lisp} {fmt(c[0])} {fmt(c[1])} {fmt(data['radius'])})")
        return
    if typ == "ARC":
        c = data["center"]
        a1 = math.radians(float(data.get("start_angle", 0.0)))
        a2 = math.radians(float(data.get("end_angle", 0.0)))
        lines.append(f"  (ST_ARC \"{layer_lisp}\" {color_lisp} {fmt(c[0])} {fmt(c[1])} {fmt(data['radius'])} {fmt(a1)} {fmt(a2)})")
        return
    if typ in {"TEXT", "MTEXT"}:
        p = data["point"]
        h = float(data.get("height", 1.0))
        rot = float(data.get("rotation", 0.0))
        text = lisp_str(str(data.get("text", "")))
        lines.append(f"  (ST_TEXT \"{layer_lisp}\" {color_lisp} {fmt(p[0])} {fmt(p[1])} {fmt(h)} {fmt(rot)} \"{text}\")")
        return
    if typ == "INSERT":
        if not cfg.emit_anchor_insert_marker:
            return
        p = data.get("insert", geom.center)
        lines.append(f"  (ST_CIRCLE \"{layer_lisp}\" {color_lisp} {fmt(p[0])} {fmt(p[1])} {fmt(18.0)})")
        return

def add_geom_to_debug_dxf(msp, geom: GeomRec, layer: str) -> None:
    typ = geom.type
    data = geom.data

    try:
        if typ == "LINE":
            msp.add_line(
                data["start"],
                data["end"],
                dxfattribs={"layer": layer},
            )
            return

        if typ == "LWPOLYLINE":
            pts = data.get("points", [])
            if len(pts) >= 2:
                msp.add_lwpolyline(
                    pts,
                    close=bool(data.get("closed", False)),
                    dxfattribs={"layer": layer},
                )
            return

        if typ == "CIRCLE":
            msp.add_circle(
                data["center"],
                data["radius"],
                dxfattribs={"layer": layer},
            )
            return

        if typ == "ARC":
            msp.add_arc(
                data["center"],
                data["radius"],
                data.get("start_angle", 0.0),
                data.get("end_angle", 0.0),
                dxfattribs={"layer": layer},
            )
            return

        if typ in {"TEXT", "MTEXT"}:
            p = data["point"]
            msp.add_text(
                str(data.get("text", "")),
                dxfattribs={
                    "layer": layer,
                    "height": float(data.get("height", 1.0)),
                    "rotation": math.degrees(float(data.get("rotation", 0.0))),
                },
            ).set_placement(p)

    except Exception:
        pass


def write_debug_dxf(
    path: Path,
    callouts: list[CalloutRec],
    mappings: list[MappingRec],
    callout_to_geoms: dict[str, list[GeomRec]],
    callout_to_anchor_geoms: dict[str, list[GeomRec]],
) -> None:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    ensure_layer(doc, "ST_CALLOUT", 2)
    ensure_layer(doc, "ST_PLACEMENT", 1)
    ensure_layer(doc, "ST_CUTLINE", 3)
    ensure_layer(doc, "ST_DEBUG_TEXT", 7)
    ensure_layer(doc, "ST_NODE_GEOM", 1)
    ensure_layer(doc, "ST_NODE_ANCHOR", 7)

    if not callouts:
        msp.add_text(
            "NO CALLOUTS DETECTED",
            dxfattribs={"layer": "ST_DEBUG_TEXT", "height": 100},
        ).set_placement((0, 0))
        doc.saveas(path)
        return

    for c in callouts:
        cx, cy = c.circle_center
        msp.add_circle((cx, cy), c.circle_radius, dxfattribs={"layer": "ST_CALLOUT"})
        msp.add_text(
            f"{c.drawing_no}/{c.section_no}",
            dxfattribs={"layer": "ST_CALLOUT", "height": max(c.circle_radius * 0.25, 5.0)},
        ).set_placement((cx, cy))
        if c.cutline and all(k in c.cutline for k in ("x1", "y1", "x2", "y2")):
            msp.add_line(
                (c.cutline["x1"], c.cutline["y1"]),
                (c.cutline["x2"], c.cutline["y2"]),
                dxfattribs={"layer": "ST_CUTLINE"},
            )
        px, py = c.placement_point
        msp.add_circle((px, py), max(c.circle_radius * 0.2, 5.0), dxfattribs={"layer": "ST_PLACEMENT"})

    for m in mappings:
        if m.status != "ok":
            continue

        px, py = m.placement_point
        msp.add_text(
            f"NODE {m.drawing_no}/{m.section_no}",
            dxfattribs={"layer": "ST_PLACEMENT", "height": 10},
        ).set_placement((px + 10, py + 10))

        for geom in callout_to_geoms.get(m.callout_id, []):
            add_geom_to_debug_dxf(msp, geom, "ST_NODE_GEOM")

        for geom in callout_to_anchor_geoms.get(m.callout_id, []):
            add_geom_to_debug_dxf(msp, geom, "ST_NODE_ANCHOR")

    doc.saveas(path)


def ensure_layer(doc, name: str, color: int) -> None:
    if name not in doc.layers:
        doc.layers.add(name, color=color)


def run(cfg: Config) -> dict[str, Any]:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)

    target_doc = ezdxf.readfile(str(cfg.target_dxf))
    target_texts, target_circles, target_segments = collect_texts_circles_segments(target_doc, flatten_inserts=True)

    # Final callouts are read from the real index block attributes.
    # Text-pair recognition is too permissive and is kept only as an optional diagnostic fallback.
    block_callouts = collect_block_callouts(target_doc, target_segments, cfg)
    if block_callouts:
        callouts = block_callouts
    elif cfg.allow_text_pair_callouts:
        callouts = find_callouts_by_text_pairs(target_texts, target_segments, cfg)
    else:
        callouts = []
    detail_doc = ezdxf.readfile(str(cfg.detail_dxf))
    detail_texts, _, _ = collect_texts_circles_segments(detail_doc, flatten_inserts=True)
    detail_geoms = collect_geoms(detail_doc, include_text=cfg.include_node_text)

    detail_hidden_layers: set[str] = set()
    if cfg.respect_hidden_layers:
        detail_hidden_layers |= get_hidden_layer_names(detail_doc)
    detail_hidden_layers |= {upper(x) for x in cfg.node_hidden_layers}
    if detail_hidden_layers:
        detail_geoms = [g for g in detail_geoms if upper(g.layer) not in detail_hidden_layers]

    regions, region_geoms = build_node_regions(detail_texts, detail_geoms, cfg)

    callouts_by_drawing: dict[str, list[CalloutRec]] = defaultdict(list)
    for c in callouts:
        callouts_by_drawing[c.drawing_no].append(c)

    mappings: list[MappingRec] = []
    callout_to_geoms: dict[str, list[GeomRec]] = {}
    callout_to_anchor_geoms: dict[str, list[GeomRec]] = {}
    selected_debug: dict[str, Any] = {}

    used_placements: list[tuple[float, float]] = []

    for c in callouts:
        if "intersection_detected" not in c.status and "target_intersection_detected" not in c.status:
            mappings.append(MappingRec(c.callout_id, c.drawing_no, c.section_no, c.placement_point, 0, [0.0, 0.0], "uncertain", "uncertain_placement"))
            selected_debug[c.callout_id] = {
                "drawing_no": c.drawing_no,
                "section_no": c.section_no,
                "status": "uncertain_placement",
                "reason": c.status,
                "node_geom_count": 0,
                "anchor_geom_count": 0,
                "anchor_found": False,
                "node_origin": [0.0, 0.0],
                "placement_point": c.placement_point,
                "node_layout": "uncertain",
                "local_window_bbox": None,
                "geom_bbox": None,
            }
            continue

        pp = (float(c.placement_point[0]), float(c.placement_point[1]))
        if cfg.duplicate_placement_tol > 0 and any(dist(pp, old_pp) <= cfg.duplicate_placement_tol for old_pp in used_placements):
            mappings.append(MappingRec(c.callout_id, c.drawing_no, c.section_no, c.placement_point, 0, [0.0, 0.0], "duplicate", "duplicate_placement"))
            selected_debug[c.callout_id] = {
                "drawing_no": c.drawing_no,
                "section_no": c.section_no,
                "status": "duplicate_placement",
                "node_geom_count": 0,
                "anchor_geom_count": 0,
                "anchor_found": False,
                "node_origin": [0.0, 0.0],
                "placement_point": c.placement_point,
                "node_layout": "duplicate",
                "local_window_bbox": None,
                "geom_bbox": None,
            }
            continue
        used_placements.append(pp)

        region = regions.get(c.drawing_no)
        if region is None:
            mappings.append(MappingRec(c.callout_id, c.drawing_no, c.section_no, c.placement_point, 0, [0.0, 0.0], "missing", "missing_detail_region"))
            selected_debug[c.callout_id] = {
                "drawing_no": c.drawing_no,
                "section_no": c.section_no,
                "status": "missing_detail_region",
                "node_geom_count": 0,
                "anchor_geom_count": 0,
                "anchor_found": False,
                "node_origin": [0.0, 0.0],
                "placement_point": c.placement_point,
                "node_layout": "missing",
                "local_window_bbox": None,
                "geom_bbox": None,
            }
            continue

        layout = decide_layout(c.drawing_no, c.section_no, region, callouts_by_drawing, cfg)
        drawing_geoms = region_geoms.get(c.drawing_no, [])

        section_boundary = slot_bbox(BBox(*region.bbox), layout, c.section_no)
        body_geoms, anchor_origin, anchor_geoms, window = select_node_geoms_from_anchor(
            drawing_geoms,
            c.section_no,
            cfg,
            section_boundary=section_boundary,
        )

        if anchor_origin is None:
            selected, bbox_origin = select_node_geoms(region, drawing_geoms, c.section_no, layout)
            body_geoms = filter_node_body_geoms(selected, cfg)
            origin = bbox_origin
            anchor_geoms = []
            window = None
        else:
            origin = anchor_origin

        if not body_geoms:
            mappings.append(MappingRec(
                c.callout_id,
                c.drawing_no,
                c.section_no,
                c.placement_point,
                0,
                [origin[0], origin[1]],
                layout,
                "empty_node_body",
            ))
            selected_debug[c.callout_id] = {
                "drawing_no": c.drawing_no,
                "section_no": c.section_no,
                "status": "empty_node_body",
                "node_geom_count": 0,
                "anchor_geom_count": len(anchor_geoms),
                "anchor_found": bool(anchor_origin),
                "node_origin": [origin[0], origin[1]],
                "placement_point": c.placement_point,
                "node_layout": layout,
                "local_window_bbox": window.to_list() if window else None,
                "geom_bbox": None,
            }
            continue

        transformed = [
            transformed_geom(
                g,
                origin,
                tuple(c.placement_point),
                cfg.node_scale,
                cfg.node_rotation_deg,
            )
            for g in body_geoms
        ]

        transformed_anchors = [
            transformed_geom(
                g,
                origin,
                tuple(c.placement_point),
                cfg.node_scale,
                cfg.node_rotation_deg,
            )
            for g in anchor_geoms
        ]

        callout_to_geoms[c.callout_id] = transformed
        callout_to_anchor_geoms[c.callout_id] = transformed_anchors

        status = "ok" if transformed else "empty_after_filter"
        mappings.append(MappingRec(
            c.callout_id,
            c.drawing_no,
            c.section_no,
            c.placement_point,
            len(transformed),
            [origin[0], origin[1]],
            layout,
            status,
        ))

        geom_box = merge_bboxes([g.bbox_obj for g in transformed])
        selected_debug[c.callout_id] = {
            "drawing_no": c.drawing_no,
            "section_no": c.section_no,
            "status": status,
            "node_geom_count": len(transformed),
            "anchor_geom_count": len(transformed_anchors),
            "anchor_found": bool(anchor_origin),
            "node_origin": [origin[0], origin[1]],
            "placement_point": c.placement_point,
            "node_layout": layout,
            "local_window_bbox": window.to_list() if window else None,
            "geom_bbox": geom_box.to_list() if geom_box else None,
            "body_layer_counter": dict(Counter(g.layer for g in body_geoms)),
            "longest_body_geoms": [
                {
                    "type": g.type,
                    "layer": g.layer,
                    "bbox": g.bbox,
                    "length": geom_length_for_filter(g),
                }
                for g in sorted(body_geoms, key=geom_length_for_filter, reverse=True)[:20]
            ],
        }

    callouts_path = cfg.out_dir / "callouts.json"
    regions_path = cfg.out_dir / "node_library_regions.json"
    mappings_path = cfg.out_dir / "mapping.json"
    report_path = cfg.out_dir / "stage4_report.json"
    lsp_path = cfg.out_dir / "apply_nodes_to_current_drawing.lsp"
    debug_dxf_path = cfg.out_dir / "stage4_markers_only.dxf"

    write_json(callouts_path, [asdict(c) for c in callouts])
    write_json(regions_path, {k: asdict(v) for k, v in regions.items()})
    write_json(cfg.out_dir / "selected_node_debug.json", selected_debug)
    write_json(mappings_path, [asdict(m) for m in mappings])
    write_lsp(lsp_path, mappings, callout_to_geoms, cfg)
    if cfg.make_debug_dxf:
        write_debug_dxf(debug_dxf_path, callouts, mappings, callout_to_geoms, callout_to_anchor_geoms)

    report = {
        "input": {
            "detail_dxf": str(cfg.detail_dxf),
            "target_dxf": str(cfg.target_dxf),
        },
        "output": {
            "out_dir": str(cfg.out_dir),
            "callouts_json": str(callouts_path),
            "node_library_regions_json": str(regions_path),
            "mapping_json": str(mappings_path),
            "lsp": str(lsp_path),
            "debug_dxf": str(debug_dxf_path) if cfg.make_debug_dxf else None,
        },
        "counts": {
            "target_texts": len(target_texts),
            "target_circles": len(target_circles),
            "target_segments": len(target_segments),
            "callouts": len(callouts),
            "detail_texts": len(detail_texts),
            "detail_geoms": len(detail_geoms),
            "node_regions": len(regions),
            "mappings_ok": sum(1 for m in mappings if m.status == "ok"),
            "mappings_failed": sum(1 for m in mappings if m.status != "ok"),
        },
        "mapping_status_counter": dict(Counter(m.status for m in mappings)),
        "detail_hidden_layers_filtered": sorted(detail_hidden_layers),
        "config": serializable_config(cfg),
    }
    write_json(report_path, report)
    return report


def serializable_config(cfg: Config) -> dict[str, Any]:
    data = asdict(cfg)
    for key, value in list(data.items()):
        if isinstance(value, Path):
            data[key] = str(value)
        elif isinstance(value, set):
            data[key] = sorted(value)
    return data


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="识别大样图索引符号，通过剖切线定位，把轻量化节点图库里的对应节点生成 AutoCAD LSP 叠加。")
    p.add_argument("--detail-dxf", default=r"E:\yan0\幕墙设计\output\05.Detail 2026.03.18_preprocessed.dxf", help="轻量化节点图库 DXF")
    p.add_argument("--target-dxf", default=r"E:\yan0\幕墙设计\input\04.Parital Elevation 2026.03.18_4001.dxf", help="4001 大样图 DXF")
    p.add_argument("--out-dir", default=r"E:\yan0\幕墙设计\output\node_4001", help="输出目录")
    p.add_argument("--node-scale", type=float, default=1.0)
    p.add_argument("--node-rotation-deg", type=float, default=0.0)
    p.add_argument("--node-layout", choices=["auto", "one", "two_horizontal", "four_quadrants"], default="auto")
    p.add_argument("--node-keep-layers",default="XC-J,USER,PMI-Die,MS-TO,MS-J,LB,GC")
    p.add_argument("--node-drop-layers", default="", help="丢弃这些节点层")
    p.add_argument("--node-drop-circle-layers", default="XC-J", help="按半径过滤圆的图层，默认 XC-J")
    p.add_argument("--node-drop-circle-radius-min", type=float, default=15.0, help="过滤圆的最小半径")
    p.add_argument("--node-drop-circle-radius-max", type=float, default=25.0, help="过滤圆的最大半径")
    p.add_argument("--emit-anchor-insert-marker", action="store_true", help="把未炸开的定位块 INSERT 作为小圆写入 LSP。默认关闭以减少多余圆圈")
    p.add_argument("--node-anchor-layers", default="USER", help="节点定位标记图层，逗号分隔，例如 USER")
    p.add_argument("--node-anchor-block-names", default="尺寸分格点", help="定位标记块名，例如 尺寸分格点")
    p.add_argument("--node-anchor-insert-layers", default="USER,BZ,0", help="定位块未炸开时可能所在图层")
    p.add_argument("--node-anchor-cluster-tol", type=float, default=120.0, help="节点定位标记聚类容差")
    p.add_argument("--node-anchor-window-width", type=float, default=7000.0, help="以定位标记为中心提取节点的窗口宽度")
    p.add_argument("--node-anchor-window-height", type=float, default=9000.0, help="以定位标记为中心提取节点的窗口高度")
    p.add_argument("--node-anchor-window-left", type=float, default=0.0, help="定位标记左侧提取距离，优先于窗口宽度")
    p.add_argument("--node-anchor-window-right", type=float, default=0.0, help="定位标记右侧提取距离，优先于窗口宽度")
    p.add_argument("--node-anchor-window-up", type=float, default=0.0, help="定位标记上方提取距离，优先于窗口高度")
    p.add_argument("--node-anchor-window-down", type=float, default=0.0, help="定位标记下方提取距离，优先于窗口高度")
    p.add_argument("--node-frame-layers", default="0", help="节点图库图框层，默认 0。复制节点时会剔除这些层")
    p.add_argument("--node-hidden-layers", default="", help="节点图库中需要强制排除的隐藏层，逗号分隔")
    p.add_argument("--ignore-hidden-layer-state", action="store_true", help="不读取节点图库图层开关/冻结状态")
    p.add_argument("--node-max-line-length", type=float, default=0.0, help="复制节点时允许的最大线长，0 表示不限制")
    p.add_argument("--node-max-geom-width", type=float, default=0.0, help="复制节点时允许的最大图元包围盒宽度，0 表示不限制")
    p.add_argument("--node-max-geom-height", type=float, default=0.0, help="复制节点时允许的最大图元包围盒高度，0 表示不限制")
    p.add_argument("--copy-node-anchor", action="store_true", default=True, help="最终 LSP 中也复制节点定位标记。默认开启")
    p.add_argument("--include-node-text", action="store_true")
    p.add_argument("--detail-title-min-height", type=float, default=0.0)
    p.add_argument("--exclude-large-frame-ratio", type=float, default=0.86)
    p.add_argument("--callout-min-radius", type=float, default=10.0)
    p.add_argument("--callout-max-radius", type=float, default=5000.0)
    p.add_argument("--drawing-no-min", type=int, default=5000)
    p.add_argument("--drawing-no-max", type=int, default=5999)
    p.add_argument("--callout-layers", default="", help="索引号块图层，逗号分隔，空值表示不过滤")
    p.add_argument("--callout-block-names", default="horizontal,vertical-1", help="索引块名，逗号分隔")
    p.add_argument("--callout-section-tags", default="1", help="索引序号属性标签，逗号分隔，默认 1")
    p.add_argument("--callout-drawing-tags", default="PE-101,DT-101", help="索引图号属性标签，逗号分隔，默认 PE-101,DT-101")
    p.add_argument("--allow-text-pair-callouts", action="store_true", help="允许文字配对兜底识别索引。正式复制时不建议启用")
    p.add_argument("--cutline-layers", default="WZ", help="剖切线候选图层，默认 WZ")
    p.add_argument("--cutline-colors", default="1", help="剖切线候选 ACI 颜色，默认 1 为红色")
    p.add_argument("--cutline-widths", default="", help="剖切线候选线宽。这里默认不用宽度 24，因为粗红线不是剖切线")
    p.add_argument("--cutline-width-tol", type=float, default=1.0, help="剖切线宽度容差")
    p.add_argument("--cutline-max-radius-factor", type=float, default=6.0)
    p.add_argument("--cutline-min-length-factor", type=float, default=1.2)
    p.add_argument("--cutline-min-length-abs", type=float, default=50.0, help="剖切线最小绝对长度")
    p.add_argument("--cutline-max-length-abs", type=float, default=0.0, help="剖切线最大绝对长度，0 表示不限制")
    p.add_argument("--target-intersection-layers", default="ZX,Joint", help="被剖切目标线图层，只建议使用 ZX,Joint")
    p.add_argument("--target-intersection-extend", type=float, default=8000.0)
    p.add_argument("--target-intersection-snap-tol", type=float, default=180.0)
    p.add_argument("--target-intersection-min-length", type=float, default=20.0)
    p.add_argument("--target-intersection-max-candidates", type=int, default=20)
    p.add_argument("--duplicate-placement-tol", type=float, default=50.0, help="放置点去重容差")
    p.add_argument("--no-debug-dxf", action="store_true")
    p.add_argument("--max-lsp-entities-per-node", type=int, default=3000)
    return p


def main() -> None:
    args = build_arg_parser().parse_args()
    cfg = Config(
        detail_dxf=Path(args.detail_dxf),
        target_dxf=Path(args.target_dxf),
        out_dir=Path(args.out_dir),
        node_scale=args.node_scale,
        node_rotation_deg=args.node_rotation_deg,
        node_layout=args.node_layout,
        node_keep_layers=parse_csv_set(args.node_keep_layers),
        node_drop_layers=parse_csv_set(args.node_drop_layers),
        node_drop_circle_layers=parse_csv_set(args.node_drop_circle_layers),
        node_drop_circle_radius_min=args.node_drop_circle_radius_min,
        node_drop_circle_radius_max=args.node_drop_circle_radius_max,
        emit_anchor_insert_marker=args.emit_anchor_insert_marker,
        node_anchor_layers=parse_csv_set(args.node_anchor_layers),
        node_anchor_block_names=parse_csv_set(args.node_anchor_block_names),
        node_anchor_insert_layers=parse_csv_set(args.node_anchor_insert_layers),
        node_anchor_cluster_tol=args.node_anchor_cluster_tol,
        node_anchor_window_width=args.node_anchor_window_width,
        node_anchor_window_height=args.node_anchor_window_height,
        node_anchor_window_left=args.node_anchor_window_left,
        node_anchor_window_right=args.node_anchor_window_right,
        node_anchor_window_up=args.node_anchor_window_up,
        node_anchor_window_down=args.node_anchor_window_down,
        copy_node_anchor=args.copy_node_anchor,
        node_frame_layers=parse_csv_set(args.node_frame_layers),
        node_hidden_layers=parse_csv_set(args.node_hidden_layers),
        respect_hidden_layers=not args.ignore_hidden_layer_state,
        node_max_line_length=args.node_max_line_length,
        node_max_geom_width=args.node_max_geom_width,
        node_max_geom_height=args.node_max_geom_height,
        include_node_text=args.include_node_text,
        detail_title_min_height=args.detail_title_min_height,
        exclude_large_frame_ratio=args.exclude_large_frame_ratio,
        callout_min_radius=args.callout_min_radius,
        callout_max_radius=args.callout_max_radius,
        drawing_no_min=args.drawing_no_min,
        drawing_no_max=args.drawing_no_max,
        callout_layers=parse_csv_set(args.callout_layers),
        callout_block_names=parse_csv_set(args.callout_block_names),
        callout_section_tags=parse_csv_set(args.callout_section_tags),
        callout_drawing_tags=parse_csv_set(args.callout_drawing_tags),
        allow_text_pair_callouts=args.allow_text_pair_callouts,
        cutline_layers=parse_csv_set(args.cutline_layers),
        cutline_colors=parse_int_set(args.cutline_colors),
        cutline_widths=parse_float_set(args.cutline_widths),
        cutline_width_tol=args.cutline_width_tol,
        cutline_max_radius_factor=args.cutline_max_radius_factor,
        cutline_min_length_factor=args.cutline_min_length_factor,
        cutline_min_length_abs=args.cutline_min_length_abs,
        cutline_max_length_abs=args.cutline_max_length_abs,
        target_intersection_layers=parse_csv_set(args.target_intersection_layers),
        target_intersection_extend=args.target_intersection_extend,
        target_intersection_snap_tol=args.target_intersection_snap_tol,
        target_intersection_min_length=args.target_intersection_min_length,
        target_intersection_max_candidates=args.target_intersection_max_candidates,
        duplicate_placement_tol=args.duplicate_placement_tol,
        make_debug_dxf=not args.no_debug_dxf,
        max_lsp_entities_per_node=args.max_lsp_entities_per_node,
    )
    report = run(cfg)
    print(json.dumps(report["counts"], ensure_ascii=False, indent=2))
    print("LSP:", report["output"]["lsp"])
    print("REPORT:", str(Path(report["output"]["out_dir"]) / "stage4_report.json"))


if __name__ == "__main__":
    main()
