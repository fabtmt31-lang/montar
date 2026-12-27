# SPDX-License-Identifier: GPL-3.0-or-later
"""Accueil : carte « Reprendre » du dernier projet (image, bande des clips, position)."""
from __future__ import annotations

from PyQt6.QtCore import QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from montar.core.recent import RecentEntry
from montar.core.timecode import seconds_to_short
from montar.i18n import _
from montar.ui.theme import theme
from montar.ui.widgets import ElidedLabel, button, label, set_icon

CARD_BG = "#18241E"  # sombre dans les deux thèmes, comme une salle de projection
IMAGE_SHARE = 0.44  # part de la largeur prise par l'image


def _cover(painter: QPainter, pixmap: QPixmap, rect: QRectF) -> None:
    """Image recadrée pour remplir `rect`."""
    if pixmap.isNull() or rect.width() <= 0 or rect.height() <= 0:
        return
    scale = max(rect.width() / pixmap.width(), rect.height() / pixmap.height())
    w, h = rect.width() / scale, rect.height() / scale
    painter.drawPixmap(rect, pixmap, QRectF((pixmap.width() - w) / 2,
                                            (pixmap.height() - h) / 2, w, h))


class ClipStrip(QWidget):
    """Piste vidéo du projet en miniature, avec la position où l'on s'était arrêté."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(54)
        self._clips: list[tuple[float, float, QPixmap]] = []  # début, fin (0 à 1), vignette
        self.position: float | None = None

    def set_clips(self, clips: list[tuple[float, float, QPixmap]],
                  position: float | None) -> None:
        self._clips, self.position = clips, position
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(Qt.PenStyle.NoPen)
        w = self.width()
        for start, end, pixmap in self._clips:
            rect = QRectF(start * w, 5, max(2.0, (end - start) * w - 3), self.height() - 10)
            path = QPainterPath()
            path.addRoundedRect(rect, 5, 5)
            painter.save()
            painter.setClipPath(path)
            painter.fillRect(rect, QColor("#2C6149"))
            _cover(painter, pixmap, rect)
            painter.restore()
        if self.position is not None:
            painter.setBrush(QColor("#FFFFFF"))
            x = min(w - 2.0, max(0.0, self.position * w - 1))
            painter.drawRoundedRect(QRectF(x, 0, 2, self.height()), 1, 1)
        painter.end()


class ResumeCard(QFrame):
    openRequested = pyqtSignal(object)  # Path
    exportRequested = pyqtSignal(object)  # Path

    def __init__(self) -> None:
        super().__init__()
        self.entry: RecentEntry | None = None
        self._image = QPixmap()
        self.setFixedHeight(270)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._layout = QVBoxLayout(self)
        self._layout.setSpacing(4)
        self.title = ElidedLabel("", "h1")
        self.title.setStyleSheet("color: #FFFFFF;")
        self.details = label("")
        self.details.setStyleSheet("color: #B9C8C0;")
        self._layout.addWidget(self.title)
        self._layout.addWidget(self.details)
        self._layout.addStretch()
        self.strip = ClipStrip()
        self._layout.addWidget(self.strip)
        self._layout.addSpacing(14)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.resume_button = button("", "hero", "play")
        self.export_button = button(_("Exporter"), "hero-outline", "download")
        for b, color in ((self.resume_button, "hero_ink"), (self.export_button, "hero_text")):
            b.setMinimumHeight(46)
            set_icon(b, "play" if b is self.resume_button else "download", color, 18)
        self.resume_button.clicked.connect(self._open)
        self.export_button.clicked.connect(
            lambda: self.entry is not None and self.exportRequested.emit(self.entry.path))
        row.addWidget(self.resume_button)
        row.addWidget(self.export_button)
        row.addStretch()
        self._layout.addLayout(row)
        theme().changed.connect(self.update)

    def _open(self) -> None:
        if self.entry is not None:
            self.openRequested.emit(self.entry.path)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
                event.position().toPoint()):
            self._open()

    def set_entry(self, entry: RecentEntry, details: str, thumb_for) -> None:
        """`thumb_for(média)` → chemin de la vignette ou None."""
        self.entry = entry
        self.title.setText(entry.name)
        self.details.setText(details)
        self.setToolTip(str(entry.path))
        cache: dict[str, QPixmap] = {}

        def picture(path: str | None) -> QPixmap:
            if path is None or thumb_for is None:
                return QPixmap()
            if path not in cache:
                found = thumb_for(path)
                cache[path] = QPixmap(str(found)) if found else QPixmap()
            return cache[path]

        frame = QPixmap(entry.still) if entry.still else QPixmap()
        self._image = frame if not frame.isNull() else picture(entry.thumbnail_media)
        # la bande montre le film ; une musique plus longue ne la rétrécit pas
        length = max(1e-6, entry.clips[-1][1] if entry.clips else entry.duration)
        self.strip.set_clips([(a / length, b / length, picture(path))
                              for a, b, path in entry.clips],
                             entry.position / length if entry.duration else None)
        self.strip.setVisible(bool(entry.clips))
        self.resume_button.setText(
            _("Reprendre à {t}").format(t=seconds_to_short(entry.position))
            if entry.position >= 1 else _("Ouvrir"))
        self.export_button.setVisible(entry.duration > 0)
        self._place()
        self.update()

    def _image_width(self) -> int:
        return round(min(self.width() * IMAGE_SHARE, self.height() * 2.3))

    def _place(self) -> None:
        self._layout.setContentsMargins(self._image_width() + 28, 24, 28, 26)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(560, 270)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 16, 16)
        painter.setClipPath(path)
        painter.fillRect(self.rect(), QColor(CARD_BG))
        area = QRectF(0, 0, self._image_width(), self.height())
        painter.fillRect(area, QColor("#22342B"))
        if self._image.isNull():
            from montar.ui.theme.icons import pixmap

            icon = pixmap("film", "#5E8F74", 48)
            painter.drawPixmap(int(area.center().x() - 24), int(area.center().y() - 24), icon)
        else:
            _cover(painter, self._image, area)
        painter.end()
