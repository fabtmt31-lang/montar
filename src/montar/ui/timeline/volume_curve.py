# SPDX-License-Identifier: GPL-3.0-or-later
"""Courbe de volume sur les clips des pistes audio : une ligne à saisir directement.

Clic sur la ligne : un point ; glisser un point : l'instant et le niveau ; double-clic ou clic
droit dessus : le retirer. Sans point, la ligne est le volume du clip."""
from __future__ import annotations

from PyQt6.QtCore import QPoint, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import QToolTip

from montar.core import keyframes
from montar.core.project import Clip
from montar.i18n import _
from montar.ui.theme import theme

TOP, BOTTOM = 20, 8  # marges : bandeau du nom, bas du clip
MAX_LEVEL = 2.0  # 200 %
REACH = 8  # distance de saisie, en pixels
RADIUS = 5.0


class VolumeCurve:
    """Mélangé à la vue de la timeline."""

    show_curves = False
    _curve: dict | None = None  # glisser en cours : clip, points, indice

    def has_curve(self, clip: Clip) -> bool:
        media = self.controller.project.find_media(clip.media_id) if clip.media_id else None
        return (self.show_curves and media is not None and clip.volume > 0
                and self.controller.timeline.track(clip.track_id).kind == "audio")

    def _points(self, clip: Clip) -> list[list[float]]:
        """Points affichés : (image du clip, niveau de 0 à 2)."""
        if self._curve is not None and self._curve["clip"] == clip.id:
            return self._curve["points"]
        return [[f, v * clip.volume] for f, v in keyframes.volume_points(clip)]

    @staticmethod
    def _level_y(rect: QRectF, level: float) -> float:
        share = max(0.0, min(1.0, level / MAX_LEVEL))
        return rect.bottom() - BOTTOM - share * (rect.height() - TOP - BOTTOM)

    @staticmethod
    def _y_level(rect: QRectF, y: float) -> float:
        share = (rect.bottom() - BOTTOM - y) / max(1.0, rect.height() - TOP - BOTTOM)
        return round(max(0.0, min(1.0, share)) * MAX_LEVEL, 2)

    def paint_curve(self, painter: QPainter, clip: Clip, rect: QRectF) -> None:
        if not self.has_curve(clip):
            return
        p = theme().palette
        points = self._points(clip)
        inside = [(f, v) for f, v in points if 0 <= f <= clip.duration]

        def at(frame: float, level: float) -> QPointF:
            return QPointF(rect.left() + frame * self.ppf, self._level_y(rect, level))

        first = keyframes.value_at(points, 0, clip.volume)
        last = keyframes.value_at(points, clip.duration, clip.volume)
        line = QPolygonF([at(0, first), *(at(f, v) for f, v in inside),
                          at(clip.duration, last)])
        ink = QColor(p.ink)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ink, 1.8))
        painter.drawPolyline(line)
        painter.setBrush(QColor(p.surface))
        for f, v in inside:
            painter.drawEllipse(at(f, v), RADIUS, RADIUS)

    def curve_hit(self, pos: QPoint) -> tuple[Clip, int | None] | None:
        """(clip, indice du point, ou None sur la ligne) sous le pointeur."""
        if not self.show_curves:
            return None
        hit = self.hit_test(pos)
        clip = hit[0] if hit is not None else None
        if clip is None or not self.has_curve(clip) \
                or self.controller.timeline.track(clip.track_id).locked:
            return None
        rect = self.clip_rect(clip)
        points = self._points(clip)
        for i, (f, v) in enumerate(points):
            x, y = rect.left() + f * self.ppf, self._level_y(rect, v)
            if abs(pos.x() - x) <= REACH and abs(pos.y() - y) <= REACH:
                return clip, i
        if hit[1] != "body":  # les bords du clip gardent le rognage
            return None
        level = keyframes.value_at(points, (pos.x() - rect.left()) / self.ppf, clip.volume)
        if abs(pos.y() - self._level_y(rect, level)) <= REACH - 2:
            return clip, None
        return None

    def curve_press(self, pos: QPoint) -> bool:
        found = self.curve_hit(pos)
        if found is None:
            return False
        clip, index = found
        points = [list(p) for p in self._points(clip)]
        if index is None:
            frame = max(0, min(clip.duration, self.x_to_frame(pos.x()) - clip.start))
            level = keyframes.value_at(points, frame, clip.volume)
            points = sorted([*points, [frame, level]], key=lambda p: p[0])
            index = next(i for i, p in enumerate(points) if p[0] == frame)
        self.controller.select(clip.id)
        self._curve = {"clip": clip.id, "points": points, "index": index}
        self.viewport().setCursor(Qt.CursorShape.SizeAllCursor)
        self.viewport().update()
        return True

    def curve_move(self, pos: QPoint) -> bool:
        if self._curve is None:
            return False
        clip = self._find_clip(self._curve["clip"])
        if clip is None:
            self._curve = None
            return True
        points, i = self._curve["points"], self._curve["index"]
        low = points[i - 1][0] + 1 if i else 0
        high = points[i + 1][0] - 1 if i + 1 < len(points) else clip.duration
        frame = self.x_to_frame(pos.x()) - clip.start
        level = self._y_level(self.clip_rect(clip), pos.y())
        if abs(level - 1.0) < 0.05:
            level = 1.0  # s'accroche au niveau d'origine
        points[i] = [max(low, min(high, frame)), level]
        QToolTip.showText(self.viewport().mapToGlobal(pos), f"{level * 100:.0f} %",
                          self.viewport())
        self.viewport().update()
        return True

    def curve_release(self) -> bool:
        if self._curve is None:
            return False
        drag, self._curve = self._curve, None
        self.viewport().unsetCursor()
        clip = self._find_clip(drag["clip"])
        if clip is not None:
            self._store_curve(clip, drag["points"], _("Courbe de volume"))
        self.viewport().update()
        return True

    def curve_remove(self, pos: QPoint) -> bool:
        found = self.curve_hit(pos)
        if found is None or found[1] is None:
            return False
        clip, index = found
        points = [p for i, p in enumerate(self._points(clip)) if i != index]
        self._curve = None
        self._store_curve(clip, points, _("Retirer un point de volume"))
        return True

    def _store_curve(self, clip: Clip, points: list[list[float]], name: str) -> None:
        curve = [[int(f), round(v / clip.volume, 4)] for f, v in points]
        self.controller.edit(name, lambda t: keyframes.set_volume_points(t.clip(clip.id),
                                                                         curve))
