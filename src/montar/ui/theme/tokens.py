# SPDX-License-Identifier: GPL-3.0-or-later
"""Jetons de la charte graphique « verts pastel, clair, épuré » (docs/maquettes)."""
from __future__ import annotations

from dataclasses import dataclass

FONT_UI = "Manrope"
FONT_MONO = "JetBrains Mono"

RADIUS_CLIP = 8
RADIUS_CONTROL = 10
RADIUS_CARD = 16
RADIUS_WINDOW = 24


@dataclass(frozen=True)
class Palette:
    dark: bool
    ink: str  # texte principal
    text_muted: str
    forest: str  # actions principales, accent
    on_forest: str  # texte sur fond Forêt
    sage: str
    mint: str  # clips vidéo
    water: str  # clips texte
    pistachio: str  # clips audio
    voiceover: str  # clips voix off
    mist: str  # sélection, survol, boutons tonals
    background: str  # fond des fenêtres
    sidebar: str
    surface: str  # cartes, champs
    field: str  # fond des champs de saisie
    border: str
    preview_bg: str  # fond autour de l'image dans l'aperçu
    shadow: str


LIGHT = Palette(
    dark=False,
    ink="#17261E",
    text_muted="#5E6E65",
    forest="#2F7A56",
    on_forest="#FFFFFF",
    sage="#9CCBB0",
    mint="#BFE3CF",
    water="#C9E7E3",
    pistachio="#D9EBB9",
    voiceover="#E6EBD3",
    mist="#DCEDE2",
    background="#EEF5F0",
    sidebar="#F7FAF8",
    surface="#FFFFFF",
    field="#F4F8F5",
    border="#D8E4DC",
    preview_bg="#E3E6E4",  # gris neutre : ne teinte pas la perception des couleurs
    shadow="#1A17261E",
)

DARK = Palette(
    dark=True,
    ink="#ECEFED",
    text_muted="#A3ADA7",
    forest="#5CB88A",
    on_forest="#0E1A14",
    sage="#5E8F74",
    mint="#2C6149",
    water="#24575F",
    pistachio="#59662B",
    voiceover="#6B5530",
    mist="#26352D",
    background="#161918",  # gris presque neutres : la couleur reste aux images
    sidebar="#1B1F1D",
    surface="#202422",
    field="#191D1B",
    border="#323835",
    preview_bg="#0E100F",
    shadow="#66000000",
)

# Couleurs d'accent proposées dans les préférences (maquette 06), thème clair.
from montar.core.settings import ACCENTS  # noqa: E402,F401 - une seule définition
