from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import ezdxf


def upper(v) -> str:
    return str(v).upper() if v is not None else ""


def analyze_file(path: Path) -> dict:
    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()

    top_type_counter = Counter()
    top_layer_counter = Counter()
    top_insert_counter = Counter()
    layer_type_counter = defaultdict(Counter)

    for e in msp:
        if not e.is_alive:
            continue
        t = upper(e.dxftype())
        layer = upper(e.dxf.get("layer", ""))
        top_type_counter[t] += 1
        top_layer_counter[layer] += 1
        layer_type_counter[layer][t] += 1
        if t == "INSERT":
            top_insert_counter[upper(e.dxf.get("name", ""))] += 1

    block_entity_counter = {}
    for blk in doc.blocks:
        name = upper(getattr(blk, "name", ""))
        c = Counter()
        for e in blk:
            if e.is_alive:
                c[upper(e.dxftype())] += 1
        if c:
            block_entity_counter[name] = dict(c)

    return {
        "path": str(path),
        "dxfversion": doc.dxfversion,
        "layer_count": len(doc.layers),
        "block_count": len(doc.blocks),
        "modelspace_top_type_counter": dict(top_type_counter),
        "modelspace_top_layer_counter": dict(top_layer_counter),
        "modelspace_top_insert_counter": dict(top_insert_counter),
        "modelspace_layer_type_counter": {k: dict(v) for k, v in layer_type_counter.items()},
        "block_entity_counter": block_entity_counter,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=False)
    args = p.parse_args()

    result = analyze_file(Path(args.input))
    if args.output:
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
