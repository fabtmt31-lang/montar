# SPDX-License-Identifier: GPL-3.0-or-later
"""Préférences utilisateur (fichier JSON local)."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from montar.core import safe_files
from montar.core.shortcuts import cleaned as cleaned_shortcuts
from montar.i18n import LANGUAGES
from montar.platform import paths

THEMES = ("light", "dark", "system")
PREVIEW_QUALITIES = {"low": 0.25, "medium": 0.5, "full": 1.0}
BACKUP_INTERVALS = (1, 2, 5, 10)  # minutes entre deux copies de sauvegarde
TRASH_DAYS = (7, 30, 90)  # durée de conservation des projets dans la corbeille
ACCENTS = ("#2F7A56", "#4E9A72", "#3A8C86", "#6F9A3A", "#5F7F6C")  # verts de la charte


@dataclass
class Settings:
    theme: str = "light"
    accent: str = ACCENTS[0]  # couleur d'accent (F-UX-01)
    language: str = "system"  # system | fr | en (pris en compte au démarrage)
    projects_dir: str = ""
    preview_quality: str = "medium"
    disabled_modules: list[str] = field(default_factory=list)
    hardware_export: bool = False  # accélération matérielle proposée à l'export
    proxies: bool = True  # proxys légers des vidéos 4K pour un aperçu fluide (F-MED-05)
    video_waveforms: bool = True  # forme d'onde sous les vignettes des clips vidéo
    snap: bool = True  # magnétisme de la timeline à l'ouverture d'un projet
    preview_volume: float = 1.0  # volume d'écoute de l'aperçu (0 à 1)
    safe_zone: bool = False  # zone de sécurité affichée dans l'aperçu
    autosave: bool = True  # enregistrement à chaque modification (sinon Ctrl+S)
    backup_minutes: int = 2  # intervalle des copies datées dans « sauvegardes/ »
    trash_days: int = 30  # projets effacés de la corbeille après ce nombre de jours
    shortcuts: dict[str, str] = field(default_factory=dict)  # touches personnalisées (F-UX-07)
    catalog_enabled: bool = False  # catalogue de modules en ligne (F-MOD-08), sur demande
    catalog_url: str = ""  # vide : adresse par défaut (montar.core.catalog.DEFAULT_URL)
    side_width: int = 320  # largeur du volet de gauche de l'éditeur (réglée à la souris)
    inspector_width: int = 360  # largeur de l'inspecteur
    inspector_pinned: bool = False  # inspecteur en colonne fixe (sinon volet escamotable)
    tour_done: bool = False  # visite guidée de l'écran de montage déjà faite ou passée
    update_check: bool = False  # recherche des mises à jour au démarrage (sur accord)
    update_last: float = 0.0  # dernière recherche (horodatage)
    update_notified: str = ""  # dernière version signalée (une seule notification)

    recovered = ""  # fichier abîmé au chargement : « copie » reprise ou valeurs par « défaut »

    @property
    def projects_path(self) -> Path:
        return Path(self.projects_dir) if self.projects_dir else paths.default_projects_dir()

    @classmethod
    def load(cls, file: Path) -> Settings:
        """Préférences enregistrées. Fichier abîmé : mis de côté (« .abime »), la copie du
        dernier démarrage réussi prend sa place, sinon les valeurs par défaut ; `recovered`
        le dit (« copie » ou « défaut »)."""
        data, recovered = _read(file), ""
        if data is None and file.exists():
            data = _read(_backup(file))
            recovered = "copie" if data is not None else "défaut"
            try:
                file.replace(file.with_name(file.name + ".abime"))
            except OSError:
                pass
        elif data is not None:
            try:
                safe_files.write_text(_backup(file), json.dumps(data, ensure_ascii=False,
                                                                indent=2))
            except OSError:
                pass
        settings = cls._from_dict(data or {})
        settings.recovered = recovered
        return settings

    @classmethod
    def _from_dict(cls, data: dict) -> Settings:
        defaults = cls()
        values = {f.name: data[f.name] for f in fields(cls) if f.name in data
                  and type(data[f.name]) is type(getattr(defaults, f.name))
                  and not isinstance(data[f.name], list)}
        disabled = data.get("disabled_modules")
        if isinstance(disabled, list):
            values["disabled_modules"] = [m for m in disabled if isinstance(m, str)]
        settings = cls(**values)
        settings.shortcuts = cleaned_shortcuts(data.get("shortcuts"))
        if settings.language not in ("system", *LANGUAGES):
            settings.language = "system"
        if settings.theme not in THEMES:
            settings.theme = "light"
        if settings.preview_quality not in PREVIEW_QUALITIES:
            settings.preview_quality = "medium"
        settings.preview_volume = max(0.0, min(1.0, settings.preview_volume))
        if settings.trash_days not in TRASH_DAYS:
            settings.trash_days = 30
        if settings.accent.upper() not in ACCENTS:
            settings.accent = ACCENTS[0]
        if settings.backup_minutes not in BACKUP_INTERVALS:
            settings.backup_minutes = 2
        return settings

    def save(self, file: Path) -> None:
        safe_files.write_text(file, json.dumps(asdict(self), ensure_ascii=False, indent=2))


def _backup(file: Path) -> Path:
    return file.with_name(file.name + ".bak")


def _read(file: Path) -> dict | None:
    """Contenu du fichier ; None s'il est absent ou illisible."""
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # JSON incomplet, octets qui ne sont pas du texte
        return None
    return data if isinstance(data, dict) else None
