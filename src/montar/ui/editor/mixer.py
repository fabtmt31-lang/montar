# SPDX-License-Identifier: GPL-3.0-or-later
"""Table de mixage : une carte par piste sonore, avec son volume, son bouton muet et un
indicateur de niveau tiré de la forme d'onde des clips joués."""
from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget

from montar.core import keyframes
from montar.core.project import Project, Track
from montar.i18n import _
from montar.media.waveform import PEAKS_PER_SECOND
from montar.ui.editor.controls import SliderRow
from montar.ui.theme import theme
from montar.ui.widgets import ElidedLabel, button, set_icon

SEGMENTS = 20


def track_level(project: Project, track: Track, frame: int,
                peaks_for: Callable[[str], bytes | None]) -> float:
    """Niveau de la piste à l'image `frame` (0 à 1), d'après les crêtes des fichiers."""
    if track.muted:
        return 0.0
    level = 0.0
    for clip in project.clips:
        if clip.track_id != track.id or not clip.start <= frame < clip.end:
            continue
        media = project.find_media(clip.media_id) if clip.media_id else None
        peaks = peaks_for(media.path) if media is not None else None
        if not peaks:
            continue
        local = frame - clip.start
        source = clip.source_in + (clip.duration - 1 - local if clip.reverse else local) \
            * clip.speed
        first = int(source / project.fps * PEAKS_PER_SECOND)
        window = peaks[max(0, first):first + max(1, PEAKS_PER_SECOND // project.fps + 1)]
        if window:
            level = max(level, max(window) / 255 * keyframes.volume_at(clip, local))
    return min(1.0, level * track.volume)


class LevelMeter(QWidget):
    """Barrette de segments, allumés selon le niveau."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(6)
        self.level = 0.0

    def set_level(self, level: float) -> None:
        # montée immédiate, retombée progressive
        level = max(level, self.level * 0.8 if self.level > 0.02 else 0.0)
        if round(level * SEGMENTS) != round(self.level * SEGMENTS):
            self.update()
        self.level = level

    def paintEvent(self, event) -> None:  # noqa: N802
        p = theme().palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        lit = round(self.level * SEGMENTS)
        width = (self.width() - 3 * (SEGMENTS - 1)) / SEGMENTS
        for i in range(SEGMENTS):
            color = p.border if i >= lit else "#E07A2E" if i >= SEGMENTS - 2 else p.forest
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(QRectF(i * (width + 3), 0, width, self.height()), 2, 2)


class Strip(QFrame):
    """Une piste : rôle (voix ou non), nom, volume, muet et niveau."""

    volumeMoved = pyqtSignal(float)
    muteToggled = pyqtSignal(bool)
    voiceToggled = pyqtSignal(bool)

    def __init__(self, track: Track, code: str) -> None:
        super().__init__()
        self.setObjectName("MixerStrip")
        self.kind = track.kind
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.voice = button("", "ghost", "music")
        self.voice.setStyleSheet("padding: 3px;")
        self.voice.setCheckable(True)
        self.voice.setEnabled(track.kind == "audio")
        self.voice.clicked.connect(self.voiceToggled)
        head.addWidget(self.voice)
        self.name = ElidedLabel(f"{_(track.name)} · {code}")
        head.addWidget(self.name)
        self.details = ElidedLabel("", "small")
        head.addWidget(self.details)
        head.addStretch()
        self.mute = button("", "ghost", "volume-2",
                           tooltip=_("Couper ou remettre le son de la piste"))
        self.mute.setCheckable(True)
        self.mute.clicked.connect(self.muteToggled)
        head.addWidget(self.mute)
        layout.addLayout(head)
        self.row = SliderRow(_("Volume"), 0, 200, lambda v: f"{v:.0f} %", default=100)
        self.row.moved.connect(self.volumeMoved)
        layout.addWidget(self.row)
        self.meter = LevelMeter()
        layout.addWidget(self.meter)
        self.setEnabled(not track.locked)

    def show_track(self, track: Track, clips: int, ducked: bool) -> None:
        self.row.set_value(track.volume * 100)
        self.mute.setChecked(track.muted)
        set_icon(self.mute, "volume-x" if track.muted else "volume-2", "ink", 18)
        icon = "film" if self.kind != "audio" else "mic" if track.voice else "music"
        set_icon(self.voice, icon, "forest", 18)
        self.voice.setChecked(track.voice)
        self.voice.setToolTip(
            _("Son des vidéos") if self.kind != "audio" else
            _("Piste de voix : la musique peut baisser dessous. Cliquer pour en faire une "
              "piste ordinaire") if track.voice else
            _("Cliquer pour en faire une piste de voix : la musique pourra baisser dessous"))
        self.details.setText(
            _("baissée sous les voix") if ducked else
            _("1 clip") if clips == 1 else _("{n} clips").format(n=clips))
