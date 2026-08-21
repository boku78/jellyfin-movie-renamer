#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
create_dummy_structure.py
==========================

Hilfsskript für Tests: liest die Verzeichnisstruktur eines Input-Pfads
(z.B. eine echte Filme-Bibliothek) und legt im Output-Pfad die exakt
gleiche Ordner-/Dateistruktur an - jedoch nur mit leeren (0-Byte)
Dateien statt der echten (oft riesigen) Filmdateien.

So lässt sich movie_renamer.py gefahrlos an einer Kopie der Struktur
testen, ohne die Original-Bibliothek zu berühren oder Terabytes an
Speicherplatz zu benötigen.

Beispiel:
    python create_dummy_structure.py "D:\\Filme" "D:\\Filme_test"
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def build_dummy_structure(input_path: Path, output_path: Path) -> tuple[int, int]:
    """
    Spiegelt die Verzeichnisstruktur von input_path nach output_path,
    legt dabei alle Unterordner an und erzeugt für jede Datei eine
    gleichnamige leere Datei.

    Rückgabe: (Anzahl angelegter Ordner, Anzahl angelegter Dateien).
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
        description="Erzeugt eine Dummy-Kopie einer Verzeichnisstruktur mit leeren Dateien.",
    )
    parser.add_argument("input", type=Path, help="Quellverzeichnis, dessen Struktur kopiert wird")
    parser.add_argument("output", type=Path, help="Zielverzeichnis für die Dummy-Struktur")
    args = parser.parse_args()

    input_path: Path = args.input.resolve()
    output_path: Path = args.output.resolve()

    if not input_path.is_dir():
        print(f"[FEHLER] Input-Pfad existiert nicht oder ist kein Verzeichnis: {input_path}")
        return 1

    if output_path == input_path or str(output_path).startswith(str(input_path) + "\\") or \
            str(output_path).startswith(str(input_path) + "/"):
        print("[FEHLER] Output-Pfad darf nicht innerhalb des Input-Pfads liegen.")
        return 1

    output_path.mkdir(parents=True, exist_ok=True)

    print(f"Lese Struktur von: {input_path}")
    print(f"Erzeuge Dummy-Struktur in: {output_path}\n")

    dir_count, file_count = build_dummy_structure(input_path, output_path)

    print(f"\nFertig: {dir_count} Ordner, {file_count} leere Dateien angelegt.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
