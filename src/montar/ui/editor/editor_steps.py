# SPDX-License-Identifier: GPL-3.0-or-later
"""Étapes de montage : Monter, Habiller, Son, Image, Finir. Chaque étape ouvre le panneau, les
outils et la hauteur de pistes qui lui conviennent ; rien n'est verrouillé, le rail de gauche
reste là et l'on passe d'une étape à l'autre quand on veut."""
from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QButtonGroup, QFrame, QHBoxLayout, QPushButton

from montar.i18n import _
from montar.ui.widgets import button

# (clé, intitulé, icône, info-bulle, panneau de gauche)
STEPS = (
    ("edit", "Monter", "scissors", "Choisir et assembler les images", "media"),
    ("dress", "Habiller", "type", "Titres, éléments et transitions", "text"),
    ("sound", "Son", "music", "Niveaux, voix et musique", "audio"),
    ("image", "Image", "contrast", "Couleurs et effets", "effects"),
    ("finish", "Finir", "circle-check", "Vérifier et exporter", "finish"),
)
_SIDES = {key: side for key, _t, _i, _d, side in STEPS}
# part de la hauteur donnée à l'aperçu (le reste revient à la timeline)
PREVIEW_SHARE = {"edit": 0.67, "sound": 0.56}


class StepBar(QFrame):
    """Barre des étapes, au milieu de l'en-tête ; icônes seules quand la place manque."""

    changed = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("StepBar")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        group = QButtonGroup(self)
        self.buttons: dict[str, QPushButton] = {}
        for key, text, icon, tip, _side in STEPS:
            b = button(_(text), "step", icon, tooltip=_(tip))
            b.setCheckable(True)
            b.clicked.connect(lambda _on=False, k=key: self.changed.emit(k))
            group.addButton(b)
            layout.addWidget(b)
            self.buttons[key] = b
        self._full = layout.sizeHint().width()
        self.set_current(STEPS[0][0])

    def set_current(self, key: str) -> None:
        self.buttons[key].setChecked(True)

    def current(self) -> str:
        return next(k for k, b in self.buttons.items() if b.isChecked())

    def set_compact(self, on: bool) -> None:
        for key, text, _i, _d, _s in STEPS:
            self.buttons[key].setText("" if on else _(text))


class StepActions:
    """Changement d'étape (mélangé à la page de l'éditeur)."""

    def set_step(self, key: str) -> None:
        if key == self.step:
            self.show_side(_SIDES[key])
            return
        self.step = key
        self.step_bar.set_current(key)
        self.show_side(_SIDES[key])
        self.timeline.set_step(key)
        self.preview.set_step(key)
        self.audio_panel.set_step(key)
        self._share_height()
        if key == "image":
            self.show_settings("color")

    def show_settings(self, theme: str) -> None:
        """Ouvre les réglages du clip choisi sur un thème (couleur, vitesse…)."""
        if self.controller.selected_clip() is None:
            return
        self.show_inspector(True)
        self.inspector.show_theme(theme)

    def _share_height(self) -> None:
        """Hauteur de l'aperçu et de la timeline ; un réglage à la souris est gardé."""
        kind = "sound" if self.step == "sound" else "edit"
        total = sum(self._splitter.sizes()[:2]) or 840
        if self.timeline.isHidden() or self._top.isHidden():
            return
        share = self._heights.get(kind, PREVIEW_SHARE[kind])
        self._splitter.setSizes([round(total * share), total - round(total * share)])

    def _splitter_moved(self, *_args) -> None:
        sizes = self._splitter.sizes()[:2]
        if all(sizes):
            self._heights["sound" if self.step == "sound" else "edit"] = sizes[0] / sum(sizes)

    def _fit_header(self) -> None:
        """Étapes au milieu de l'en-tête : libellés si tout tient, icônes sinon."""
        if not hasattr(self, "step_bar"):
            return
        room = self.width() - self._header_left.sizeHint().width() \
            - self._header_right.sizeHint().width() - 60
        self.step_bar.set_compact(room < self.step_bar._full)
