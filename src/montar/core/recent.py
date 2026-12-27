# SPDX-License-Identifier: GPL-3.0-or-later
"""Liste des projets récents, stockée localement."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from montar.core import safe_files
from montar.core.project import Project, ProjectError

MAX_RECENT = 50


@dataclass
class RecentEntry:
    path: Path
    name: str
    aspect: str
    modified: float  # horodatage du fichier
    thumbnail_media: str | None  # chemin du premier média visuel, pour la vignette
    duration: float = 0.0  # secondes
    position: float = 0.0  # tête de lecture à la dernière fermeture (secondes)
    # piste vidéo principale : (début, fin en secondes, média ou None)
    clips: list[tuple[float, float, str | None]] = field(default_factory=list)
    still: str = ""  # image de l'aperçu à la dernière fermeture


def _describe(path: Path, project: Project, modified: float, position: int) -> RecentEntry:
    media = {m.id: m for m in project.media}
    visual = next((m.path for m in project.media if m.kind in ("video", "image")), None)
    fps = max(1, project.fps)
    clips: list[tuple[float, float, str | None]] = []
    for track in project.tracks[::-1]:  # la plus basse des pistes vidéo porte le film
        if track.kind != "video":
            continue
        for c in sorted((c for c in project.clips if c.track_id == track.id),
                        key=lambda c: c.start):
            m = media.get(c.media_id)
            clips.append((c.start / fps, c.end / fps, m.path if m is not None else None))
        if clips:
            break
    end = max((c.end for c in project.clips), default=0)
    return RecentEntry(path, project.name, project.format_label, modified, visual, end / fps,
                       min(max(0, position), end) / fps, clips)


class RecentProjects:
    def __init__(self, store: Path) -> None:
        self._store = store
        self._positions = store.with_name("positions.json")

    # où l'on s'était arrêté dans chaque projet ; hors du projet : le déplacement de la tête
    # de lecture n'est pas une modification
    def positions(self) -> dict[str, int]:
        try:
            data = json.loads(self._positions.read_text(encoding="utf-8"))
            return {k: int(v) for k, v in data.items() if isinstance(v, (int, float))}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def position(self, path: Path) -> int:
        return self.positions().get(str(path.resolve()), 0)

    def set_position(self, path: Path, frame: int) -> None:
        known = {str(p) for p in self.paths()}
        data = {k: v for k, v in self.positions().items() if k in known}
        data[str(path.resolve())] = int(frame)
        safe_files.write_text(self._positions, json.dumps(data, ensure_ascii=False, indent=1))

    def paths(self) -> list[Path]:
        try:
            data = json.loads(self._store.read_text(encoding="utf-8"))
            return [Path(p) for p in data if isinstance(p, str)]
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, paths: list[Path]) -> None:
        safe_files.write_text(self._store, json.dumps([str(p) for p in paths[:MAX_RECENT]],
                                                      ensure_ascii=False, indent=1))

    def add(self, path: Path) -> None:
        path = path.resolve()
        self._write([path] + [p for p in self.paths() if p != path])

    def remove(self, path: Path) -> None:
        path = path.resolve()
        self._write([p for p in self.paths() if p != path])

    def entries(self) -> list[RecentEntry]:
        """Projets existants, du plus récemment modifié au plus ancien."""
        result = []
        positions = self.positions()
        for path in self.paths():
            try:
                project = Project.load(path)
                modified = path.stat().st_mtime
            except (ProjectError, OSError):
                continue
            result.append(_describe(path, project, modified, positions.get(str(path), 0)))
        result.sort(key=lambda e: e.modified, reverse=True)
        return result
