# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage. Aperçu : cadre du clip sélectionné, déplacement et redimensionnement à
la souris, format de la toile.

Méthodes de `EditorPage`, rangées à part : elles utilisent ses attributs."""
from __future__ import annotations

import copy
import dataclasses
import logging

from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QImage, QPainter, QTransform
from PyQt6.QtWidgets import (
    QDialog,
    QMessageBox,
)

from montar.core import keyframes
from montar.core.project import (
    MediaItem,
    Project,
)
from montar.engine.base import timeline_spec
from montar.engine.geometry import offset_for_center, placement
from montar.i18n import _
from montar.ui.editor.preview import crop_box
from montar.ui.engine_worker import engine_worker
from montar.ui.text_render import text_bounds

log = logging.getLogger(__name__)


class CanvasActions:
    def _clip_transform(self, clip):
        """Transformation du clip à la tête de lecture (images clés comprises)."""
        return keyframes.transform_at(clip, self.timeline.view.playhead - clip.start)

    def _selection_rect(self) -> QRectF | None:
        """Cadre de l'élément sélectionné dans la toile, s'il est visible à la tête de lecture."""
        clip = self.controller.selected_clip()
        if clip is None or not clip.start <= self.timeline.view.playhead < clip.end:
            return None
        cw, ch = self.project.canvas_size
        if clip.is_text:
            return text_bounds(clip.text, cw, ch)
        media = self.project.find_media(clip.media_id)
        if media is None or media.kind == "audio" or \
                self.controller.timeline.track(clip.track_id).kind != "video":
            return None
        p = placement(cw, ch, media.width, media.height, self._clip_transform(clip))
        return QRectF(p.left, p.top, p.width, p.height)

    def _update_preview_selection(self) -> None:
        clip = self.controller.selected_clip()
        rotation = 0.0 if clip is None or clip.is_text else self._clip_transform(clip).rotation
        self.preview.canvas.set_selection(self._selection_rect(), rotation)

    def _on_preview_box(self, mode: str, rect: QRectF) -> None:
        """Le cadre de l'aperçu a été déplacé ou redimensionné : met à jour le clip."""
        clip = self.controller.selected_clip()
        if clip is None:
            return
        if self._drag_origin is None or self._drag_origin[0] != clip.id:
            start = self._selection_rect()
            if start is None:
                return
            size = clip.text.size if clip.is_text else self._clip_transform(clip).scale
            self._drag_origin = (clip.id, size, start.width())
        _cid, s0, w0 = self._drag_origin
        ratio = rect.width() / max(1e-6, w0)
        cw, ch = self.project.canvas_size
        media = None if clip.is_text else self.project.find_media(clip.media_id)
        center = rect.center()

        def change(c):
            if c.is_text:
                if mode == "scale":
                    c.text.size = round(max(8.0, min(600.0, s0 * ratio)), 1)
                c.text.x = round(max(0.0, min(1.0, center.x() / cw)), 4)
                c.text.y = round(max(0.0, min(1.0, center.y() / ch)), 4)
                return
            local = self.timeline.view.playhead - c.start
            t = copy.copy(keyframes.transform_at(c, local))
            if mode == "scale":
                t.scale = round(max(0.05, min(8.0, s0 * ratio)), 4)
                keyframes.set_property(c, "scale", t.scale, local)
            mw, mh = (media.width, media.height) if media is not None else (cw, ch)
            x, y = offset_for_center(cw, ch, mw, mh, t, center.x(), center.y())
            keyframes.set_property(c, "x", round(x, 4), local)
            keyframes.set_property(c, "y", round(y, 4), local)

        label_ = _("Déplacer") if mode == "move" else _("Redimensionner")
        if self.preview.canvas.dragging and not self.controller.live:
            self.controller.begin_live()
        self.controller.edit_clip(label_, clip.id, change, merge=(clip.id, f"preview:{mode}"))

    def _on_drag_finished(self) -> None:
        self._drag_origin = None
        self.controller.end_live()
        if getattr(self, "_reload_after_drag", False):
            self._reload_after_drag = False
            self._schedule_reload()

    def _still_spec(self, project: Project):
        return timeline_spec(project, self._text_image, self.modules.hook,
                             transition_hook=self.modules.transition_hook,
                             text_sequence=self._text_sequence, proxy=self._proxy_for)

    def _drag_images(self, rect: QRectF, done) -> None:
        """Élément sélectionné seul (dans son cadre) et image sans lui, au début d'un
        glisser : le fond ne suit plus la souris. Rendus dans le fil du moteur (une timeline
        entière à construire : plusieurs secondes sur un gros projet) ; `done(élément,
        fond)` est appelé ensuite, le glisser commence sans attendre."""
        clip = self.controller.selected_clip()
        shown = self.preview.canvas.image
        if clip is None or shown is None:
            return
        size = (shown.width(), shown.height())
        frame = self.timeline.view.playhead
        try:  # les descriptions sont faites ici : le projet peut changer pendant le rendu
            others = self._still_spec(dataclasses.replace(self.project, clips=[
                c for c in self.project.clips if c.id != clip.id]))
            media = None if clip.is_text else self.project.find_media(clip.media_id)
            video = media is not None and media.kind == "video"
            alone = self._still_spec(dataclasses.replace(
                self.project, clips=[clip], subtitles=[])) if video else None
        except Exception as exc:  # le glisser reste possible avec le fantôme simple
            log.warning("rendu pour le glisser impossible : %s", exc)
            return
        cw, ch = self.project.canvas_size
        rotation = self.preview.canvas.rotation
        factory = self._engine_factory

        def render():
            engine = factory()
            images = []
            for spec in (others, alone):
                if spec is None:
                    images.append(None)
                    continue
                source = engine.build(spec)
                try:
                    data = source.render(frame, *size)
                finally:
                    source.close()
                images.append(QImage(data, size[0], size[1], size[0] * 4,
                                     QImage.Format.Format_RGBA8888).copy())
            return images

        def ready(images) -> None:
            background, layer = images
            if clip.is_text:
                layer = QImage(self._text_image(clip, cw, ch))
            elif media is not None and media.kind == "image":
                layer = self._image_layer(clip, media, size)
            if layer is None or layer.isNull():
                return
            done(crop_box(layer, (cw, ch), rect, rotation), background)

        engine_worker().submit(render, ready, key="glisser")

    def _image_layer(self, clip, media: MediaItem, size: tuple[int, int]) -> QImage | None:
        """Image fixe placée comme au rendu (recadrage compris), sur fond transparent."""
        source = QImage(media.path)
        if source.isNull():
            return None
        cw, ch = self.project.canvas_size
        k = size[0] / cw
        t = self._clip_transform(clip)
        p = placement(cw, ch, media.width, media.height, t)
        layer = QImage(size[0], size[1], QImage.Format.Format_ARGB32_Premultiplied)
        layer.fill(0)
        painter = QPainter(layer)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setOpacity(max(0.0, min(1.0, t.opacity)))
        transform = QTransform()
        transform.translate((p.left + p.width / 2) * k, (p.top + p.height / 2) * k)
        transform.rotate(t.rotation)
        transform.scale(-1 if t.flip_h else 1, -1 if t.flip_v else 1)
        painter.setTransform(transform)
        w, h = p.width * k, p.height * k
        sw, sh = source.width(), source.height()
        visible = QRectF(t.crop_left * sw, t.crop_top * sh,
                         sw * (1 - t.crop_left - t.crop_right),
                         sh * (1 - t.crop_top - t.crop_bottom))
        painter.drawImage(QRectF(-w / 2, -h / 2, w, h), source, visible)
        painter.end()
        return layer

    def _on_live_change(self) -> None:
        """Glisser dans l'aperçu : seules les valeurs de l'inspecteur et le cadre suivent ;
        panneaux, timeline et aperçu sont remis à jour au lâcher."""
        self.preview.compare_button.setChecked(False)
        self.mark_dirty()
        self.inspector.refresh_values()
        self._update_preview_selection()
        if self.controller.live_preview:  # curseur de l'inspecteur : l'aperçu suit
            self._schedule_reload()

    def confirm_fit_canvas(self, media: MediaItem) -> None:
        """« Ajuster le cadre à ce média » : la toile prend la taille du média."""
        from montar.core import formats

        aspect, resolution, size = formats.format_for(media.width, media.height)
        before = self.project.format_label
        after = formats.label(aspect, size)
        box = QMessageBox(QMessageBox.Icon.Question, _("Ajuster le cadre"), _(
            "Ajuster le cadre à « {name} » ?\n\nLa toile passe de {before} à {after}. Les "
            "autres clips gardent leur réglage « Ajuster » et se replacent tout seuls "
            "(Ctrl+Z pour annuler).").format(name=media.name, before=before, after=after),
            parent=self)
        same_fps = not (media.kind == "video" and media.fps) or \
            min(formats.FRAME_RATES, key=lambda r: abs(r - media.fps)) == self.project.fps
        fps_box = None
        if not same_fps:
            from PyQt6.QtWidgets import QCheckBox

            fps_box = QCheckBox(_("Prendre aussi sa fréquence : {fps} i/s (projet : {now} "
                                  "i/s)").format(fps=round(media.fps), now=self.project.fps))
            box.setCheckBox(fps_box)
        ok = box.addButton(_("Ajuster le cadre"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(_("Annuler"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is ok:
            self.fit_canvas(media.id, fps_box is not None and fps_box.isChecked())

    def change_format(self) -> None:
        """Format de la toile (bouton de l'inspecteur du projet), taille libre comprise."""
        from montar.ui.dialogs.new_project import FormatDialog

        p = self.project
        dialog = FormatDialog(p.aspect, p.resolution, p.canvas_size, p.fps, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        aspect, resolution, size, fps = dialog.values()
        self.fit_banner.dismiss()
        self.controller.edit(_("Format du projet"),
                             lambda t: t.set_format(aspect, resolution, size, fps))

    def fit_canvas(self, media_id: str, with_fps: bool = False) -> None:
        self.fit_banner.dismiss()
        self.controller.edit(_("Ajuster le cadre"),
                             lambda t: t.fit_canvas_to(media_id, with_fps))

    def _offer_fit_canvas(self) -> None:
        """Premier média d'un projet vide qui n'a pas le format du projet : un bandeau
        propose d'adapter la toile."""
        clips = [c for c in self.project.clips if not c.is_text]
        if len(clips) != 1:  # pas encore de clip, ou le montage a commencé
            if clips or not self.fit_banner.isHidden():
                self.fit_banner.dismiss()
            return
        if self.fit_banner.offered:
            return
        media = self.project.find_media(clips[0].media_id)
        if media is None or media.kind not in ("video", "image") or not media.width:
            return
        cw, ch = self.project.canvas_size
        if abs(media.width / media.height - cw / ch) < 0.01:
            self.fit_banner.offered = True  # même proportions : rien à proposer
            return
        from montar.core import formats

        aspect, _r, size = formats.format_for(media.width, media.height)
        self.fit_banner.offer(media.id, media.name, formats.label(aspect, size))
