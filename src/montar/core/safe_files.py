# SPDX-License-Identifier: GPL-3.0-or-later
"""Écriture sûre des petits fichiers de montar (préférences, listes, réglages enregistrés) :
fichier temporaire puis renommage. Une coupure pendant l'écriture laisse l'ancien intact."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_text(path: Path, text: str) -> None:
    """Remplace le contenu de `path` d'un seul coup (dossier créé au besoin)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
