# SPDX-License-Identifier: GPL-3.0-or-later
"""Panneau de l'étape « Finir » : ce que sera la vidéo, ce qui reste à vérifier, puis la
finition et l'export."""
from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from montar.core.project import Project
from montar.core.timecode import seconds_to_short
from montar.i18n import _
from montar.ui.editor.controller import EditorController
from montar.ui.editor.controls import section
from montar.ui.editor.panels import _Panel
from montar.ui.theme import theme
from montar.ui.theme.icons import pixmap
from montar.ui.widgets import button, label


def black_passages(project: Project) -> list[tuple[int, int]]:
    """Passages sans image avant la fin des images, en images du projet ; les blancs de
    moins d'un quart de seconde sont comptés aussi : ce sont des oublis typiques."""
    shown = {t.id for t in project.tracks if t.kind == "video" and not t.hidden}
    clips = sorted((c.start, c.end) for c in project.clips if c.track_id in shown)
    holes, cursor = [], 0
    for start, end in clips:
        if start > cursor:
            holes.append((cursor, start))
        cursor = max(cursor, end)
    return holes


class _Check(QFrame):
    """Une vérification : bonne (✓) ou à revoir, avec le bouton qui y remédie."""

    def __init__(self, text: str, ok: bool, action: str = "", slot=None) -> None:
        super().__init__()
        self.ok = ok
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)
        mark = QLabel()
        p = theme().palette
        mark.setPixmap(pixmap("circle-check" if ok else "triangle-alert",
                              p.forest if ok else "#C46F17", 18))
        layout.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
        self.text = label(text)
        self.text.setWordWrap(True)
        layout.addWidget(self.text, 1)
        self.button = None
        if action:
            self.button = button(action, "secondary")
            self.button.setStyleSheet("padding: 4px 10px;")
            self.button.clicked.connect(lambda: slot())
            layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignTop)


class FinishPanel(_Panel):
    exportRequested = pyqtSignal()
    finitionRequested = pyqtSignal()
    formatRequested = pyqtSignal()
    relinkRequested = pyqtSignal()
    cutTailRequested = pyqtSignal()
    seekRequested = pyqtSignal(int)

    def __init__(self, controller: EditorController) -> None:
        super().__init__(_("Finir"), scroll=True)
        self.controller = controller
        self.length = label("", "h1")
        self.format = label("", "muted")
        row = QHBoxLayout()
        texts = QVBoxLayout()
        texts.setSpacing(0)
        texts.addWidget(self.length)
        texts.addWidget(self.format)
        row.addLayout(texts, 1)
        change = button(_("Format…"), "secondary", tooltip=_("Changer le format du projet"))
        change.clicked.connect(self.formatRequested)
        row.addWidget(change, 0, Qt.AlignmentFlag.AlignVCenter)
        self.body.addLayout(row)
        self.body.addWidget(section(_("À VÉRIFIER")))
        self._box = QWidget()
        self._checks_layout = QVBoxLayout(self._box)
        self._checks_layout.setContentsMargins(0, 0, 0, 0)
        self._checks_layout.setSpacing(6)
        self.body.addWidget(self._box)
        self.checks: list[_Check] = []
        self.body.addWidget(section(_("SORTIE")))
        self.finition_button = button(_("Finition de l'image et du son"), "secondary",
                                      "sparkles",
                                      tooltip=_("Étalonnage et mastering de tout le projet"))
        self.finition_button.clicked.connect(self.finitionRequested)
        self.export_button = button(_("Exporter la vidéo"), "primary", "download",
                                    tooltip=_("Exporter la vidéo (Ctrl+E)"))
        self.export_button.setMinimumHeight(42)
        self.export_button.clicked.connect(self.exportRequested)
        self.body.addWidget(self.finition_button)
        self.body.addWidget(self.export_button)
        self.body.addStretch()
        controller.changed.connect(self._changed)
        theme().changed.connect(self.refresh)
        self.refresh()

    def _changed(self) -> None:
        if self.isVisible():
            self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.refresh()

    def _findings(self) -> list[tuple]:
        project, timeline = self.controller.project, self.controller.timeline
        fps = project.fps
        out: list[tuple] = []
        used = {c.media_id for c in project.clips if c.media_id}
        missing = [m for m in project.media if m.id in used and not m.exists]
        if missing:
            out.append((_("{n} fichier(s) du montage introuvable(s).").format(n=len(missing)),
                        False, _("Relier…"), self.relinkRequested.emit))
        else:
            out.append((_("Tous les fichiers du montage sont là."), True))
        holes = black_passages(project)
        if holes:
            start, end = holes[0]
            text = _("Écran noir à {t}, pendant {d} s.").format(
                t=seconds_to_short(start / fps),
                d=f"{(end - start) / fps:.1f}".replace(".", ","))
            if len(holes) > 1:
                text += " " + _("Autres passages noirs : {n}.").format(n=len(holes) - 1)
            out.append((text, False, _("Aller voir"),
                        lambda: self.seekRequested.emit(start)))
        else:
            out.append((_("Aucun passage noir entre les images."), True))
        end, tail = timeline.sound_tail()
        if tail:
            extra = (max(c.end for c in tail) - end) / fps
            out.append((_("La musique dépasse la dernière image de {t}.").format(
                t=seconds_to_short(extra)), False, _("Couper"), self.cutTailRequested.emit))
        else:
            out.append((_("Le son s'arrête avec l'image."), True))
        muted = [t.name for t in project.tracks if t.muted and timeline.clips_on(t.id)]
        if muted:
            out.append((_("Piste sans son : {names}.").format(
                names=", ".join(_(n) for n in muted)), False))
        return out

    def refresh(self) -> None:
        project = self.controller.project
        frames = self.controller.timeline.length()
        w, h = project.canvas_size
        self.length.setText(seconds_to_short(frames / project.fps))
        self.format.setText(_("{w}×{h} · {fps} i/s").format(w=w, h=h, fps=project.fps))
        self.export_button.setEnabled(frames > 0)
        for check in self.checks:
            self._checks_layout.removeWidget(check)
            check.hide()
            check.deleteLater()
        found = self._findings() if frames else [
            (_("Le montage est vide : ajoutez d'abord des images à la timeline."), False)]
        self.checks = [_Check(*f) for f in found]
        for check in self.checks:
            self._checks_layout.addWidget(check)
