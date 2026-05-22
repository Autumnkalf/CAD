from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

try:
    import ezdxf
except ImportError as exc:
    raise SystemExit("请先安装 ezdxf: pip install ezdxf") from exc


NUMERIC_TOL = 1e-9
MATERIAL_PREFIXES = ("SG", "VG", "AL")
GLASS_PREFIXES = MATERIAL_PREFIXES  # backward compatible name
DEFAULT_MATERIAL_EXTRA_LAYERS = ("xx",)
DEFAULT_EDGE_MATERIAL_LAYERS = ("xx",)
DEFAULT_MATERIAL_EXCLUDE_LAYERS = (
    "USER-F", "JIAO", "TC", "TC1", "SEAL", "pj",
    "型材填充", "A-DETL-GENF-2", "PMI-Die", "XC", "XC-J",
)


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

    def distance_to_point(self, p: tuple[float, float]) -> float:
        x, y = p
        dx = max(self.minx - x, 0.0, x - self.maxx)
        dy = max(self.miny - y, 0.0, y - self.maxy)
        return math.hypot(dx, dy)

    def cross_distance_y(self, y: float) -> float:
        if self.miny <= y <= self.maxy:
            return 0.0
        return min(abs(y - self.miny), abs(y - self.maxy))

    def cross_distance_x(self, x: float) -> float:
        if self.minx <= x <= self.maxx:
            return 0.0
        return min(abs(x - self.minx), abs(x - self.maxx))


@dataclass
class MaterialRegion:
    id: int
    source_dxf: str
    layer: str
    bbox: list[float]
    center: list[float]
    handle: str

    @property
    def bbox_obj(self) -> BBox:
        return BBox(*self.bbox)


@dataclass
class IndexedOccurrence:
    occurrence_id: str
    source_dxf: str
    drawing_no: str
    section_no: str
    node: str
    callout_id: str
    index_point: list[float]
    cut_point: list[float]
    placement_point: list[float]
    cutline_angle_deg: float | None
    cutline: dict[str, Any] | None = None
    status: str = "ok"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class GlassSignature:
    occurrence_id: str
    source_dxf: str
    drawing_no: str
    section_no: str
    node: str
    callout_id: str
    cut_point: list[float]
    placement_point: list[float]
    status: str
    relation: str | None
    glass_pair: list[str]
    glass_pair_key: str
    confidence: float
    score: float | None
    sample_method: str
    selected_region_ids: list[int]
    selected_region_bboxes: list[list[float]]
    cutline_angle_deg: float | None
    reason: str


@dataclass
class Config:
    stage01_dir: Path
    dxf_dir: Path
    dxf_globs: list[str]
    out_dir: Path

    occurrence_json_name: str = "stage_01_all_indexed_node_occurrences.json"
    per_drawing_mapping_name: str = "mapping.json"
    per_drawing_callouts_name: str = "callouts.json"

    glass_layer_prefixes: tuple[str, ...] = GLASS_PREFIXES
    material_extra_layers: tuple[str, ...] = DEFAULT_MATERIAL_EXTRA_LAYERS
    material_exclude_layers: tuple[str, ...] = DEFAULT_MATERIAL_EXCLUDE_LAYERS
    edge_material_layers: tuple[str, ...] = DEFAULT_EDGE_MATERIAL_LAYERS
    include_all_hatch_layers: bool = False
    cross_axis_tol: float = 1800.0
    max_side_gap: float = 3500.0
    min_region_width: float = 10.0
    min_region_height: float = 10.0
    min_support: int = 2
    min_dominant_ratio: float = 0.75
    min_mean_confidence: float = 0.35
    prefer_cutline_axis: bool = True
    make_debug_dxf: bool = True
    verbose: bool = False


def upper(value: Any) -> str:
    return str(value).upper() if value is not None else ""


