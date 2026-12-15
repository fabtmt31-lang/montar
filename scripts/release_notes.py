# SPDX-License-Identifier: GPL-3.0-or-later
"""Nouveautés d'une version (Markdown), tirées de debian/changelog.

    python3 scripts/release_notes.py 1.17.0 > notes.md"""
from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "debian" / "changelog"


def notes(version: str, text: str) -> str:
    entry, inside = [], False
    for line in text.splitlines():
        head = re.match(r"^montar \(([^)]+)\)", line)
        if head:
            if inside:
                break
            inside = head.group(1) == version
            continue
        if not inside or line.startswith(" -- "):
            continue
        if line.startswith("  * "):
            entry.append("- " + line[4:].strip())
        elif line.startswith("    ") and entry:
            entry[-1] += " " + line.strip()
    if not entry:
        raise SystemExit(f"version {version} absente de debian/changelog")
    return "\n".join(entry) + "\n"


if __name__ == "__main__":
    sys.stdout.write(notes(sys.argv[1], CHANGELOG.read_text(encoding="utf-8")))
