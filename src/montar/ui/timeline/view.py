# SPDX-License-Identifier: GPL-3.0-or-later
"""Timeline multipiste (maquette 02) : règle, pistes, clips, tête de lecture.

Interactions : clic sur la règle = déplacer la tête de lecture ; glisser un clip = le
déplacer (y compris vers une autre piste compatible) ; glisser un bord = rogner ;
Ctrl + molette = zoom ; dépôt d'un média depuis le panneau Médias = nouveau clip.
"""
from __future__ import annotations

import copy
import html
from collections.abc import Callable
from dataclasses import dataclass

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QHBoxLayout,
    QInputDialog,
    QMenu,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from montar.core import keyframes
from montar.core.project import Clip, Marker, MediaItem, Track
from montar.core.timecode import seconds_to_short
from montar.i18n import _
from montar.media.waveform import PEAKS_PER_SECOND
from montar.ui.editor.controller import EditorController
from montar.ui.editor.media_panel import MEDIA_MIME
from montar.ui.editor.panels import TRANSITION_MIME
from montar.ui.theme import theme
from montar.ui.theme.icons import pixmap as icon_pixmap
from montar.ui.theme.manager import ui_font
from montar.ui.theme.tokens import FONT_MONO
from montar.ui.timeline.volume_curve import VolumeCurve
from montar.ui.widgets import button, label

HEADER_W = 176
RULER_H = 28
# hauteur des pistes selon l'étape de montage : le son a besoin de voir ses formes d'onde
ROW_H = {"edit": {"video": 64, "audio": 48, "text": 34},
         "sound": {"video": 46, "audio": 84, "text": 30}}
BAND_H = 18  # bandeau du nom au-dessus des vignettes
EDGE_PX = 6  # zone de saisie des bords d'un clip
SNAP_PX = 8
INSERT_PX = 6  # près de la limite entre deux pistes : insertion d'une nouvelle piste
MIN_PPS, MAX_PPS = 2.0, 400.0  # zoom : pixels par seconde
_TICK_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600)  # secondes


@dataclass
class _Row:
    track: Track
    label: str
    top: int  # coordonnée dans le contenu (sans défilement)
    height: int


@dataclass
class _Drag:
    mode: str  # playhead | move | start | end | range | track | marker | box
    clip_id: str | None = None
    press: QPoint | None = None
    offset: int = 0  # écart entre le début du clip et l'image saisie
    track_id: str | None = None
    start: int = 0
    duration: int = 0
    moved: bool = False
    insert_at: int | None = None  # nouvelle piste à cette position (déplacement)
    group: tuple[str, ...] = ()  # autres clips sélectionnés, déplacés avec celui-ci
    base: tuple[str, ...] = ()  # sélection de départ (rectangle avec Ctrl : on y ajoute)
    current: QPoint | None = None  # coin courant du rectangle de sélection
    copy: bool = False  # Alt enfoncé : on dépose une copie, l'original reste en place
    insert: bool = False  # lâché sur un autre clip : inséré, les suivants se décalent


LINK_GOLD = "#D4A23A"  # trait des clips liés, lisible sur les deux thèmes


def set_icon_action(action, name: str) -> None:
    action.setIcon(theme().icon(name, theme().palette.forest))


class EmptyTimeline(QWidget):
    """Timeline vide : ce qu'on peut y déposer, et les deux façons de commencer."""

    importRequested = pyqtSignal()
    recordRequested = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(4)
        layout.addStretch()
        self.title = label("", "h3")
        self.hint = label("", "small")
        for text in (self.title, self.hint):
            text.setAlignment(Qt.AlignmentFlag.AlignCenter)
            text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            layout.addWidget(text)
        layout.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch()
        self.import_button = button(_("Importer des fichiers"), "tonal", "folder-open")
        self.import_button.clicked.connect(self.importRequested)
        self.record_button = button(_("Filmer l'écran"), "secondary", "circle-dot")
        self.record_button.clicked.connect(self.recordRequested)
        row.addWidget(self.import_button)
        row.addWidget(self.record_button)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()

    def set_has_media(self, on: bool) -> None:
        if on:
            self.title.setText(_("Glissez vos médias ici"))
            self.hint.setText(_("ou double-cliquez sur un média du panneau de gauche"))
        else:
            self.title.setText(_("Déposez vos vidéos ici"))
            self.hint.setText(_("vidéos, photos et sons, depuis votre explorateur de fichiers"))
        self.import_button.setVisible(not on)
        self.record_button.setVisible(not on)

    def paintEvent(self, event) -> None:  # noqa: N802
        """Cadre pointillé autour de la zone de dépôt."""
        p = theme().palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(p.sage), 1.5, Qt.PenStyle.DashLine))
        painter.setBrush(QColor(p.field))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(12, 10, -12, -10), 12, 12)
        painter.end()


