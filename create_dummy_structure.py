#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
create_dummy_structure.py
==========================

Helper script for testing: reads the directory structure of an input
path (e.g. a real movie library) and recreates the exact same
folder/file structure at the output path - but with only empty (0-byte)
files instead of the real (often huge) movie files.

This lets movie_renamer.py be tested safely against a copy of the
structure, without touching the original library or needing terabytes
of disk space.

Example:
    python create_dummy_structure.py "D:\\Movies" "D:\\Movies_test"
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def build_dummy_structure(input_path: Path, output_path: Path) -> tuple[int, int]:
    """
    Mirrors the directory structure from input_path to output_path,
    creating all subfolders and an empty file of the same name for every
    file.

    Returns: (number of folders created, number of files created).
    """
    dir_count = 0
    file_count = 0

    for src_dir, _dirnames, filenames in os.walk(input_path):
        rel = Path(src_dir).relative_to(input_path)
        dst_dir = output_path / rel
        dst_dir.mkdir(parents=True, exist_ok=True)
        dir_count += 1

        for filename in filenames:
            dst_file = dst_dir / filename
            dst_file.touch(exist_ok=True)
            file_count += 1

    return dir_count, file_count


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Creates a dummy copy of a directory structure with empty files.",
    )
    parser.add_argument("input", type=Path, help="Source directory whose structure is copied")
    parser.add_argument("output", type=Path, help="Target directory for the dummy structure")
    args = parser.parse_args()

    input_path: Path = args.input.resolve()
    output_path: Path = args.output.resolve()

    if not input_path.is_dir():
        print(f"[ERROR] Input path doesn't exist or isn't a directory: {input_path}")
        return 1

    if output_path == input_path or str(output_path).startswith(str(input_path) + "\\") or \
            str(output_path).startswith(str(input_path) + "/"):
        print("[ERROR] Output path must not be inside the input path.")
        return 1

    output_path.mkdir(parents=True, exist_ok=True)

    print(f"Reading structure from: {input_path}")
    print(f"Creating dummy structure in: {output_path}\n")

    dir_count, file_count = build_dummy_structure(input_path, output_path)

    print(f"\nDone: {dir_count} folders, {file_count} empty files created.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
