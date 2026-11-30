# SPDX-License-Identifier: GPL-3.0-or-later
"""Réglages d'effets enregistrés par l'utilisateur : un nom → les valeurs des paramètres,
par effet, réutilisables sur n'importe quel clip, dans tous les projets
(~/.config/montar/reglages-effets.json)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from montar.platform.paths import config_dir

log = logging.getLogger(__name__)


def store_path() -> Path:
    return config_dir() / "reglages-effets.json"


def load(path: Path | None = None) -> dict[str, dict[str, dict[str, Any]]]:
    """effet → {nom → valeurs} ; vide si le fichier manque ou est illisible."""
    path = path or store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {eid: {str(n): dict(v) for n, v in names.items() if isinstance(v, dict)}
            for eid, names in data.items() if isinstance(names, dict)}


def _write(data: dict, path: Path | None) -> None:
    path = path or store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log.warning("réglages d'effets non enregistrés : %s", exc)


def names(effect_id: str, path: Path | None = None) -> dict[str, dict[str, Any]]:
    return load(path).get(effect_id, {})


def save(effect_id: str, name: str, values: dict[str, Any], path: Path | None = None) -> None:
    data = load(path)
    data.setdefault(effect_id, {})[name] = dict(values)
    _write(data, path)


def remove(effect_id: str, name: str, path: Path | None = None) -> None:
    data = load(path)
    if data.get(effect_id, {}).pop(name, None) is not None:
        if not data[effect_id]:
            del data[effect_id]
        _write(data, path)