class TimelineView(VolumeCurve, QAbstractScrollArea):
    seekRequested = pyqtSignal(int)
    zoomChanged = pyqtSignal(float)
    rangeChanged = pyqtSignal()
    applyRequested = pyqtSignal(str)  # clip : « Appliquer un effet ou un module… »
    clipActivated = pyqtSignal(str)  # double-clic sur un clip : ouvrir ses réglages
    filesDropped = pyqtSignal(list)  # fichiers déposés depuis l'explorateur (chemins)

    def __init__(self, controller: EditorController,
                 thumbnail_for: Callable[[str], str | None],
                 peaks_for: Callable[[str], bytes | None]) -> None:
        super().__init__()
        self.controller = controller
        self._thumbnail_for = thumbnail_for
        self._peaks_for = peaks_for
        self._thumb_cache: dict[tuple[str, int], QPixmap] = {}
        self._peak_max: dict[tuple[str, int], int] = {}  # forme d'onde → crête maximale
        self._rows: list[_Row] | None = None  # pistes, calculées une fois par dessin
        self.pps = 40.0
        self.step = "edit"  # étape de montage : hauteur des pistes
        self.playhead = 0
        self.snap = True
        self._drag: _Drag | None = None
        self._hover_clip: str | None = None  # clip dont l'info-bulle est montrée
        # espace vide choisi d'un clic (piste, début, fin) : Suppr ou double-clic le referme
        self.selected_gap: tuple[str, int, int] | None = None
        self._fitted = False  # zoom « tout voir » fait à la première mise en page
        # dépôt de médias : piste, début, durée, type, insertion (les suivants se décalent)
        self._drop: tuple[str | None, int, int, str, bool] | None = None
        self._junction: tuple[Clip, Clip] | None = None  # jonction visée par une transition
        # Plage marquée avec I / O sur un clip : (clip, début, fin) en images de timeline
        self.selection_range: tuple[str, int, int] | None = None
        self.range_tool = False  # glisser sur un clip sélectionne une plage (comme Maj)
        self.video_waveforms = True  # forme d'onde sous les vignettes des clips vidéo
        # Fourni par la page de montage (modules) : badges d'un clip
        self.badge_provider: Callable[[Clip], list[str]] = lambda clip: []
        self._hover_header: tuple[str, str] | None = None
        self._hover_row: str | None = None  # piste dont l'en-tête est survolé
        self.setAcceptDrops(True)
        self.viewport().setMouseTracking(True)
        self.setMinimumHeight(RULER_H + 2 * ROW_H["edit"]["audio"] + 20)
        self.setFrameShape(QAbstractScrollArea.Shape.NoFrame)
        self.horizontalScrollBar().setSingleStep(20)
        self.verticalScrollBar().setSingleStep(20)
        self.empty = EmptyTimeline(self.viewport())
        controller.changed.connect(self.refresh)
        controller.selectionChanged.connect(lambda _id: self.viewport().update())
        theme().changed.connect(self.viewport().update)
        self.refresh()

    # --- géométrie --------------------------------------------------------------

    @property
    def fps(self) -> int:
        return self.controller.project.fps

    @property
    def ppf(self) -> float:
        return self.pps / self.fps

    def frame_to_x(self, frame: float) -> float:
        return HEADER_W + frame * self.ppf - self.horizontalScrollBar().value()

    def x_to_frame(self, x: float) -> int:
        return max(0, round((x - HEADER_W + self.horizontalScrollBar().value()) / self.ppf))

    def rows(self) -> list[_Row]:
        if self._rows is not None:  # pendant un dessin : déjà calculées
            return self._rows
        labels = self.controller.timeline.track_labels()
        rows, top = [], RULER_H
        for t in self.controller.project.tracks:
            h = ROW_H.get(self.step, ROW_H["edit"]).get(t.kind, 48)
            rows.append(_Row(t, labels.get(t.id, ""), top, h))
            top += h
        return rows

    def _row_rect(self, row: _Row) -> QRect:
        return QRect(0, row.top - self.verticalScrollBar().value(), self.viewport().width(),
                     row.height)

    def row_at(self, y: int) -> _Row | None:
        for row in self.rows():
            r = self._row_rect(row)
            if r.top() <= y < r.bottom() + 1:
                return row
        return None

    def clip_rect(self, clip: Clip, start: int | None = None, duration: int | None = None,
                  track_id: str | None = None) -> QRectF | None:
        tid = track_id or clip.track_id
        row = next((r for r in self.rows() if r.track.id == tid), None)
        if row is None:
            return None
        s = clip.start if start is None else start
        d = clip.duration if duration is None else duration
        r = self._row_rect(row)
        return QRectF(self.frame_to_x(s), r.top() + 4, d * self.ppf, r.height() - 8)

    def _content_width(self) -> int:
        length = self.controller.timeline.length()
        visible = (self.viewport().width() - HEADER_W) / self.ppf
        return int((max(length, visible * 0.9) + 10 * self.fps) * self.ppf)

    def _content_height(self) -> int:
        return sum(r.height for r in self.rows()) + RULER_H + 24

    def refresh(self) -> None:
        self._update_scrollbars()
        self._place_empty()
        self.viewport().update()

    def _place_empty(self) -> None:
        """Invitation au milieu des pistes tant que rien n'est monté."""
        project = self.controller.project
        shown = not project.clips and self._drop is None
        self.empty.setVisible(shown)
        if shown:
            self.empty.set_has_media(bool(project.visible_media()))
            self.empty.setGeometry(HEADER_W, RULER_H, max(0, self.viewport().width() - HEADER_W),
                                   max(0, self.viewport().height() - RULER_H))

    def set_step(self, step: str) -> None:
        """Étape de montage : le son agrandit les pistes audio."""
        if step != self.step:
            self.step = step
            self.refresh()

    def _update_scrollbars(self) -> None:
        h = self.horizontalScrollBar()
        page = max(1, self.viewport().width() - HEADER_W)
        h.setRange(0, max(0, self._content_width() - page))
        h.setPageStep(page)
        v = self.verticalScrollBar()
        vpage = max(1, self.viewport().height())
        v.setRange(0, max(0, self._content_height() - vpage))
        v.setPageStep(vpage)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not self._fitted and self.viewport().width() > HEADER_W + 200:
            # ouverture d'un projet : tout le montage d'un coup d'œil
            self._fitted = True
            if self.controller.project.clips:
                self.zoom_to_fit()
        self._update_scrollbars()
        self._place_empty()

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        self.viewport().update()

    # --- zoom et tête de lecture ----------------------------------------------------

    def set_zoom(self, pps: float, anchor_x: float | None = None) -> None:
        pps = max(MIN_PPS, min(MAX_PPS, pps))
        if abs(pps - self.pps) < 1e-6:
            return
        if anchor_x is None:
            anchor_x = self.frame_to_x(self.playhead)
            if not HEADER_W <= anchor_x <= self.viewport().width():
                anchor_x = HEADER_W
        anchor_frame = (anchor_x - HEADER_W + self.horizontalScrollBar().value()) / self.ppf
        self.pps = pps
        self._update_scrollbars()
        self.horizontalScrollBar().setValue(int(anchor_frame * self.ppf - (anchor_x - HEADER_W)))
        self.viewport().update()
        self.zoomChanged.emit(pps)

    def zoom_to_fit(self) -> None:
        length = max(self.controller.timeline.length(), self.fps)
        available = max(100, self.viewport().width() - HEADER_W - 40)
        self.set_zoom(available / (length / self.fps))
        self.horizontalScrollBar().setValue(0)

    def set_playhead(self, frame: int, follow: bool = False) -> None:
        self.playhead = max(0, frame)
        if follow:
            x = self.frame_to_x(self.playhead)
            right = self.viewport().width() - 40
            if x > right or x < HEADER_W:
                self.horizontalScrollBar().setValue(
                    int(self.playhead * self.ppf - (self.viewport().width() - HEADER_W) * 0.1))
        self.viewport().update()

    # --- aimantation --------------------------------------------------------------

    def _snap_points(self, ignore: str | None) -> list[int]:
        points = {0, self.playhead}
        for c in self.controller.project.clips:
            if c.id != ignore:
                points.update((c.start, c.end))
        points.update(m.frame for m in self.controller.project.markers if m.id != ignore)
        return sorted(points)

    def _snap(self, frame: int, ignore: str | None, extra: tuple[int, ...] = ()) -> int:
        """Rapproche `frame` (et les décalages `extra`) du point d'aimantation le plus proche."""
        if not self.snap:
            return frame
        best, best_dist = frame, SNAP_PX / self.ppf
        for point in self._snap_points(ignore):
            for off in (0, *extra):
                dist = abs(point - (frame + off))
                if dist < best_dist:
                    best, best_dist = point - off, dist
        return best

    # --- dessin -----------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        p = theme().palette
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.viewport().width(), self.viewport().height()
        painter.fillRect(0, 0, w, h, QColor(p.surface))
        rows = self.rows()
        self._rows = rows  # chaque clip les demande : calculées une seule fois
        try:
            self._paint_all(painter, rows, w, h)
        finally:
            self._rows = None
            painter.end()

    def _paint_all(self, painter: QPainter, rows: list[_Row], w: int, h: int) -> None:
        p = theme().palette

        painter.save()
        painter.setClipRect(QRect(HEADER_W, RULER_H, w - HEADER_W, h - RULER_H))
        for row in rows:
            r = self._row_rect(row)
            painter.fillRect(QRect(HEADER_W, r.bottom(), w, 1), QColor(p.border))
        dragged = self._drag.clip_id if self._drag and self._drag.mode in (
            "move", "start", "end") and self._drag.moved else None
        hidden = {dragged, *self._drag.group} if dragged and not (
            self._drag.copy and self._drag.mode == "move") else set()
        for clip in sorted(self.controller.project.clips, key=lambda c: c.start):
            if clip.id in hidden:
                continue
            rect = self.clip_rect(clip)
            if rect is not None and rect.right() >= HEADER_W and rect.left() <= w:
                self._paint_clip(painter, clip, rect, self.controller.is_selected(clip.id))
        self._paint_links(painter, hidden)
        for transition in self.controller.project.transitions:
            self._paint_transition(painter, transition)
        hatch = QColor(p.ink)
        hatch.setAlpha(40)
        for row in rows:
            if row.track.locked:
                painter.fillRect(QRect(HEADER_W, self._row_rect(row).top(), w - HEADER_W,
                                       self._row_rect(row).height()),
                                 QBrush(hatch, Qt.BrushStyle.BDiagPattern))
        self._paint_range(painter)
        self._paint_gap(painter)
        if dragged:
            d = self._drag
            clip = self._find_clip(dragged)
            if clip is not None and d.insert_at is not None:
                y = self._boundary_y(rows, d.insert_at)
                self._paint_insert_line(painter, y, HEADER_W, w)
                rect = QRectF(self.frame_to_x(d.start), y - 20, d.duration * self.ppf, 40)
                self._paint_clip(painter, clip, rect, True, ghost=True)
            elif clip is not None:
                rect = self.clip_rect(clip, d.start, d.duration, d.track_id)
                if rect is not None:
                    self._paint_clip(painter, clip, rect, True, ghost=True)
                    if d.insert:  # point d'insertion : les clips suivants vont se décaler
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor(p.forest))
                        painter.drawRoundedRect(QRectF(rect.left() - 2, rect.top() - 6, 4,
                                                       rect.height() + 12), 2, 2)
                for other in filter(None, map(self._find_clip, d.group)):
                    rect = self.clip_rect(other, other.start + d.start - clip.start)
                    if rect is not None:
                        self._paint_clip(painter, other, rect, True, ghost=True)
        if self._drag is not None and self._drag.mode == "box" and self._drag.moved:
            band = QRect(self._drag.press, self._drag.current).normalized()
            fill = QColor(p.forest)
            fill.setAlpha(36)
            painter.setPen(QPen(QColor(p.forest), 1, Qt.PenStyle.DashLine))
            painter.setBrush(fill)
            painter.drawRect(band)
        if self._junction is not None:
            self._paint_junction(painter, self._junction)
        if self._drop is not None:
            track_id, start, duration, kind, insert = self._drop
            self._paint_drop(painter, track_id, start, duration, kind, rows, insert)
        painter.restore()

        self._paint_ruler(painter, w)
        self._paint_markers(painter, h)
        self._paint_headers(painter, rows, h)
        if self._drag is not None and self._drag.mode == "track" and \
                self._drag.insert_at is not None:
            self._paint_insert_line(painter, self._boundary_y(rows, self._drag.insert_at), 0, w)
        self._paint_playhead(painter, h)

    def _boundary_y(self, rows: list[_Row], index: int) -> int:
        """Ordonnée (écran) de la limite au-dessus de la piste n° `index`."""
        if not rows:
            return RULER_H
        if index < len(rows):
            return self._row_rect(rows[index]).top()
        return self._row_rect(rows[-1]).bottom() + 1

    def _paint_insert_line(self, painter: QPainter, y: int, left: int, right: int) -> None:
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme().palette.forest))
        painter.drawRoundedRect(QRectF(left + 2, y - 2, right - left - 4, 4), 2, 2)
        painter.restore()

    def _clip_color(self, clip: Clip, media: MediaItem | None) -> str:
        p = theme().palette
        if clip.is_text:
            return p.water
        track = next((t for t in self.controller.project.tracks if t.id == clip.track_id), None)
        if track is not None and track.kind == "audio":
            first = self.controller.timeline.first_track("audio")
            return p.pistachio if first is not None and first.id == track.id else p.voiceover
        return p.mint

    def gap_at(self, pos: QPoint) -> tuple[str, int, int] | None:
        """Espace vide (suivi d'un clip) sous le pointeur : (piste, début, fin)."""
        if pos.x() < HEADER_W or pos.y() < RULER_H:
            return None
        row = self.row_at(pos.y())
        if row is None or row.track.locked:
            return None
        gap = self.controller.timeline.gap_at(row.track.id, self.x_to_frame(pos.x()))
        return (row.track.id, *gap) if gap is not None else None

    def close_gap(self, track_id: str, frame: int) -> None:
        self.selected_gap = None
        self.controller.edit(_("Refermer le vide"), lambda t: t.close_gap(track_id, frame))
        self.viewport().update()

    def close_all_gaps(self, track_id: str) -> None:
        self.selected_gap = None
        self.controller.edit(_("Refermer tous les vides"),
                             lambda t: t.close_all_gaps(track_id))
        self.viewport().update()

    def _paint_gap(self, painter: QPainter) -> None:
        gap = self.selected_gap
        if gap is None:
            return
        track_id, start, end = gap
        row = next((r for r in self.rows() if r.track.id == track_id), None)
        if row is None or self.controller.timeline.gap_at(track_id, start) != (start, end):
            self.selected_gap = None  # le montage a changé : plus de vide à cet endroit
            return
        p = theme().palette
        r = self._row_rect(row)
        rect = QRectF(self.frame_to_x(start), r.top() + 4, (end - start) * self.ppf,
                      r.height() - 8)
        fill = QColor(p.forest)
        fill.setAlpha(28)
        painter.setBrush(QBrush(fill))
        painter.setPen(QPen(QColor(p.forest), 1.5, Qt.PenStyle.DashLine))
        painter.drawRoundedRect(rect, 8, 8)
        if rect.width() > 70:
            f = ui_font()
            f.setPixelSize(11)
            painter.setFont(f)
            painter.setPen(QColor(p.forest))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter,
                             _("Suppr : refermer") if rect.width() < 150
                             else _("Suppr ou double-clic : refermer le vide"))

    def _paint_links(self, painter: QPainter, hidden: set) -> None:
        """Trait doré entre les clips liés (écran et webcam d'un enregistrement), à leur
        bord gauche commun : on voit qu'ils bougent ensemble."""
        groups: dict[str, list[QRectF]] = {}
        for clip in self.controller.project.clips:
            if clip.group and clip.id not in hidden:
                rect = self.clip_rect(clip)
                if rect is not None:
                    groups.setdefault(clip.group, []).append(rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gold = QColor(LINK_GOLD)
        for rects in groups.values():
            if len(rects) < 2:
                continue
            rects.sort(key=lambda r: r.top())
            x = max(r.left() for r in rects) + 7
            painter.setPen(QPen(gold, 2))
            for upper, lower in zip(rects, rects[1:], strict=False):
                painter.drawLine(QPointF(x, upper.bottom() - 4), QPointF(x, lower.top() + 4))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(gold)
            for r in rects:
                painter.drawEllipse(QPointF(x, r.bottom() - 4 if r is rects[0]
                                            else r.top() + 4), 3, 3)
        painter.restore()

    def clip_tooltip(self, clip: Clip) -> str:
        """Nom, durée et piste du clip survolé."""
        media = self.controller.project.find_media(clip.media_id)
        if clip.is_text:
            name = clip.text.content.replace("\n", " ")[:40] or _("Texte")
        else:
            name = media.name if media is not None else _("Clip")
        track = self.controller.timeline.track_labels().get(clip.track_id, "")
        lines = [f"<b>{html.escape(name)}</b>",
                 f"{seconds_to_short(clip.duration / self.fps)} · {track}"]
        if clip.speed != 1.0:
            lines[1] += f" · ×{clip.speed:g}"
        if clip.group:
            lines.append(_("Lié à la webcam de l'enregistrement"))
        return "<br>".join(lines)

    def _paint_clip(self, painter: QPainter, clip: Clip, rect: QRectF, selected: bool,
                    ghost: bool = False) -> None:
        p = theme().palette
        media = self.controller.project.find_media(clip.media_id)
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        painter.save()
        if ghost:
            painter.setOpacity(0.85)
        painter.fillPath(path, QColor(self._clip_color(clip, media)))
        painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
        on_audio_track = self.controller.timeline.track(clip.track_id).kind == "audio"
        # le nom suit la partie visible d'un long clip
        text_x = max(rect.left(), HEADER_W) + 10
        pictures = media is not None and media.kind in ("video", "image") and not on_audio_track
        if pictures:
            self._paint_thumbnails(painter, media, rect)
        if media is not None and media.has_audio and media.kind in ("audio", "video") \
                and clip.volume > 0 \
                and (on_audio_track or media.kind == "audio" or self.video_waveforms):
            self._paint_waveform(painter, clip, media, rect, on_audio_track)
        f = ui_font()
        f.setPixelSize(12)
        f.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f)
        painter.setPen(QColor(p.ink))
        fm = QFontMetrics(f)
        badges = self._badges(clip, media)
        right = min(rect.right(), self.viewport().width())
        available = int(right - text_x - 8 - (0 if pictures else 30 * len(badges)))
        if clip.is_text:
            name = clip.text.content.replace("\n", " ") or _("Texte")
            painter.drawPixmap(int(text_x), int(rect.center().y() - 8),
                               icon_pixmap("type", p.forest, 16))
            text_x += 22
            available -= 22
        else:
            name = media.name if media is not None else ""
        if available > 20:
            name = fm.elidedText(name, Qt.TextElideMode.ElideRight, available)
            top_label = pictures or on_audio_track or (media is not None
                                                       and media.kind == "audio")
            ty = rect.top() + (13 if top_label else rect.height() / 2 + 4)
            painter.drawText(int(text_x), int(ty), name)
        # badges à droite de la partie visible du clip (un long clip déborde de l'écran)
        x = min(rect.right(), self.viewport().width()) - 6
        for badge in badges:
            x = self._paint_badge(painter, badge, x,
                                  rect.top() + (BAND_H + 3 if pictures else 5))
        self._paint_fades(painter, clip, rect)
        self._paint_keys(painter, clip, rect)
        self.paint_curve(painter, clip, rect)
        if media is not None and not media.exists:
            icon = icon_pixmap("triangle-alert", "#B4452F", 16)
            painter.drawPixmap(int(rect.left()) + 6, int(rect.top()) + 4, icon)
        painter.restore()
        pen = QPen(QColor(p.forest if selected else p.sage))
        pen.setWidthF(2.0 if selected else 1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        if selected and rect.width() > 24:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(p.forest))
            cy = rect.center().y()
            for x in (rect.left() + 3, rect.right() - 6):
                painter.drawRoundedRect(QRectF(x, cy - 9, 3, 18), 1.5, 1.5)

    def _paint_keys(self, painter: QPainter, clip: Clip, rect: QRectF) -> None:
        """Losanges des images clés, en bas du clip."""
        frames = keyframes.key_frames(clip)
        if not frames:
            return
        step = rect.width() / max(1, clip.duration)
        y = rect.bottom() - 8
        painter.setPen(QPen(QColor("#FFFFFF"), 1))
        painter.setBrush(QColor(theme().palette.forest))
        for f in frames:
            if 0 <= f < clip.duration:
                x = rect.left() + (f + 0.5) * step
                painter.drawPolygon(QPolygonF([QPointF(x, y - 5), QPointF(x + 5, y),
                                               QPointF(x, y + 5), QPointF(x - 5, y)]))

    def _badges(self, clip: Clip, media: MediaItem | None) -> list[str]:
        badges = list(self.badge_provider(clip))
        if clip.speed != 1.0 and not badges:
            badges.append(f"×{clip.speed:g}")
        if media is not None and media.has_audio and clip.volume == 0:
            badges.append("mute")
        if clip.preset or not clip.color.is_identity() or not clip.effects.is_identity():
            badges.append("fx")
        if clip.group:  # écran et webcam d'un enregistrement
            badges.append("link")
        return badges

    def _paint_badge(self, painter: QPainter, badge: str, right: float, top: float) -> float:
        f = QFont(FONT_MONO)
        f.setPixelSize(10)
        f.setWeight(QFont.Weight.Bold)
        painter.setFont(f)
        if badge in ("mute", "fx", "link"):
            width = 20.0
        else:
            width = QFontMetrics(f).horizontalAdvance(badge) + 10.0
        rect = QRectF(right - width, top, width, 16)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#17261E"))
        painter.drawRoundedRect(rect, 4, 4)
        if badge == "mute":
            painter.drawPixmap(int(rect.left()) + 3, int(rect.top()) + 1,
                               icon_pixmap("volume-x", "#FFFFFF", 14))
        elif badge in ("fx", "link"):
            painter.drawPixmap(int(rect.left()) + 3, int(rect.top()) + 1,
                               icon_pixmap("sparkles" if badge == "fx" else "link",
                                           "#FFFFFF", 14))
        else:
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, badge)
        return rect.left() - 4

    # --- plage I / O -------------------------------------------------------------------

    def _range_clip(self) -> Clip | None:
        """Clip visé par les touches I / O : le clip sélectionné, s'il est sous la tête."""
        clip = self.controller.selected_clip()
        if clip is not None and clip.start <= self.playhead <= clip.end:
            return clip
        return None

    def mark_in(self) -> None:
        clip = self._range_clip()
        if clip is None:
            return
        current = self.selection_range
        end = current[2] if current and current[0] == clip.id else clip.end
        start = min(self.playhead, end - 1)
        self.selection_range = (clip.id, max(clip.start, start), end)
        self.rangeChanged.emit()
        self.viewport().update()

    def mark_out(self) -> None:
        clip = self._range_clip()
        if clip is None:
            return
        current = self.selection_range
        start = current[1] if current and current[0] == clip.id else clip.start
        end = max(self.playhead, start + 1)
        self.selection_range = (clip.id, start, min(clip.end, end))
        self.rangeChanged.emit()
        self.viewport().update()

    def clear_range(self) -> None:
        if self.selection_range is not None:
            self.selection_range = None
            self.rangeChanged.emit()
        self.viewport().update()

    def valid_range(self) -> tuple[Clip, int, int] | None:
        """Plage sélectionnée, si son clip existe encore et la contient."""
        if self.selection_range is None:
            return None
        clip_id, start, end = self.selection_range
        clip = self._find_clip(clip_id)
        if clip is None or not (clip.start <= start < end <= clip.end):
            return None
        return clip, start, end

    def isolate_range(self) -> None:
        """Coupe le clip aux bornes de la plage et sélectionne la partie du milieu."""
        found = self.valid_range()
        if found is None:
            return
        clip, start, end = found
        clip_id = clip.id
        middle = self.controller.edit(_("Isoler la sélection"),
                                      lambda t: t.isolate(clip_id, start, end))
        if middle is not None:
            self.clear_range()
            self.controller.select(middle.id)

    def _paint_range(self, painter: QPainter) -> None:
        if self.selection_range is None:
            return
        clip_id, start, end = self.selection_range
        clip = self._find_clip(clip_id)
        if clip is None or not (clip.start <= start < end <= clip.end):
            self.selection_range = None
            return
        rect = self.clip_rect(clip, start, end - start)
        if rect is None:
            return
        p = theme().palette
        fill = QColor(p.forest)
        fill.setAlphaF(0.28)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRect(rect)
        painter.setBrush(QColor(p.forest))
        for x in (rect.left(), rect.right() - 3):
            painter.drawRect(QRectF(x, rect.top() - 3, 3, rect.height() + 6))

    def _paint_fades(self, painter: QPainter, clip: Clip, rect: QRectF) -> None:
        """Rampes de fondu en haut du clip."""
        color = QColor("#17261E")
        color.setAlphaF(0.35)
        painter.setPen(QPen(color, 1.5))
        for frames, left in ((clip.fade_in, True), (clip.fade_out, False)):
            if frames <= 0:
                continue
            width = min(rect.width() / 2, frames * self.ppf)
            if left:
                painter.drawLine(int(rect.left()), int(rect.bottom()) - 2,
                                 int(rect.left() + width), int(rect.top()) + 2)
            else:
                painter.drawLine(int(rect.right() - width), int(rect.top()) + 2,
                                 int(rect.right()), int(rect.bottom()) - 2)

    def transition_rect(self, transition) -> QRectF | None:
        right = self._find_clip(transition.right_id)
        if right is None:
            return None
        row = next((r for r in self.rows() if r.track.id == transition.track_id), None)
        if row is None:
            return None
        r = self._row_rect(row)
        x0 = self.frame_to_x(right.start)
        width = max(24.0, transition.duration * self.ppf)
        cx = x0 + transition.duration * self.ppf / 2
        return QRectF(cx - width / 2, r.center().y() - 12, width, 24)

    def _paint_transition(self, painter: QPainter, transition) -> None:
        from montar.ui.labels import TRANSITIONS

        rect = self.transition_rect(transition)
        if rect is None:
            return
        p = theme().palette
        selected = self.controller.selected_transition == transition.id
        painter.setPen(QPen(QColor(p.forest), 2 if selected else 1))
        painter.setBrush(QColor(p.surface))
        painter.drawRoundedRect(rect, 8, 8)
        icon = TRANSITIONS.get(transition.kind, ("", "blend"))[1]
        painter.drawPixmap(int(rect.center().x()) - 8, int(rect.center().y()) - 8,
                           icon_pixmap(icon, p.forest, 16))

    def transition_at(self, pos: QPoint):
        for t in self.controller.project.transitions:
            rect = self.transition_rect(t)
            if rect is not None and rect.contains(pos.x(), pos.y()):
                return t
        return None

    def _thumbnail(self, media: MediaItem, height: int) -> QPixmap | None:
        key = (media.path, height)
        if key not in self._thumb_cache:
            path = self._thumbnail_for(media.path)
            if not path:
                return None
            pm = QPixmap(path)
            if pm.isNull():
                return None
            self._thumb_cache[key] = pm.scaledToHeight(
                height * 2, Qt.TransformationMode.SmoothTransformation)
        return self._thumb_cache[key]

    def _paint_thumbnails(self, painter: QPainter, media: MediaItem, rect: QRectF) -> None:
        """Vignettes sur toute la longueur du clip, sous le bandeau du nom."""
        rect = rect.adjusted(0, BAND_H, 0, 0)
        pm = self._thumbnail(media, int(rect.height()))
        if pm is None or rect.height() < 8:
            return
        tw = max(4.0, pm.width() / 2)
        # seules les vignettes visibles d'un long clip sont dessinées
        x = rect.left() + max(0, int((HEADER_W - rect.left()) // tw)) * tw
        right = min(rect.right(), self.viewport().width())
        while x < right:
            painter.drawPixmap(QRectF(x, rect.top(), tw, rect.height()), pm, QRectF(pm.rect()))
            x += tw

    def _paint_waveform(self, painter: QPainter, clip: Clip, media: MediaItem,
                        rect: QRectF, full: bool = False) -> None:
        peaks = self._peaks_for(media.path)
        if not peaks:
            return
        p = theme().palette
        color = QColor(p.forest)
        color.setAlphaF(0.55)
        painter.setPen(QPen(color, 1))
        if media.kind == "audio" or full:
            mid, amp = rect.center().y() + 5, rect.height() / 2 - 8
        else:  # bande sous les vignettes, sur un fond qui la détache de l'image
            mid, amp = rect.bottom() - 8, 6
            band = QColor(p.mint)
            band.setAlpha(205)
            painter.fillRect(QRectF(rect.left(), rect.bottom() - 15, rect.width(), 15), band)
        visible_left = max(rect.left(), HEADER_W)
        visible_right = min(rect.right(), self.viewport().width())
        key = (media.path, len(peaks))
        peak_scale = self._peak_max.get(key)
        if peak_scale is None:  # 360 000 valeurs pour une heure : calculé une fois
            if len(self._peak_max) > 512:
                self._peak_max.clear()
            peak_scale = self._peak_max[key] = max(1, max(peaks))
        x = visible_left
        while x < visible_right:
            frame = clip.source_in + (x - rect.left()) / self.ppf * clip.speed
            index = int(frame / self.fps * PEAKS_PER_SECOND)
            if 0 <= index < len(peaks):
                span = max(1, int(PEAKS_PER_SECOND / self.pps * 2 * clip.speed))
                value = max(peaks[index:index + span]) / peak_scale
                dy = max(0.5, value * amp)
                painter.drawLine(int(x), int(mid - dy), int(x), int(mid + dy))
            x += 2

    def _paint_drop(self, painter: QPainter, track_id: str | None, start: int, duration: int,
                    kind: str, rows: list[_Row], insert: bool = False) -> None:
        p = theme().palette
        if track_id is None:  # nouvelle piste
            last = rows[-1] if rows else None
            top = (last.top + last.height if last else RULER_H) - self.verticalScrollBar().value()
            rect = QRectF(self.frame_to_x(start), top + 4, duration * self.ppf, 40)
        else:
            row = next((r for r in rows if r.track.id == track_id), None)
            if row is None:
                return
            r = self._row_rect(row)
            rect = QRectF(self.frame_to_x(start), r.top() + 4, duration * self.ppf,
                          r.height() - 8)
        color = QColor(p.pistachio if kind == "audio" else p.mint)
        color.setAlphaF(0.7)
        painter.setBrush(color)
        pen = QPen(QColor(p.forest), 1.5, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, 8, 8)
        if insert:  # point d'insertion : trait plein, les clips suivants vont se décaler
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(p.forest))
            x = rect.left()
            painter.drawRoundedRect(QRectF(x - 2, rect.top() - 6, 4, rect.height() + 12), 2, 2)
            f = ui_font()
            f.setPixelSize(11)
            f.setBold(True)
            painter.setFont(f)
            painter.setPen(QColor(p.forest))
            painter.drawText(QRectF(x + 8, rect.top(), max(120.0, rect.width()), rect.height()),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                             _("Insérer ici →"))

    def _tick_step(self) -> int:
        for step in _TICK_STEPS:
            if step * self.pps >= 90:
                return step
        return _TICK_STEPS[-1]

    def _paint_ruler(self, painter: QPainter, w: int) -> None:
        p = theme().palette
        painter.fillRect(0, 0, w, RULER_H, QColor(p.surface))
        painter.fillRect(0, RULER_H - 1, w, 1, QColor(p.border))
        f = QFont(FONT_MONO)
        f.setPixelSize(10)
        painter.setFont(f)
        step = self._tick_step()
        first = int(self.x_to_frame(HEADER_W) / self.fps / step) * step
        sec = first
        while True:
            x = self.frame_to_x(sec * self.fps)
            if x > w:
                break
            if x >= HEADER_W:
                painter.setPen(QColor(p.border))
                painter.drawLine(int(x), 8, int(x), RULER_H - 1)
                painter.setPen(QColor(p.text_muted))
                mm, ss = divmod(sec, 60)
                hh, mm = divmod(mm, 60)
                text = f"{hh}:{mm:02d}:{ss:02d}" if hh else f"{mm:02d}:{ss:02d}"
                painter.drawText(int(x) + 4, 18, text)
            for minor in range(1, 5):
                mx = self.frame_to_x((sec + step * minor / 5) * self.fps)
                if HEADER_W <= mx <= w:
                    painter.setPen(QColor(p.border))
                    painter.drawLine(int(mx), RULER_H - 6, int(mx), RULER_H - 1)
            sec += step

    def _header_buttons(self, row: _Row) -> list[tuple[str, QRect]]:
        r = self._row_rect(row)
        cy = r.top() + r.height() // 2
        keys = {"text": ("hide", "lock"), "video": ("mute", "hide", "lock")}.get(
            row.track.kind, ("mute", "lock"))
        return [(key, QRect(HEADER_W - 32 - 24 * i, cy - 12, 24, 24))
                for i, key in enumerate(keys)]

    def _paint_headers(self, painter: QPainter, rows: list[_Row], h: int) -> None:
        p = theme().palette
        painter.save()
        painter.setClipRect(QRect(0, RULER_H, HEADER_W, h - RULER_H))
        painter.fillRect(0, RULER_H, HEADER_W, h, QColor(p.surface))
        for row in rows:
            r = self._row_rect(row)
            painter.fillRect(QRect(0, r.bottom(), HEADER_W, 1), QColor(p.border))
            hovered = self._hover_row == row.track.id
            if hovered:  # poignée : l'ordre des pistes se change en glissant l'en-tête
                painter.drawPixmap(1, int(r.center().y()) - 6,
                                   icon_pixmap("grip-vertical", p.text_muted, 12))
            f = ui_font()
            f.setPixelSize(13)
            f.setWeight(QFont.Weight.DemiBold)
            painter.setFont(f)
            painter.setPen(QColor(p.ink))
            buttons = self._header_buttons(row)
            shown = [(key, rect) for key, rect in buttons
                     if key != "lock" or hovered or row.track.locked]
            left = 14
            room = min((rect.left() for _k, rect in shown), default=HEADER_W) - left - 6
            if row.track.voice:  # piste de voix : micro devant le nom
                painter.drawPixmap(left, int(r.center().y()) - 7,
                                   icon_pixmap("mic", p.forest, 14))
                left += 19
                room -= 19
            small = ui_font()  # repère de piste (V1, A2…) après le nom
            small.setPixelSize(11)
            code = QFontMetrics(small).horizontalAdvance(row.label)
            metrics = QFontMetrics(f)
            name = metrics.elidedText(_(row.track.name), Qt.TextElideMode.ElideRight,
                                      room - code - 6)
            painter.drawText(QRect(left, r.top(), room, r.height()),
                             Qt.AlignmentFlag.AlignVCenter, name)
            painter.setFont(small)
            painter.setPen(QColor(p.text_muted))
            painter.drawText(QRect(left + metrics.horizontalAdvance(name) + 6, r.top() + 1,
                                   code + 4, r.height()), Qt.AlignmentFlag.AlignVCenter,
                             row.label)
            for key, rect in shown:
                off = {"mute": row.track.muted, "hide": row.track.hidden,
                       "lock": row.track.locked}[key]
                icon = {"mute": ("volume-x", "volume-2"), "hide": ("eye-off", "eye"),
                        "lock": ("lock", "lock-open")}[key][0 if off else 1]
                if self._hover_header == (row.track.id, key):
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(p.mist))
                    painter.drawRoundedRect(QRectF(rect), 6, 6)
                color = "#B4452F" if off else p.text_muted
                painter.drawPixmap(rect.left() + 4, rect.top() + 4, icon_pixmap(icon, color, 16))
        painter.restore()
        painter.fillRect(HEADER_W - 1, RULER_H, 1, h, QColor(p.border))
        painter.fillRect(0, 0, HEADER_W, RULER_H, QColor(p.surface))
        painter.fillRect(0, RULER_H - 1, HEADER_W, 1, QColor(p.border))

    def _marker_frame(self, marker: Marker) -> int:
        d = self._drag
        if d is not None and d.mode == "marker" and d.clip_id == marker.id and d.moved:
            return d.start
        return marker.frame

    def _paint_markers(self, painter: QPainter, h: int) -> None:
        """Fanion dans la règle et trait discret à travers les pistes."""
        w = self.viewport().width()
        painter.save()
        painter.setClipRect(QRect(HEADER_W, 0, w - HEADER_W, h))
        for marker in self.controller.project.markers:
            x = self.frame_to_x(self._marker_frame(marker))
            if x < HEADER_W - 8 or x > w + 8:
                continue
            color = QColor(marker.color)
            line = QColor(color)
            line.setAlpha(110)
            painter.setPen(QPen(line, 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(x), RULER_H, int(x), h)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            top = RULER_H - 15
            painter.drawPolygon(QPolygonF([QPointF(x - 5, top), QPointF(x + 5, top),
                                           QPointF(x + 5, top + 9), QPointF(x, top + 13),
                                           QPointF(x - 5, top + 9)]))
        painter.restore()

    def marker_at(self, pos: QPoint) -> Marker | None:
        if pos.y() >= RULER_H or pos.x() < HEADER_W:
            return None
        best, best_dist = None, 7.0
        for marker in self.controller.project.markers:
            dist = abs(self.frame_to_x(marker.frame) - pos.x())
            if dist <= best_dist:
                best, best_dist = marker, dist
        return best

    def rename_marker(self, marker_id: str) -> None:
        marker = next((m for m in self.controller.project.markers if m.id == marker_id), None)
        if marker is None:
            return
        name, ok = QInputDialog.getText(self, _("Renommer le marqueur"), _("Nom :"),
                                        text=marker.name)
        if ok:
            self.controller.edit(_("Renommer le marqueur"),
                                 lambda t: t.rename_marker(marker_id, name))

    def _paint_playhead(self, painter: QPainter, h: int) -> None:
        x = self.frame_to_x(self.playhead)
        if x < HEADER_W - 1 or x > self.viewport().width() + 1:
            return
        p = theme().palette
        painter.setPen(QPen(QColor(p.forest), 2))
        painter.drawLine(int(x), 6, int(x), h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.forest))
        painter.drawRoundedRect(QRectF(x - 6, 4, 12, 14), 3, 3)

    # --- souris ------------------------------------------------------------------

    def _find_clip(self, clip_id: str | None) -> Clip | None:
        return next((c for c in self.controller.project.clips if c.id == clip_id), None)

    def hit_test(self, pos: QPoint) -> tuple[Clip, str] | None:
        """Clip sous le pointeur et zone saisie : "start", "end" ou "body"."""
        # dans une zone de transition, le clip de droite (dessiné par-dessus) a priorité
        ordered = sorted(self.controller.project.clips, key=lambda c: c.start)
        for clip in reversed(ordered):
            rect = self.clip_rect(clip)
            if rect is None or not rect.contains(pos.x(), pos.y()):
                continue
            if rect.width() > 3 * EDGE_PX:
                if pos.x() - rect.left() <= EDGE_PX:
                    return clip, "start"
                if rect.right() - pos.x() <= EDGE_PX:
                    return clip, "end"
            return clip, "body"
        return None

    def _header_hit(self, pos: QPoint) -> tuple[Track, str] | None:
        if pos.x() >= HEADER_W or pos.y() < RULER_H:
            return None
        row = self.row_at(pos.y())
        if row is None:
            return None
        for key, rect in self._header_buttons(row):
            if rect.contains(pos):
                return row.track, key
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self.selected_gap = None  # un clic ailleurs que dans le vide le désélectionne
        if pos.x() < HEADER_W:
            hit = self._header_hit(pos)
            if hit is not None:
                track, key = hit
                self._toggle_track(track, key)
                return
            row = self.row_at(pos.y()) if pos.y() >= RULER_H else None
            if row is not None:  # glisser l'en-tête : change l'ordre des pistes
                self._drag = _Drag("track", press=pos, track_id=row.track.id)
                self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if pos.y() < RULER_H:
            marker = self.marker_at(pos)
            if marker is not None:  # glisser pour déplacer, clic pour s'y rendre
                self._drag = _Drag("marker", marker.id, pos, start=marker.frame)
                return
            self._drag = _Drag("playhead")
            self._seek_to(pos.x())
            return
        transition = self.transition_at(pos)
        if transition is not None:
            self.controller.select_transition(transition.id)
            self.viewport().update()
            return
        if self.curve_press(pos):
            return
        hit = self.hit_test(pos)
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if hit is None:
            # clic : tête de lecture ; glisser : rectangle de sélection (Ctrl : ajoute)
            base = tuple(self.controller.selection) if ctrl else ()
            if not ctrl:
                self.controller.select(None)
                self._seek_to(pos.x())
            self._drag = _Drag("box", press=pos, base=base, current=pos)
            return
        clip, zone = hit
        if ctrl:  # Ctrl + clic : ajoute le clip à la sélection ou l'en retire
            self.controller.toggle_selected(clip.id)
            return
        if self.controller.is_selected(clip.id) and len(self.controller.selection) > 1 \
                and zone == "body":
            # clip d'une sélection multiple : on les déplace ensemble
            self.controller.select_many(self.controller.selection, clip.id)
            group = tuple(c for c in self.controller.selection if c != clip.id)
            if any(self.controller.timeline.track(c.track_id).locked
                   for c in self.controller.selected_clips()):
                return
            self._drag = _Drag("move", clip.id, pos, self.x_to_frame(pos.x()) - clip.start,
                               clip.track_id, clip.start, clip.duration, group=group)
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        self.controller.select(clip.id)  # avec les clips qui lui sont liés
        if self.controller.timeline.track(clip.track_id).locked:
            return  # piste verrouillée : sélection seulement, ni déplacement ni rognage
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        linked = tuple(c for c in self.controller.selection if c != clip.id)
        if linked and zone == "body" and not (shift or self.range_tool):
            # clip lié (écran et webcam) : ils se déplacent ensemble
            if self.selection_range is not None and self.selection_range[0] != clip.id:
                self.clear_range()
            if any(self.controller.timeline.track(c.track_id).locked
                   for c in self.controller.selected_clips()):
                return
            self._drag = _Drag("move", clip.id, pos, self.x_to_frame(pos.x()) - clip.start,
                               clip.track_id, clip.start, clip.duration, group=linked)
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if zone == "body" and (shift or self.range_tool):
            # sélection d'une partie du clip (pour couper ou appliquer un module)
            anchor = max(clip.start, min(clip.end, self.x_to_frame(pos.x())))
            self._drag = _Drag("range", clip.id, pos, anchor)
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
            return
        if self.selection_range is not None and self.selection_range[0] != clip.id:
            self.clear_range()
        mode = "move" if zone == "body" else zone
        self._drag = _Drag(mode, clip.id, pos, self.x_to_frame(pos.x()) - clip.start,
                           clip.track_id, clip.start, clip.duration)
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor if mode == "move"
                                  else Qt.CursorShape.SizeHorCursor)

    def _seek_to(self, x: float) -> None:
        frame = self.x_to_frame(max(HEADER_W, x))
        self.set_playhead(frame)
        self.seekRequested.emit(frame)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        if self.curve_move(pos):
            return
        d = self._drag
        if d is None:
            self._update_hover(pos)
            return
        if d.mode == "playhead":
            self._seek_to(pos.x())
            return
        if not d.moved and (pos - d.press).manhattanLength() < 3:
            return
        d.moved = True
        if d.mode == "move":
            d.copy = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            self.viewport().setCursor(Qt.CursorShape.DragCopyCursor if d.copy
                                      else Qt.CursorShape.ClosedHandCursor)
        if d.mode == "box":
            d.current = pos
            self._select_in_box(d)
            self.viewport().update()
            return
        timeline = self.controller.timeline
        if d.mode == "marker":
            d.start = max(0, self._snap(self.x_to_frame(pos.x()), d.clip_id))
            self.viewport().update()
            return
        if d.mode == "track":
            d.insert_at = self._track_insert_index(pos.y(), timeline.track(d.track_id).kind)
            self.viewport().update()
            return
        clip = self._find_clip(d.clip_id)
        if clip is None:
            return
        frame = self.x_to_frame(pos.x())
        if d.mode == "range":
            frame = max(clip.start, min(clip.end, self._snap(frame, clip.id)))
            low, high = sorted((d.offset, frame))
            if high > low:
                self.selection_range = (clip.id, low, high)
                self.rangeChanged.emit()
            self.viewport().update()
            return
        linked_only = d.group and set(d.group) <= {m.id for m in timeline.group_of(clip)}
        if d.mode == "move" and d.group and not linked_only:
            # plusieurs clips : décalage dans le temps, chacun garde sa piste
            first = min([clip.start] + [c.start for c in map(self._find_clip, d.group) if c])
            start = self._snap(frame - d.offset, clip.id, (clip.duration,))
            d.start = max(clip.start - first, start)
            d.track_id, d.insert_at, d.duration = clip.track_id, None, clip.duration
        elif d.mode == "move":
            start = max(0, self._snap(frame - d.offset, clip.id, (clip.duration,)))
            if linked_only:  # écran et webcam liés : ils restent chacun sur leur piste
                d.track_id, d.insert_at = clip.track_id, None
            else:
                d.track_id, d.insert_at = self._move_target(pos.y(), clip, start)
            d.insert = False
            d.duration = clip.duration
            mates = {clip.id, *d.group}
            under = None
            if d.insert_at is None and not timeline.track(d.track_id).locked:
                under = next((c for c in timeline.clips_on(d.track_id)
                              if c.id not in mates and c.start <= frame < c.end), None)
            if under is not None:  # lâché sur un clip : inséré avant ou après lui
                d.insert = True
                d.start = under.start if frame < (under.start + under.end) / 2 else under.end
            elif linked_only:
                first = min([clip.start] + [c.start for c in map(self._find_clip, d.group)
                                            if c])
                d.start = max(clip.start - first, start)
            else:
                d.start = start if d.insert_at is not None else \
                    timeline.free_start(d.track_id, start, clip.duration, ignore=clip.id)
        else:
            # le bord suit le déplacement du pointeur depuis le clic
            grabbed = clip.start if d.mode == "start" else clip.end
            low, high = timeline.trim_bounds(clip.id, d.mode)
            edge = self._snap(grabbed + frame - self.x_to_frame(d.press.x()), clip.id)
            edge = max(low, min(high, edge))
            if d.mode == "start":
                d.start, d.duration = edge, clip.end - edge
            else:
                d.start, d.duration = clip.start, edge - clip.start
        self.viewport().update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self.curve_release():
            return
        d, self._drag = self._drag, None
        self.viewport().unsetCursor()
        if d is not None and d.mode == "marker":
            marker_id, frame = d.clip_id, d.start
            if d.moved:
                self.controller.edit(_("Déplacer le marqueur"),
                                     lambda t: t.move_marker(marker_id, frame))
            else:
                self.set_playhead(frame)
                self.seekRequested.emit(frame)
            self.viewport().update()
            return
        if d is not None and d.mode == "box":
            self.selected_gap = None if d.moved else self.gap_at(d.press)
            self.viewport().update()
            return
        if d is not None and d.mode == "move" and d.group and not d.moved:
            self.controller.select(d.clip_id)  # simple clic : ce clip seul
            return
        if d is not None and d.mode == "track" and d.moved and d.insert_at is not None:
            track_id, index = d.track_id, d.insert_at
            self.controller.edit(_("Déplacer la piste"), lambda t: t.move_track(track_id, index))
        if d is None or d.mode in ("playhead", "range", "track") or not d.moved \
                or d.clip_id is None:
            self.viewport().update()
            return
        clip_id = d.clip_id
        if d.mode == "move" and (d.copy or event.modifiers() & Qt.KeyboardModifier.AltModifier):
            self._drop_copy(d)
        elif d.mode == "move" and d.insert:
            track_id, frame = d.track_id, d.start
            self.controller.edit(_("Insérer le clip"),
                                 lambda t: t.move_clip_insert(clip_id, track_id, frame))
        elif d.mode == "move" and d.group:
            clip = self._find_clip(clip_id)
            delta = d.start - clip.start if clip is not None else 0
            ids = [clip_id, *d.group]
            self.controller.edit(_("Déplacer les clips"), lambda t: t.move_clips(ids, delta))
        elif d.mode == "move" and d.insert_at is not None:
            index = d.insert_at
            self.controller.edit(_("Déplacer vers une nouvelle piste"),
                                 lambda t: t.move_clip_to_new_track(clip_id, index, d.start))
        elif d.mode == "move":
            self.controller.edit(_("Déplacer le clip"),
                                 lambda t: t.move_clip(clip_id, d.track_id, d.start))
        elif d.mode == "start":
            self.controller.edit(_("Rogner le clip"), lambda t: t.trim(clip_id, "start", d.start))
        else:
            self.controller.edit(_("Rogner le clip"),
                                 lambda t: t.trim(clip_id, "end", d.start + d.duration))
        self.viewport().update()

    def _drop_copy(self, d: _Drag) -> None:
        """Alt + glisser : copie des clips déplacés, posée là où on les lâche."""
        clip = self._find_clip(d.clip_id)
        if clip is None:
            return
        timeline = self.controller.timeline
        originals = [clip, *filter(None, map(self._find_clip, d.group))]
        seen = {c.id for c in originals}
        for c in list(originals):
            for mate in timeline.group_of(c):
                if mate.id not in seen:
                    originals.append(mate)
                    seen.add(mate.id)
        copies = [copy.deepcopy(c) for c in originals]
        if not d.group and d.insert_at is None and d.track_id:
            copies[0].track_id = d.track_id  # un seul clip : la piste visée d'abord
        at = min(c.start for c in originals) + d.start - clip.start
        pasted = self.controller.edit(_("Dupliquer"), lambda t: t.paste(copies, at))
        if pasted:
            self.controller.select_many([c.id for c in pasted])

    def _clipboard_actions(self, menu: QMenu, frame: int, clip: Clip | None) -> None:
        controller = self.controller
        if clip is not None:
            menu.addAction(_("Copier (Ctrl+C)"), controller.copy_selection)
            menu.addAction(_("Couper (Ctrl+X)"), lambda: controller.copy_selection() and
                           controller.edit(_("Couper les clips"), lambda t: t.delete_many(
                               [c.id for c in controller.clipboard])))
        if controller.clipboard:
            clips = controller.clipboard

            def paste() -> None:
                pasted = controller.edit(_("Coller"), lambda t: t.paste(clips, frame))
                if pasted:
                    controller.select_many([c.id for c in pasted])
            menu.addAction(_("Coller ici (Ctrl+V)"), paste)
        source = controller.settings_source
        if clip is not None and source is not None and source.id != clip.id:
            ids = [c.id for c in controller.selected_clips()]
            menu.addAction(_("Coller les réglages (Ctrl+Maj+V)"), lambda: controller.edit(
                _("Coller les réglages"), lambda t: t.paste_settings(source, ids)))

    def _select_in_box(self, d: _Drag) -> None:
        """Sélectionne les clips touchés par le rectangle (en plus de `d.base`)."""
        band = QRectF(QRect(d.press, d.current).normalized())
        touched = [c.id for c in sorted(self.controller.project.clips, key=lambda c: c.start)
                   if (r := self.clip_rect(c)) is not None and r.intersects(band)]
        self.controller.select_many([*d.base, *touched])

    def select_all(self) -> None:
        self.controller.select_many([c.id for c in sorted(self.controller.project.clips,
                                                           key=lambda c: c.start)])

    def _move_target(self, y: int, clip: Clip, start: int) -> tuple[str, int | None]:
        """Piste visée par un clip déplacé, ou position d'une nouvelle piste à insérer :
        entre deux pistes, hors des pistes du même type, ou sur une place déjà occupée."""
        timeline = self.controller.timeline
        kind = timeline.track(clip.track_id).kind
        rows = self.rows()
        low, high = timeline.track_block(kind)
        for index in range(low, high + 1):
            if abs(y - self._boundary_y(rows, index)) <= INSERT_PX:
                return clip.track_id, index
        row = self.row_at(y) if y >= RULER_H else None
        if row is None:
            return clip.track_id, low if y < RULER_H + INSERT_PX else high
        index = next(i for i, r in enumerate(rows) if r.track.id == row.track.id)
        if row.track.kind != kind:
            return clip.track_id, low if index < low else high
        if row.track.id != clip.track_id and timeline.free_start(
                row.track.id, start, clip.duration, ignore=clip.id) != start:
            # place occupée : nouvelle piste au-dessus (vidéo, texte) ou au-dessous (audio)
            return clip.track_id, index + 1 if kind == "audio" else index
        return row.track.id, None

    def _track_insert_index(self, y: int, kind: str) -> int:
        """Limite entre pistes du même type la plus proche du pointeur."""
        rows = self.rows()
        low, high = self.controller.timeline.track_block(kind)
        return min(range(low, high + 1), key=lambda i: abs(y - self._boundary_y(rows, i)))

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        marker = self.marker_at(pos)
        if marker is not None:
            self._drag = None
            self.rename_marker(marker.id)
            return
        if self.curve_remove(pos):
            return
        hit = self.hit_test(pos)
        if hit is not None:
            self._drag = None
            self.controller.select(hit[0].id)
            self.clipActivated.emit(hit[0].id)
            return
        gap = self.gap_at(pos)
        if gap is not None:
            self._drag = None
            self.close_gap(gap[0], gap[1])
            return
        super().mouseDoubleClickEvent(event)

    def _update_hover(self, pos: QPoint) -> None:
        marker = self.marker_at(pos)
        if marker is not None:
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            QToolTip.showText(self.viewport().mapToGlobal(pos), marker.name or _("Marqueur"),
                              self.viewport())
            return
        if self.curve_hit(pos) is not None:
            QToolTip.hideText()
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            return
        header = self._header_hit(pos)
        hover = (header[0].id, header[1]) if header else None
        row = self.row_at(pos.y()) if pos.x() < HEADER_W and pos.y() >= RULER_H else None
        hover_row = row.track.id if row is not None else None
        if hover != self._hover_header or hover_row != self._hover_row:
            self._hover_header, self._hover_row = hover, hover_row
            self.viewport().update()
        hit = self.hit_test(pos) if pos.x() >= HEADER_W and pos.y() >= RULER_H else None
        if pos.x() < HEADER_W and header is None and pos.y() >= RULER_H \
                and self.row_at(pos.y()) is not None:
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        elif hit is None:
            self.viewport().unsetCursor()
        elif hit[1] == "body" and (self.range_tool or QApplication.keyboardModifiers()
                                   & Qt.KeyboardModifier.ShiftModifier):
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        elif hit[1] == "body":
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.viewport().setCursor(Qt.CursorShape.SizeHorCursor)
        if hit is None:
            if self._hover_clip is not None:
                self._hover_clip = None
                QToolTip.hideText()
        elif hit[0].id != self._hover_clip:
            self._hover_clip = hit[0].id
            QToolTip.showText(self.viewport().mapToGlobal(pos), self.clip_tooltip(hit[0]),
                              self.viewport())

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_row is not None:
            self._hover_header = self._hover_row = None
            self.viewport().update()
        super().leaveEvent(event)

    def _toggle_track(self, track: Track, key: str) -> None:
        track_id = track.id
        if key == "mute":
            label = _("Réactiver le son") if track.muted else _("Couper le son de la piste")
            self.controller.edit(label, lambda t: setattr(t.track(track_id), "muted",
                                                          not t.track(track_id).muted))
        elif key == "lock":
            label = _("Déverrouiller la piste") if track.locked else _("Verrouiller la piste")
            self.controller.edit(label, lambda t: setattr(t.track(track_id), "locked",
                                                          not t.track(track_id).locked))
        else:
            label = _("Afficher la piste") if track.hidden else _("Masquer la piste")
            self.controller.edit(label, lambda t: setattr(t.track(track_id), "hidden",
                                                          not t.track(track_id).hidden))

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta = event.angleDelta()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 ** (delta.y() / 120)
            self.set_zoom(self.pps * factor, event.position().x())
            return
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier or delta.x():
            amount = delta.x() or delta.y()
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - amount)
            return
        if self.verticalScrollBar().maximum() > 0:
            super().wheelEvent(event)
        else:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - delta.y())

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        pos = event.pos()
        if self.curve_remove(pos):
            return
        menu = QMenu(self)
        if pos.y() < RULER_H and pos.x() >= HEADER_W:
            marker = self.marker_at(pos)
            if marker is not None:
                marker_id = marker.id
                menu.addAction(_("Renommer le marqueur…"),
                               lambda: self.rename_marker(marker_id))
                menu.addAction(_("Supprimer le marqueur"), lambda: self.controller.edit(
                    _("Supprimer le marqueur"), lambda t: t.remove_marker(marker_id)))
            else:
                frame = self.x_to_frame(pos.x())
                menu.addAction(_("Ajouter un marqueur ici"), lambda: self.controller.edit(
                    _("Ajouter un marqueur"), lambda t: t.toggle_marker(frame)))
            menu.exec(event.globalPos())
            return
        if pos.x() < HEADER_W:
            row = self.row_at(pos.y())
            if row is None:
                return
            track_id = row.track.id
            if row.track.kind != "text":
                menu.addAction(self._volume_action(menu, row.track))
                menu.addSeparator()
            if row.track.kind == "audio":
                voice = menu.addAction(_("Piste de voix (les sons « s'effacent sous les "
                                         "voix » baissent dessous)"))
                voice.setCheckable(True)
                voice.setChecked(row.track.voice)
                voice.toggled.connect(lambda on: self.controller.edit(
                    _("Piste de voix"), lambda t: setattr(t.track(track_id), "voice", on)))
                menu.addSeparator()
            if self.controller.timeline.clips_on(track_id) and not row.track.locked:
                menu.addAction(_("Refermer tous les vides de la piste"),
                               lambda: self.close_all_gaps(track_id))
                menu.addSeparator()
            menu.addAction(_("Supprimer la piste"), lambda: self.controller.edit(
                _("Supprimer la piste"), lambda t: t.remove_track(track_id)))
        else:
            hit = self.hit_test(pos)
            if hit is None:
                gap = self.gap_at(pos)
                row = self.row_at(pos.y())
                if gap is not None:
                    track_id, start, _end = gap
                    menu.addAction(_("Refermer ce vide"),
                                   lambda: self.close_gap(track_id, start))
                if row is not None and not row.track.locked and \
                        self.controller.timeline.clips_on(row.track.id):
                    tid = row.track.id
                    menu.addAction(_("Refermer tous les vides de la piste"),
                                   lambda: self.close_all_gaps(tid))
                if self.controller.clipboard:
                    menu.addSeparator()
                    self._clipboard_actions(menu, self.x_to_frame(pos.x()), None)
                if not menu.isEmpty():
                    menu.exec(event.globalPos())
                return
            if not self.controller.is_selected(hit[0].id):
                self.controller.select(hit[0].id)
            self.fill_clip_menu(menu, hit[0], self.x_to_frame(pos.x()))
        menu.exec(event.globalPos())

    def fill_clip_menu(self, menu: QMenu, clip: Clip, frame: int) -> None:
        """Actions sur un clip : clic droit, et « … » de la barre d'outils."""
        clip_id = clip.id
        menu.addAction(_("Couper à la tête de lecture"), lambda: self.controller.edit(
            _("Couper"), lambda t: t.split_at(self.playhead, clip_id)))
        if keyframes.volume_points(clip):
            menu.addAction(_("Effacer la courbe de volume"), lambda: self.controller.edit(
                _("Effacer la courbe de volume"),
                lambda t: keyframes.set_volume_points(t.clip(clip_id), [])))
        linked = [c.id for c in self.controller.timeline.group_of(clip)]
        menu.addAction(_("Dupliquer"), lambda: self.controller.edit(
            _("Dupliquer"), lambda t: t.duplicate_many(linked)))
        self._clipboard_actions(menu, frame, clip)
        found = self.valid_range()
        if found is not None and found[0].id == clip_id:
            menu.addAction(_("Isoler la sélection (couper aux deux bornes)"),
                           self.isolate_range)
            menu.addAction(_("Effacer la sélection"), self.clear_range)
        timeline = self.controller.timeline
        right = timeline.neighbour(clip_id, "right")
        if right is not None and timeline.transition_after(clip_id) is None:
            right_id = right.id
            menu.addAction(_("Ajouter un fondu enchaîné avec le clip suivant"),
                           lambda: self.controller.edit(
                               _("Ajouter une transition"),
                               lambda t: t.add_transition(clip_id, right_id, "dissolve")))
        media = self.controller.project.find_media(clip.media_id)
        if (media is not None and media.kind == "video" and media.has_audio
                and timeline.track(clip.track_id).kind == "video" and clip.volume > 0):
            menu.addAction(_("Détacher l'audio"), lambda: self.controller.edit(
                _("Détacher l'audio"), lambda t: t.detach_audio(clip_id)))
        if any(c.id == clip_id for c in timeline.sound_tail()[1]):
            menu.addAction(_("Couper à la fin de la vidéo"), self.cut_sound_tail)
        self._webcam_actions(menu, clip, found)
        menu.addSeparator()
        on_range = found is not None and found[0].id == clip_id
        apply = menu.addAction(
            _("Appliquer un effet ou un module sur la plage…") if on_range
            else _("Appliquer un effet ou un module…"),
            lambda: self.applyRequested.emit(clip_id))
        set_icon_action(apply, "sparkles")
        menu.addSeparator()
        menu.addAction(_("Supprimer"), lambda: self.controller.edit(
            _("Supprimer"), lambda t: t.delete_many(linked)))
        menu.addAction(_("Supprimer et refermer l'espace"), lambda: self.controller.edit(
            _("Supprimer et refermer l'espace"), lambda t: t.delete_many(linked, ripple=True)))

    def _webcam_actions(self, menu: QMenu, clip: Clip, found) -> None:
        """Enregistrement avec webcam : la retirer ou la passer en plein écran sur la plage
        choisie (Maj + glisser), ou sur tout le clip ; délier l'écran et la webcam."""
        timeline = self.controller.timeline
        if not clip.group:
            return
        menu.addSeparator()
        if timeline.webcam_clips(clip.id):
            linked = {c.id for c in timeline.group_of(clip)}
            if found is not None and found[0].id in linked:
                start, end = found[1], found[2]
                remove = menu.addAction(_("Supprimer la webcam sur la sélection"),
                                        lambda: self._remove_webcam(clip.id, start, end))
                menu.addAction(_("Webcam en plein écran sur la sélection"),
                               lambda: self.controller.edit(
                                   _("Webcam en plein écran"),
                                   lambda t: t.webcam_fullscreen(clip.id, start, end)))
            else:
                start, end = clip.start, clip.end
                remove = menu.addAction(_("Supprimer la webcam de ce clip"),
                                        lambda: self._remove_webcam(clip.id, start, end))
                hint = menu.addAction(_("Maj + glisser sur le clip : choisir un passage"))
                hint.setEnabled(False)
            set_icon_action(remove, "unlink")
        menu.addAction(_("Délier l'écran et la webcam"), lambda: self.controller.edit(
            _("Délier"), lambda t: t.unlink(clip.id)))

    def _remove_webcam(self, clip_id: str, start: int, end: int) -> None:
        self.controller.edit(_("Supprimer la webcam"),
                             lambda t: t.remove_webcam(clip_id, start, end))
        self.clear_range()

    def cut_sound_tail(self) -> None:
        """Arrête les musiques à la dernière image du film (en fondu)."""
        self.controller.edit(_("Couper la musique à la fin de la vidéo"),
                             lambda t: t.cut_sound_tail())

    def _volume_action(self, menu: QMenu, track: Track):
        """Curseur « Volume de la piste » intégré au menu contextuel de l'en-tête."""
        from PyQt6.QtWidgets import QWidgetAction

        from montar.ui.editor.controls import SliderRow

        action = QWidgetAction(menu)
        row = SliderRow(_("Volume de la piste"), 0, 200, lambda v: f"{v:.0f} %", default=100)
        row.setContentsMargins(12, 4, 12, 4)
        row.setMinimumWidth(220)
        row.set_value(track.volume * 100)
        track_id = track.id
        row.moved.connect(lambda v: self.controller.edit(
            _("Volume de la piste"), lambda t: setattr(t.track(track_id), "volume", v / 100),
            merge=(track_id, "volume")))
        action.setDefaultWidget(row)
        return action

    # --- dépôt de médias ---------------------------------------------------------------

    def _drop_target(self, pos: QPoint, medias: list[MediaItem]
                     ) -> tuple[str | None, int, int, bool]:
        """(piste, début, durée, insertion) des clips qui seraient créés ; piste None =
        nouvelle piste. Lâchés sur un clip, ils s'insèrent avant ou après lui (selon la
        moitié visée) et les clips suivants se décalent pour faire la place."""
        timeline = self.controller.timeline
        media = medias[0]
        duration = sum(timeline.clip_duration(m) for m in medias)
        frame = self.x_to_frame(pos.x())
        row = self.row_at(pos.y())
        if row is not None and timeline.accepts(row.track, media):
            track_id = row.track.id
            under = next((c for c in timeline.clips_on(track_id)
                          if c.start <= frame < c.end), None)
            if under is not None and not row.track.locked:
                edge = under.start if frame < (under.start + under.end) / 2 else under.end
                return track_id, edge, duration, True
        elif row is None and pos.y() > RULER_H:
            return None, self._snap(frame, None, (duration,)), duration, False
        else:
            kind = "audio" if media.kind == "audio" else "video"
            track = timeline.first_track(kind)
            if track is None:
                return None, frame, duration, False
            track_id = track.id
        start = self._snap(frame, None, (duration,))
        return track_id, timeline.free_start(track_id, start, duration), duration, False

    def _dragged_medias(self, event) -> list[MediaItem]:
        """Médias glissés depuis le panneau (un ou plusieurs, dans l'ordre du panneau)."""
        if not event.mimeData().hasFormat(MEDIA_MIME):
            return []
        ids = bytes(event.mimeData().data(MEDIA_MIME)).decode().split("\n")
        project = self.controller.project
        return [m for m in map(project.find_media, ids) if m is not None]

    # --- dépôt de transitions sur une jonction --------------------------------------------

    @staticmethod
    def _dragged_files(event) -> list[str]:
        """Fichiers glissés depuis l'explorateur du système."""
        return [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]

    def junction_at(self, pos: QPoint) -> tuple[Clip, Clip] | None:
        """Paire de clips collés dont la jonction est la plus proche du pointeur (≤ 40 px)."""
        row = self.row_at(pos.y())
        if row is None or pos.x() < HEADER_W:
            return None
        timeline = self.controller.timeline
        best, best_dist = None, 40.0
        clips = timeline.clips_on(row.track.id)
        for left, right in zip(clips, clips[1:], strict=False):
            if right.start != left.end or timeline.transition_after(left.id) is not None:
                continue
            dist = abs(self.frame_to_x(left.end) - pos.x())
            if dist < best_dist:
                best, best_dist = (left, right), dist
        return best

    def _dragged_transition(self, event) -> str | None:
        if not event.mimeData().hasFormat(TRANSITION_MIME):
            return None
        return bytes(event.mimeData().data(TRANSITION_MIME)).decode()

    def _paint_junction(self, painter: QPainter, pair: tuple[Clip, Clip]) -> None:
        p = theme().palette
        rect = self.clip_rect(pair[0])
        if rect is None:
            return
        x = rect.right()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.forest))
        painter.drawRoundedRect(QRectF(x - 2, rect.top() - 4, 4, rect.height() + 8), 2, 2)
        badge = QRectF(x - 14, rect.center().y() - 12, 28, 24)
        painter.setBrush(QColor(p.surface))
        painter.setPen(QPen(QColor(p.forest), 2))
        painter.drawRoundedRect(badge, 8, 8)
        painter.drawPixmap(int(badge.center().x()) - 8, int(badge.center().y()) - 8,
                           icon_pixmap("blend", p.forest, 16))

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._dragged_medias(event) or self._dragged_transition(event) \
                or self._dragged_files(event):
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragged_transition(event):
            self._junction = self.junction_at(event.position().toPoint())
            self.viewport().update()
            if self._junction is not None:
                event.acceptProposedAction()
            else:
                event.ignore()
            return
        medias = self._dragged_medias(event)
        if not medias:
            if self._dragged_files(event):
                event.acceptProposedAction()
            return
        track_id, start, duration, insert = self._drop_target(event.position().toPoint(),
                                                              medias)
        self._drop = (track_id, start, duration, medias[0].kind, insert)
        self._place_empty()
        self.viewport().update()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._drop = None
        self._junction = None
        self._place_empty()
        self.viewport().update()

    def dropEvent(self, event) -> None:  # noqa: N802
        kind = self._dragged_transition(event)
        if kind:
            self._junction = None
            pair = self.junction_at(event.position().toPoint())
            self.viewport().update()
            if pair is not None:
                self.add_transition(pair[0].id, pair[1].id, kind)
                event.acceptProposedAction()
            return
        medias = self._dragged_medias(event)
        self._drop = None
        if not medias:
            files = self._dragged_files(event)
            if files:
                event.acceptProposedAction()
                self.filesDropped.emit(files)
            return
        track_id, start, _duration, insert = self._drop_target(event.position().toPoint(),
                                                               medias)
        self.add_medias(medias, track_id, start, insert)
        event.acceptProposedAction()

    def add_transition(self, left_id: str, right_id: str, kind: str) -> None:
        transition = self.controller.edit(_("Ajouter une transition"),
                                          lambda t: t.add_transition(left_id, right_id, kind))
        if transition is not None:
            self.controller.select_transition(transition.id)

    def add_media(self, media: MediaItem, track_id: str | None, start: int | None) -> None:
        self.add_medias([media], track_id, start)

    def add_medias(self, medias: list[MediaItem], track_id: str | None, start: int | None,
                   insert: bool = False) -> None:
        """Pose les médias à la suite (insertion : les clips suivants font la place)."""
        if not medias:
            return

        def operation(t):
            tid = track_id
            if tid is None:
                tid = t.add_track("audio" if medias[0].kind == "audio" else "video").id
            return t.add_clips(medias, tid, start, insert=insert)

        label = _("Insérer dans la timeline") if insert else _("Ajouter à la timeline")
        clips = self.controller.edit(label, operation)
        if clips:
            self.controller.select_many([c.id for c in clips])

    def clear_caches(self) -> None:
        self._thumb_cache.clear()
        self.viewport().update()