def norm_layer(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def parse_csv_list(text: str | None) -> list[str]:
    if not text:
        return []
    return [item.strip() for item in str(text).split(",") if item.strip()]


def parse_csv_tuple(text: str | None, fallback: tuple[str, ...] = GLASS_PREFIXES) -> tuple[str, ...]:
    items = parse_csv_list(text)
    return tuple(items) if items else fallback


def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def safe_point(value: Any) -> list[float]:
    try:
        return [float(value[0]), float(value[1])]
    except Exception:
        return [0.0, 0.0]


def safe_angle(value: Any) -> float | None:
    try:
        if value is None:
            return None
        v = float(value)
        if not math.isfinite(v):
            return None
        return v
    except Exception:
        return None


def node_key(drawing_no: str, section_no: str) -> str:
    return f"{drawing_no}/{str(section_no).zfill(2)}"


def log(msg: str, cfg: Config) -> None:
    if cfg.verbose:
        print(msg)


def layer_key(value: Any) -> str:
    return upper(norm_layer(value))


def is_material_layer(layer: str, cfg: Config) -> bool:
    layer_clean = norm_layer(layer)
    layer_u = upper(layer_clean)
    if not layer_u:
        return False

    excluded = {layer_key(x) for x in cfg.material_exclude_layers}
    if layer_u in excluded:
        return False

    if cfg.include_all_hatch_layers:
        return True

    extras = {layer_key(x) for x in cfg.material_extra_layers}
    if layer_u in extras:
        return True

    prefixes = tuple(upper(x) for x in cfg.glass_layer_prefixes if str(x).strip())
    if any(layer_u.startswith(p) for p in prefixes):
        return True

    material_words = ("GLASS", "SPANDREL", "ALUM", "PANEL")
    if any(word in layer_u for word in material_words):
        return True

    return False


def is_glass_layer(layer: str, cfg: Config) -> bool:
    # Backward compatible wrapper. In this stage the sampled material can be
    # glass, aluminum spandrel, or an explicitly allowed special layer such as xx.
    return is_material_layer(layer, cfg)


def is_edge_material_layer(layer: str, cfg: Config) -> bool:
    """Return True for layers used as structural edge or void-side indicators.

    In this project, layer ``xx`` is a valid positioning side: it represents
    mullion/column edge, structural boundary, or the empty side adjacent to a
    glass/material region. It participates in matching on the same level as
    SG/VG/AL, but rules containing it are marked as edge-material boundaries.
    """
    layer_u = layer_key(layer)
    return layer_u in {layer_key(x) for x in cfg.edge_material_layers}


def locator_type_for_pair(pair: list[str] | tuple[str, ...], cfg: Config) -> str:
    if any(is_edge_material_layer(layer, cfg) for layer in pair):
        return "edge_material_boundary"
    return "material_material_boundary"


def edge_sides_for_pair(pair: list[str] | tuple[str, ...], relation: str | None, cfg: Config) -> list[str]:
    if relation == "left_right":
        names = ["left", "right"]
    elif relation == "top_bottom":
        names = ["top", "bottom"]
    else:
        names = [f"side_{i + 1}" for i in range(len(pair))]
    return [names[i] for i, layer in enumerate(pair) if is_edge_material_layer(layer, cfg) and i < len(names)]


def points_bbox(points: list[tuple[float, float]]) -> BBox | None:
    if not points:
        return None
    return BBox(
        min(p[0] for p in points),
        min(p[1] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )


def safe_pair(value: Any) -> tuple[float, float] | None:
    try:
        return (float(value[0]), float(value[1]))
    except Exception:
        return None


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

    edge_type = upper(getattr(edge, "EDGE_TYPE", ""))
    if edge_type == "ARC":
        try:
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
        except Exception:
            pass
        return pts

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
    """Resolve block entity layer inheritance.

    In DXF blocks, geometry on layer 0 inherits the INSERT layer. Glass HATCH is
    normally already on SG/VG layers, so this function mainly keeps nested block
    behaviour consistent with node_4001.py.
    """
    child_u = upper(child_layer)
    if child_u == "0" and parent_layer:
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
    """Yield modelspace entities and entities nested inside INSERTs in world coordinates.

    Stage 02 must sample glass HATCH in the facade. In the current drawings most
    SG/VG HATCH entities are inside block definitions, while modelspace contains
    only INSERT references. Scanning doc.modelspace() directly therefore returns
    zero glass HATCH regions. This recursive iterator matches the approach used
    in node_4001.py and expands INSERT.virtual_entities().
    """
    if not getattr(e, "is_alive", True):
        return

    t = upper(e.dxftype())
    raw_layer = entity_layer(e)
    effective_layer = inherit_layer(raw_layer, parent_layer)

    if t == "INSERT":
        insert_layer = effective_layer

        # Keep attributes out of material extraction, but recurse into block
        # geometry. ezdxf applies INSERT transform to virtual entities.
        if depth >= max_depth:
            return
        try:
            for ve in e.virtual_entities():
                if upper(ve.dxftype()) in {"ATTDEF", "ATTRIB", "TEXT", "MTEXT"}:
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
            return
        return

    yield set_entity_layer_safe(e, effective_layer)


def iter_modelspace_entities_flat(doc: Any):
    for e in doc.modelspace():
        yield from iter_entity_flat_recursive(e, parent_layer="", depth=0, max_depth=12)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def find_dxf_files(cfg: Config) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for glob_text in cfg.dxf_globs:
        for p in cfg.dxf_dir.glob(glob_text):
            if p.suffix.lower() == ".dxf":
                files[p.name] = p
                files[p.stem] = p
    return files


def load_occurrences_from_all_json(path: Path) -> list[IndexedOccurrence]:
    data = load_json(path)
    if isinstance(data, dict):
        rows = data.get("occurrences") or data.get("items") or data.get("data") or []
    elif isinstance(data, list):
        rows = data
    else:
        rows = []

    out: list[IndexedOccurrence] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "ok")
        if status != "ok":
            continue
        drawing_no = str(row.get("drawing_no") or "")
        section_no = str(row.get("section_no") or "")
        node = str(row.get("node") or row.get("node_id") or "")
        if not node and drawing_no and section_no:
            node = node_key(drawing_no, section_no)
        if "/" in node and (not drawing_no or not section_no):
            drawing_no, section_no = node.split("/", 1)
        if not node:
            continue
        source_dxf = str(row.get("source_dxf") or row.get("target_dxf") or "")
        callout_id = str(row.get("callout_id") or f"O{i + 1:04d}")
        cutline = row.get("cutline") if isinstance(row.get("cutline"), dict) else None
        angle = row.get("cutline_angle_deg")
        if angle is None and cutline:
            angle = cutline.get("angle_deg")
        point = safe_point(row.get("cut_point") or row.get("placement_point") or row.get("point") or [0.0, 0.0])
        out.append(IndexedOccurrence(
            occurrence_id=str(row.get("occurrence_id") or f"{Path(source_dxf).stem}_{callout_id}"),
            source_dxf=source_dxf,
            drawing_no=drawing_no,
            section_no=str(section_no).zfill(2),
            node=node if "/" in node else node_key(drawing_no, section_no),
            callout_id=callout_id,
            index_point=safe_point(row.get("index_point") or row.get("circle_center") or point),
            cut_point=point,
            placement_point=safe_point(row.get("placement_point") or point),
            cutline_angle_deg=safe_angle(angle),
            cutline=cutline,
            status=status,
            raw=row,
        ))
    return out


def index_callouts(callouts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for c in callouts:
        cid = str(c.get("callout_id") or "")
        if cid:
            out[cid] = c
    return out


def find_dxf_by_subdir_name(subdir: Path, dxf_files: dict[str, Path]) -> str:
    if subdir.name in dxf_files:
        return dxf_files[subdir.name].name
    if f"{subdir.name}.dxf" in dxf_files:
        return dxf_files[f"{subdir.name}.dxf"].name
    return f"{subdir.name}.dxf"


def load_occurrences_from_stage01_dirs(cfg: Config, dxf_files: dict[str, Path]) -> list[IndexedOccurrence]:
    out: list[IndexedOccurrence] = []
    for subdir in sorted([p for p in cfg.stage01_dir.iterdir() if p.is_dir()]):
        mapping_path = subdir / cfg.per_drawing_mapping_name
        callouts_path = subdir / cfg.per_drawing_callouts_name
        if not mapping_path.exists() or not callouts_path.exists():
            continue
        mappings = load_json(mapping_path)
        callouts = index_callouts(load_json(callouts_path))
        if not isinstance(mappings, list):
            continue
        source_dxf = find_dxf_by_subdir_name(subdir, dxf_files)
        for m in mappings:
            if not isinstance(m, dict):
                continue
            if str(m.get("status") or "") != "ok":
                continue
            callout_id = str(m.get("callout_id") or "")
            c = callouts.get(callout_id, {})
            drawing_no = str(m.get("drawing_no") or c.get("drawing_no") or "")
            section_no = str(m.get("section_no") or c.get("section_no") or "")
            if not drawing_no or not section_no:
                continue
            cutline = c.get("cutline") if isinstance(c.get("cutline"), dict) else None
            angle = None
            if cutline and all(k in cutline for k in ("x1", "y1", "x2", "y2")):
                try:
                    angle = math.degrees(math.atan2(float(cutline["y2"]) - float(cutline["y1"]), float(cutline["x2"]) - float(cutline["x1"])))
                except Exception:
                    angle = None
            placement = safe_point(m.get("placement_point") or c.get("placement_point") or [0.0, 0.0])
            index_point = safe_point(c.get("circle_center") or placement)
            node = node_key(drawing_no, section_no)
            out.append(IndexedOccurrence(
                occurrence_id=f"{Path(source_dxf).stem}_{callout_id}",
                source_dxf=source_dxf,
                drawing_no=drawing_no,
                section_no=str(section_no).zfill(2),
                node=node,
                callout_id=callout_id,
                index_point=index_point,
                cut_point=placement,
                placement_point=placement,
                cutline_angle_deg=safe_angle(angle),
                cutline=cutline,
                status="ok",
                raw={"mapping": m, "callout": c},
            ))
    return out


def load_stage01_occurrences(cfg: Config, dxf_files: dict[str, Path]) -> list[IndexedOccurrence]:
    all_json = cfg.stage01_dir / cfg.occurrence_json_name
    if all_json.exists():
        rows = load_occurrences_from_all_json(all_json)
        if rows:
            return rows
    return load_occurrences_from_stage01_dirs(cfg, dxf_files)


def resolve_dxf_path(source_dxf: str, dxf_files: dict[str, Path], cfg: Config) -> Path | None:
    source = str(source_dxf or "")
    if source in dxf_files:
        return dxf_files[source]
    stem = Path(source).stem
    if stem in dxf_files:
        return dxf_files[stem]
    if source and Path(source).exists():
        return Path(source)
    candidate = cfg.dxf_dir / source
    if candidate.exists():
        return candidate
    return None


def extract_material_regions_with_catalog(
    dxf_path: Path,
    cfg: Config,
) -> tuple[list[MaterialRegion], dict[str, int], dict[str, int]]:
    doc = ezdxf.readfile(str(dxf_path))
    regions: list[MaterialRegion] = []
    all_hatch_layers: Counter[str] = Counter()
    material_layers: Counter[str] = Counter()

    # Important: material HATCH is usually inside block definitions referenced by
    # modelspace INSERTs. Direct modelspace scanning misses these regions.
    for e in iter_modelspace_entities_flat(doc):
        if not getattr(e, "is_alive", True):
            continue
        if upper(e.dxftype()) != "HATCH":
            continue
        layer = norm_layer(entity_layer(e))
        all_hatch_layers[layer] += 1
        if not is_material_layer(layer, cfg):
            continue
        pts = hatch_points(e)
        box = points_bbox(pts)
        if box is None:
            continue
        if box.width < cfg.min_region_width or box.height < cfg.min_region_height:
            continue
        c = box.center
        regions.append(MaterialRegion(
            id=len(regions) + 1,
            source_dxf=dxf_path.name,
            layer=layer,
            bbox=box.to_list(),
            center=[c[0], c[1]],
            handle=entity_handle(e),
        ))
        material_layers[layer] += 1
    return regions, dict(all_hatch_layers), dict(material_layers)


def extract_glass_regions(dxf_path: Path, cfg: Config) -> list[MaterialRegion]:
    regions, _, _ = extract_material_regions_with_catalog(dxf_path, cfg)
    return regions


def side_gap_left(point: tuple[float, float], box: BBox) -> float:
    x, _ = point
    if box.maxx <= x:
        return x - box.maxx
    if box.minx <= x <= box.maxx and box.center[0] <= x:
        # If the point is inside a large HATCH bbox, do not use center distance.
        # Use nearest vertical edge distance so huge background-like regions
        # such as xx cannot win over a real adjacent glass/aluminum cell.
        return min(abs(x - box.minx), abs(x - box.maxx)) + 10.0
    return float("inf")


def side_gap_right(point: tuple[float, float], box: BBox) -> float:
    x, _ = point
    if box.minx >= x:
        return box.minx - x
    if box.minx <= x <= box.maxx and box.center[0] >= x:
        return min(abs(x - box.minx), abs(x - box.maxx)) + 10.0
    return float("inf")


def side_gap_bottom(point: tuple[float, float], box: BBox) -> float:
    _, y = point
    if box.maxy <= y:
        return y - box.maxy
    if box.miny <= y <= box.maxy and box.center[1] <= y:
        return min(abs(y - box.miny), abs(y - box.maxy)) + 10.0
    return float("inf")


def side_gap_top(point: tuple[float, float], box: BBox) -> float:
    _, y = point
    if box.miny >= y:
        return box.miny - y
    if box.miny <= y <= box.maxy and box.center[1] >= y:
        return min(abs(y - box.miny), abs(y - box.maxy)) + 10.0
    return float("inf")


def best_side_region(
    regions: list[MaterialRegion],
    point: tuple[float, float],
    side: str,
    cfg: Config,
) -> tuple[MaterialRegion, float] | None:
    candidates: list[tuple[float, MaterialRegion]] = []
    x, y = point
    for r in regions:
        b = r.bbox_obj
        if side in {"left", "right"}:
            cross = b.cross_distance_y(y)
            if cross > cfg.cross_axis_tol:
                continue
            gap = side_gap_left(point, b) if side == "left" else side_gap_right(point, b)
        else:
            cross = b.cross_distance_x(x)
            if cross > cfg.cross_axis_tol:
                continue
            gap = side_gap_bottom(point, b) if side == "bottom" else side_gap_top(point, b)
        if not math.isfinite(gap):
            continue
        if gap > cfg.max_side_gap:
            continue

        # Distance score plus a light size penalty. The size penalty prevents
        # very large HATCH regions from dominating merely because they contain
        # the cut point.
        area_scale = math.sqrt(max(b.width, 0.0) * max(b.height, 0.0))
        score = gap + cross * 0.75 + b.distance_to_point(point) * 0.15 + area_scale * 0.015

        candidates.append((score, r))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1], candidates[0][0]


def relation_pair_candidate(
    regions: list[MaterialRegion],
    point: tuple[float, float],
    relation: str,
    cfg: Config,
) -> dict[str, Any] | None:
    if relation == "left_right":
        a = best_side_region(regions, point, "left", cfg)
        b = best_side_region(regions, point, "right", cfg)
        if not a or not b or a[0].id == b[0].id:
            return None
        score = a[1] + b[1]
        pair = [a[0].layer, b[0].layer]
        selected = [a[0], b[0]]
    elif relation == "top_bottom":
        top = best_side_region(regions, point, "top", cfg)
        bottom = best_side_region(regions, point, "bottom", cfg)
        if not top or not bottom or top[0].id == bottom[0].id:
            return None
        score = top[1] + bottom[1]
        pair = [top[0].layer, bottom[0].layer]
        selected = [top[0], bottom[0]]
    else:
        return None

    confidence = max(0.05, min(0.98, 1.0 / (1.0 + score / 1500.0)))
    return {
        "relation": relation,
        "pair": pair,
        "selected": selected,
        "score": score,
        "confidence": confidence,
    }


def cutline_axis_preference(angle_deg: float | None) -> str | None:
    if angle_deg is None:
        return None
    a = abs(float(angle_deg)) % 180.0
    if a <= 30.0 or a >= 150.0:
        return "left_right"
    if 60.0 <= a <= 120.0:
        return "top_bottom"
    return None


def choose_glass_signature(occ: IndexedOccurrence, regions: list[MaterialRegion], cfg: Config) -> GlassSignature:
    point = (float(occ.cut_point[0]), float(occ.cut_point[1]))
    candidates = []
    for relation in ("left_right", "top_bottom"):
        c = relation_pair_candidate(regions, point, relation, cfg)
        if c:
            candidates.append(c)
    if not candidates:
        return GlassSignature(
            occurrence_id=occ.occurrence_id,
            source_dxf=occ.source_dxf,
            drawing_no=occ.drawing_no,
            section_no=occ.section_no,
            node=occ.node,
            callout_id=occ.callout_id,
            cut_point=occ.cut_point,
            placement_point=occ.placement_point,
            status="no_two_glass_pair",
            relation=None,
            glass_pair=[],
            glass_pair_key="",
            confidence=0.0,
            score=None,
            sample_method="indexed_cut_point_nearby_hatch",
            selected_region_ids=[],
            selected_region_bboxes=[],
            cutline_angle_deg=occ.cutline_angle_deg,
            reason="no_left_right_or_top_bottom_glass_pair_found",
        )

    preferred = cutline_axis_preference(occ.cutline_angle_deg) if cfg.prefer_cutline_axis else None
    def rank(c: dict[str, Any]) -> tuple[float, float]:
        penalty = 0.0 if preferred is None or c["relation"] == preferred else 500.0
        return (float(c["score"]) + penalty, -float(c["confidence"]))

    best = min(candidates, key=rank)
    pair = [norm_layer(x) for x in best["pair"]]
    selected: list[MaterialRegion] = best["selected"]
    return GlassSignature(
        occurrence_id=occ.occurrence_id,
        source_dxf=occ.source_dxf,
        drawing_no=occ.drawing_no,
        section_no=occ.section_no,
        node=occ.node,
        callout_id=occ.callout_id,
        cut_point=occ.cut_point,
        placement_point=occ.placement_point,
        status="ok",
        relation=best["relation"],
        glass_pair=pair,
        glass_pair_key=f"{best['relation']}::{pair[0]} -> {pair[1]}",
        confidence=round(float(best["confidence"]), 4),
        score=round(float(best["score"]), 4),
        sample_method="indexed_cut_point_nearby_hatch",
        selected_region_ids=[r.id for r in selected],
        selected_region_bboxes=[r.bbox for r in selected],
        cutline_angle_deg=occ.cutline_angle_deg,
        reason="matched_two_glass_regions_near_indexed_cut_point",
    )


def aggregate_locator_map(signatures: list[GlassSignature], cfg: Config) -> dict[str, Any]:
    by_node: dict[str, list[GlassSignature]] = defaultdict(list)
    for sig in signatures:
        if sig.status == "ok" and sig.relation and sig.glass_pair:
            by_node[sig.node].append(sig)

    rules: dict[str, Any] = {}
    for node, rows in sorted(by_node.items()):
        counter = Counter(sig.glass_pair_key for sig in rows)
        dominant_key, support = counter.most_common(1)[0]
        dominant_rows = [sig for sig in rows if sig.glass_pair_key == dominant_key]
        sample = dominant_rows[0]
        occurrence_count = len(rows)
        dominant_ratio = support / max(occurrence_count, 1)
        mean_conf = sum(sig.confidence for sig in dominant_rows) / max(len(dominant_rows), 1)
        usable = (
            support >= cfg.min_support
            and dominant_ratio >= cfg.min_dominant_ratio
            and mean_conf >= cfg.min_mean_confidence
        )
        rules[node] = {
            "node": node,
            "locator_type": locator_type_for_pair(sample.glass_pair, cfg),
            "edge_sides": edge_sides_for_pair(sample.glass_pair, sample.relation, cfg),
            "relation": sample.relation,
            "glass_pair": sample.glass_pair,
            "glass_pair_key": sample.glass_pair_key,
            "support_count": support,
            "occurrence_count": occurrence_count,
            "dominant_ratio": round(dominant_ratio, 4),
            "mean_confidence": round(mean_conf, 4),
            "usable_without_index": usable,
            "locator_point_policy": "midpoint_of_detected_glass_boundary",
            "source_occurrence_ids": [sig.occurrence_id for sig in dominant_rows],
            "all_observed_glass_pair_counter": dict(counter),
            "stage": "indexed_node_to_material_edge_locator_rule",
        }
    return rules


def summarize_signature_rows(rows: list[GlassSignature], cfg: Config) -> dict[str, Any]:
    mean_conf = sum(sig.confidence for sig in rows) / max(len(rows), 1)
    scores = [sig.score for sig in rows if sig.score is not None]
    mean_score = sum(float(x) for x in scores) / max(len(scores), 1) if scores else None
    sample = rows[0]
    support = len(rows)
    if support >= 2 and mean_conf >= 0.75:
        quality = "high_confidence"
        auto_usable = True
    elif support >= 2 and mean_conf >= 0.35:
        quality = "medium_confidence_review"
        auto_usable = False
    elif support == 1:
        quality = "single_support_review"
        auto_usable = False
    else:
        quality = "low_confidence_review"
        auto_usable = False

    return {
        "relation": sample.relation,
        "locator_type": locator_type_for_pair(sample.glass_pair, cfg),
        "edge_sides": edge_sides_for_pair(sample.glass_pair, sample.relation, cfg),
        "materials": sample.glass_pair,
        "glass_pair": sample.glass_pair,
        "glass_pair_key": sample.glass_pair_key,
        "support_count": support,
        "mean_confidence": round(mean_conf, 4),
        "mean_score": round(mean_score, 4) if mean_score is not None else None,
        "rule_quality": quality,
        "auto_usable": auto_usable,
        "source_occurrence_ids": [sig.occurrence_id for sig in rows],
        "source_nodes": sorted(set(sig.node for sig in rows)),
        "sample_cut_points": [sig.cut_point for sig in rows[:10]],
        "sample_selected_region_bboxes": [sig.selected_region_bboxes for sig in rows[:5]],
    }


def build_node_to_glass_rule_library(signatures: list[GlassSignature], cfg: Config) -> dict[str, Any]:
    by_node_pair: dict[tuple[str, str], list[GlassSignature]] = defaultdict(list)
    by_node_total: Counter[str] = Counter()
    for sig in signatures:
        if sig.status != "ok" or not sig.relation or not sig.glass_pair_key:
            continue
        by_node_total[sig.node] += 1
        by_node_pair[(sig.node, sig.glass_pair_key)].append(sig)

    node_rules: dict[str, Any] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (node, _pair_key), rows in by_node_pair.items():
        grouped[node].append(summarize_signature_rows(rows, cfg))

    for node, items in sorted(grouped.items()):
        items.sort(key=lambda r: (-int(r["support_count"]), -float(r["mean_confidence"]), str(r["glass_pair_key"])))
        node_rules[node] = {
            "node": node,
            "occurrence_count": int(by_node_total[node]),
            "signature_count": len(items),
            "auto_usable_signature_count": sum(1 for r in items if r.get("auto_usable")),
            "locator_signatures": items,
            "stage": "indexed_node_to_material_locator_signatures",
        }
    return node_rules


def build_glass_to_node_rule_library(signatures: list[GlassSignature], cfg: Config) -> dict[str, Any]:
    by_pair_node: dict[tuple[str, str], list[GlassSignature]] = defaultdict(list)
    by_pair_total: Counter[str] = Counter()
    for sig in signatures:
        if sig.status != "ok" or not sig.relation or not sig.glass_pair_key:
            continue
        by_pair_total[sig.glass_pair_key] += 1
        by_pair_node[(sig.glass_pair_key, sig.node)].append(sig)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (pair_key, node), rows in by_pair_node.items():
        item = summarize_signature_rows(rows, cfg)
        item["node"] = node
        item["recommended_node"] = node
        grouped[pair_key].append(item)

    out: dict[str, Any] = {}
    for pair_key, nodes in sorted(grouped.items()):
        nodes.sort(key=lambda r: (-int(r["support_count"]), -float(r["mean_confidence"]), str(r["node"])))
        sample = nodes[0]
        top_support = int(sample["support_count"])
        total_support = int(by_pair_total[pair_key])
        top_ratio = top_support / max(total_support, 1)
        conflict = len(nodes) > 1 and top_ratio < 0.75
        if conflict:
            quality = "conflict_review"
            auto_usable = False
        elif sample.get("auto_usable"):
            quality = "high_confidence"
            auto_usable = True
        elif top_support == 1:
            quality = "single_support_review"
            auto_usable = False
        else:
            quality = "medium_confidence_review"
            auto_usable = False

        out[pair_key] = {
            "rule_key": pair_key,
            "relation": sample["relation"],
            "materials": sample["materials"],
            "locator_type": sample.get("locator_type") or locator_type_for_pair(sample["materials"], cfg),
            "edge_sides": sample.get("edge_sides", []),
            "recommended_nodes": nodes,
            "total_support_count": total_support,
            "top_node_support_ratio": round(top_ratio, 4),
            "rule_quality": quality,
            "auto_usable": auto_usable,
            "locator_point_policy": "midpoint_of_detected_material_boundary",
            "stage": "material_or_edge_relation_to_indexed_node_rule",
        }
    return out


def build_material_catalog_payload(
    cfg: Config,
    all_hatch_layer_counter_by_dxf: dict[str, dict[str, int]],
    material_layer_counter_by_dxf: dict[str, dict[str, int]],
    glass_region_count_by_dxf: dict[str, int],
) -> dict[str, Any]:
    all_hatch_layers = sorted({k for counter in all_hatch_layer_counter_by_dxf.values() for k in counter})
    material_layers = sorted({k for counter in material_layer_counter_by_dxf.values() for k in counter})
    return {
        "config": {
            "material_layer_prefixes": list(cfg.glass_layer_prefixes),
            "material_extra_layers": list(cfg.material_extra_layers),
            "material_exclude_layers": list(cfg.material_exclude_layers),
            "edge_material_layers": list(cfg.edge_material_layers),
            "include_all_hatch_layers": cfg.include_all_hatch_layers,
        },
        "summary": {
            "all_hatch_layer_count": len(all_hatch_layers),
            "material_layer_count": len(material_layers),
            "material_region_count_by_dxf": glass_region_count_by_dxf,
        },
        "all_hatch_layers": all_hatch_layers,
        "material_layers": material_layers,
        "all_hatch_layer_counter_by_dxf": all_hatch_layer_counter_by_dxf,
        "material_layer_counter_by_dxf": material_layer_counter_by_dxf,
    }


def write_debug_dxf(path: Path, signatures: list[GlassSignature]) -> None:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    ensure_layer(doc, "ST_GLASS_SIG_OK", 3)
    ensure_layer(doc, "ST_GLASS_SIG_FAIL", 1)
    ensure_layer(doc, "ST_GLASS_SIG_TEXT", 7)
    ensure_layer(doc, "ST_GLASS_SIG_BOX", 5)

    if not signatures:
        msp.add_text("NO GLASS SIGNATURES", dxfattribs={"layer": "ST_GLASS_SIG_TEXT", "height": 100}).set_placement((0, 0))
        doc.saveas(str(path))
        return

    for sig in signatures:
        x, y = sig.cut_point
        layer = "ST_GLASS_SIG_OK" if sig.status == "ok" else "ST_GLASS_SIG_FAIL"
        msp.add_circle((x, y), 45.0, dxfattribs={"layer": layer})
        label = f"{sig.node} {sig.relation or sig.status}"
        if sig.glass_pair:
            label += f" {sig.glass_pair[0]} | {sig.glass_pair[1]}"
        msp.add_text(label, dxfattribs={"layer": "ST_GLASS_SIG_TEXT", "height": 35.0}).set_placement((x + 60.0, y + 60.0))
        for b in sig.selected_region_bboxes:
            try:
                minx, miny, maxx, maxy = b
                msp.add_lwpolyline(
                    [(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)],
                    close=True,
                    dxfattribs={"layer": "ST_GLASS_SIG_BOX"},
                )
            except Exception:
                pass
    doc.saveas(str(path))


def ensure_layer(doc, name: str, color: int) -> None:
    if name not in doc.layers:
        doc.layers.add(name, color=color)


def run(cfg: Config) -> dict[str, Any]:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    dxf_files = find_dxf_files(cfg)
    occurrences = load_stage01_occurrences(cfg, dxf_files)
    log(f"[stage02] occurrences loaded: {len(occurrences)}", cfg)

    regions_cache: dict[Path, list[MaterialRegion]] = {}
    glass_region_count_by_dxf: dict[str, int] = {}
    glass_layer_counter_by_dxf: dict[str, dict[str, int]] = {}
    all_hatch_layer_counter_by_dxf: dict[str, dict[str, int]] = {}
    material_layer_counter_by_dxf: dict[str, dict[str, int]] = {}
    signatures: list[GlassSignature] = []
    missing_dxf = 0

    for occ in occurrences:
        dxf_path = resolve_dxf_path(occ.source_dxf, dxf_files, cfg)
        if dxf_path is None:
            missing_dxf += 1
            signatures.append(GlassSignature(
                occurrence_id=occ.occurrence_id,
                source_dxf=occ.source_dxf,
                drawing_no=occ.drawing_no,
                section_no=occ.section_no,
                node=occ.node,
                callout_id=occ.callout_id,
                cut_point=occ.cut_point,
                placement_point=occ.placement_point,
                status="missing_source_dxf",
                relation=None,
                glass_pair=[],
                glass_pair_key="",
                confidence=0.0,
                score=None,
                sample_method="indexed_cut_point_nearby_hatch",
                selected_region_ids=[],
                selected_region_bboxes=[],
                cutline_angle_deg=occ.cutline_angle_deg,
                reason="source_dxf_not_found",
            ))
            continue
        if dxf_path not in regions_cache:
            regions, all_hatches, material_layers = extract_material_regions_with_catalog(dxf_path, cfg)
            regions_cache[dxf_path] = regions
            glass_region_count_by_dxf[dxf_path.name] = len(regions_cache[dxf_path])
            glass_layer_counter_by_dxf[dxf_path.name] = dict(Counter(r.layer for r in regions_cache[dxf_path]))
            all_hatch_layer_counter_by_dxf[dxf_path.name] = all_hatches
            material_layer_counter_by_dxf[dxf_path.name] = material_layers
            log(f"[stage02] material regions {dxf_path.name}: {len(regions_cache[dxf_path])}", cfg)
        signatures.append(choose_glass_signature(occ, regions_cache[dxf_path], cfg))

    locator_map = aggregate_locator_map(signatures, cfg)
    node_to_glass_rules = build_node_to_glass_rule_library(signatures, cfg)
    glass_to_node_rules = build_glass_to_node_rule_library(signatures, cfg)
    material_catalog = build_material_catalog_payload(
        cfg,
        all_hatch_layer_counter_by_dxf,
        material_layer_counter_by_dxf,
        glass_region_count_by_dxf,
    )

    out_signatures = cfg.out_dir / "stage_02_indexed_node_glass_signatures.json"
    out_report = cfg.out_dir / "stage_02_indexed_node_glass_signatures_report.json"
    out_map = cfg.out_dir / "stage_03_indexed_node_glass_locator_map.json"
    out_map_report = cfg.out_dir / "stage_03_indexed_node_glass_locator_report.json"
    out_debug = cfg.out_dir / "stage_02_indexed_node_glass_signatures_debug.dxf"
    out_material_catalog = cfg.out_dir / "material_layer_catalog.json"
    out_node_to_glass = cfg.out_dir / "stage_04_node_to_glass_rule_library.json"
    out_glass_to_node = cfg.out_dir / "stage_04_glass_to_node_rule_library.json"
    out_glass_rule_report = cfg.out_dir / "stage_04_glass_locator_rule_report.json"

    write_json(out_signatures, [asdict(sig) for sig in signatures])
    write_json(out_map, locator_map)
    write_json(out_material_catalog, material_catalog)
    write_json(out_node_to_glass, node_to_glass_rules)
    write_json(out_glass_to_node, glass_to_node_rules)

    report = {
        "input": {
            "stage01_dir": str(cfg.stage01_dir),
            "dxf_dir": str(cfg.dxf_dir),
            "dxf_globs": cfg.dxf_globs,
        },
        "output": {
            "signatures_json": str(out_signatures),
            "locator_map_json": str(out_map),
            "debug_dxf": str(out_debug) if cfg.make_debug_dxf else None,
            "material_layer_catalog_json": str(out_material_catalog),
            "node_to_glass_rule_library_json": str(out_node_to_glass),
            "glass_to_node_rule_library_json": str(out_glass_to_node),
            "glass_locator_rule_report_json": str(out_glass_rule_report),
        },
        "counts": {
            "occurrence_count": len(occurrences),
            "signature_count": len(signatures),
            "signatures_ok": sum(1 for s in signatures if s.status == "ok"),
            "missing_source_dxf": missing_dxf,
            "unique_node_count": len(set(s.node for s in signatures)),
            "unique_ok_node_count": len(set(s.node for s in signatures if s.status == "ok")),
            "locator_rule_count": len(locator_map),
            "usable_without_index_count": sum(1 for r in locator_map.values() if r.get("usable_without_index")),
            "node_to_glass_rule_count": len(node_to_glass_rules),
            "glass_to_node_rule_count": len(glass_to_node_rules),
            "auto_usable_glass_to_node_rule_count": sum(1 for r in glass_to_node_rules.values() if r.get("auto_usable")),
            "review_glass_to_node_rule_count": sum(1 for r in glass_to_node_rules.values() if not r.get("auto_usable")),
        },
        "signature_status_counter": dict(Counter(s.status for s in signatures)),
        "relation_counter": dict(Counter(str(s.relation) for s in signatures if s.relation)),
        "ok_node_counter": dict(Counter(s.node for s in signatures if s.status == "ok")),
        "glass_region_count_by_dxf": glass_region_count_by_dxf,
        "glass_layer_counter_by_dxf": glass_layer_counter_by_dxf,
        "config": {
            "material_layer_prefixes": list(cfg.glass_layer_prefixes),
            "material_extra_layers": list(cfg.material_extra_layers),
            "material_exclude_layers": list(cfg.material_exclude_layers),
            "edge_material_layers": list(cfg.edge_material_layers),
            "include_all_hatch_layers": cfg.include_all_hatch_layers,
            "cross_axis_tol": cfg.cross_axis_tol,
            "max_side_gap": cfg.max_side_gap,
            "min_support": cfg.min_support,
            "min_dominant_ratio": cfg.min_dominant_ratio,
            "min_mean_confidence": cfg.min_mean_confidence,
            "prefer_cutline_axis": cfg.prefer_cutline_axis,
        },
    }
    write_json(out_report, report)

    map_report = {
        "source_signatures_json": str(out_signatures),
        "locator_map_json": str(out_map),
        "counts": report["counts"],
        "usable_nodes": sorted([node for node, row in locator_map.items() if row.get("usable_without_index")]),
        "review_nodes": sorted([node for node, row in locator_map.items() if not row.get("usable_without_index")]),
        "rules": locator_map,
    }
    write_json(out_map_report, map_report)

    glass_rule_report = {
        "source_signatures_json": str(out_signatures),
        "material_layer_catalog_json": str(out_material_catalog),
        "node_to_glass_rule_library_json": str(out_node_to_glass),
        "glass_to_node_rule_library_json": str(out_glass_to_node),
        "counts": report["counts"],
        "auto_usable_rule_keys": sorted([k for k, r in glass_to_node_rules.items() if r.get("auto_usable")]),
        "review_rule_keys": sorted([k for k, r in glass_to_node_rules.items() if not r.get("auto_usable")]),
        "rule_quality_counter": dict(Counter(str(r.get("rule_quality")) for r in glass_to_node_rules.values())),
        "material_layer_catalog_summary": material_catalog["summary"],
    }
    write_json(out_glass_rule_report, glass_rule_report)

    if cfg.make_debug_dxf:
        write_debug_dxf(out_debug, signatures)

    pipeline_report = {
        "stage02_report": str(out_report),
        "stage03_report": str(out_map_report),
        "stage04_report": str(out_glass_rule_report),
        "summary": report["counts"],
    }
    write_json(cfg.out_dir / "pipeline_report.json", pipeline_report)
    return pipeline_report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="从已定位索引节点采样材料 HATCH 关系，生成无索引节点定位规则。")
    p.add_argument("--stage01-dir", default=r"E:\yan0\幕墙设计\output\stage01_index_overlay_review")
    p.add_argument("--dxf-dir", default=r"E:\yan0\幕墙设计\input")
    p.add_argument("--dxf-globs", default="04.Parital Elevation 2026.03.18_4001-4009.dxf,04.Parital Elevation 2026.03.18_4010-4018.dxf")
    p.add_argument("--out-dir", default=r"E:\yan0\幕墙设计\output\indexed_node_glass_locator")
    p.add_argument("--glass-layer-prefixes", default="SG,VG,AL")
    p.add_argument("--material-layer-prefixes", default=None, help="Alias of --glass-layer-prefixes. Example: SG,VG,AL")
    p.add_argument("--material-extra-layers", default="xx")
    p.add_argument("--material-exclude-layers", default="USER-F,JIAO,TC,TC1,SEAL,pj,型材填充,A-DETL-GENF-2,PMI-Die,XC,XC-J")
    p.add_argument("--edge-material-layers", default="xx", help="Structural edge / void-side material layers. Example: xx")
    p.add_argument("--fallback-material-layers", default=None, help="Deprecated alias of --edge-material-layers; kept for compatibility.")
    p.add_argument("--include-all-hatch-layers", action="store_true")
    p.add_argument("--cross-axis-tol", type=float, default=1800.0)
    p.add_argument("--max-side-gap", type=float, default=3500.0)
    p.add_argument("--min-support", type=int, default=2)
    p.add_argument("--min-dominant-ratio", type=float, default=0.75)
    p.add_argument("--min-mean-confidence", type=float, default=0.35)
    p.add_argument("--no-prefer-cutline-axis", action="store_true")
    p.add_argument("--no-debug-dxf", action="store_true")
    p.add_argument("--verbose", action="store_true")
    return p


