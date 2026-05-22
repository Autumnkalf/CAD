from __future__ import annotations

import shutil
from pathlib import Path


def main():
    src_dir = Path(__file__).resolve().parent
    root = Path(r"E:/yan0/幕墙设计")
    dst = root / "cad_preprocess_v5"
    input_dir = root / "input"
    output_dir = root / "output"

    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src_dir, dst)
    print(f"Copied to: {dst}")
    print(f"Input dir: {input_dir}")
    print(f"Output dir: {output_dir}")


if __name__ == "__main__":
    main()