def main() -> None:
    args = build_arg_parser().parse_args()
    cfg = Config(
        stage01_dir=Path(args.stage01_dir),
        dxf_dir=Path(args.dxf_dir),
        dxf_globs=parse_csv_list(args.dxf_globs),
        out_dir=Path(args.out_dir),
        glass_layer_prefixes=parse_csv_tuple(args.material_layer_prefixes or args.glass_layer_prefixes, MATERIAL_PREFIXES),
        material_extra_layers=parse_csv_tuple(args.material_extra_layers, DEFAULT_MATERIAL_EXTRA_LAYERS),
        material_exclude_layers=parse_csv_tuple(args.material_exclude_layers, DEFAULT_MATERIAL_EXCLUDE_LAYERS),
        edge_material_layers=parse_csv_tuple(args.edge_material_layers or args.fallback_material_layers, DEFAULT_EDGE_MATERIAL_LAYERS),
        include_all_hatch_layers=args.include_all_hatch_layers,
        cross_axis_tol=args.cross_axis_tol,
        max_side_gap=args.max_side_gap,
        min_support=args.min_support,
        min_dominant_ratio=args.min_dominant_ratio,
        min_mean_confidence=args.min_mean_confidence,
        prefer_cutline_axis=not args.no_prefer_cutline_axis,
        make_debug_dxf=not args.no_debug_dxf,
        verbose=args.verbose,
    )
    result = run(cfg)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print("REPORT:", result["stage02_report"])
    print("LOCATOR REPORT:", result["stage03_report"])


if __name__ == "__main__":
    main()
