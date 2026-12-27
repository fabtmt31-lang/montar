# SPDX-License-Identifier: GPL-3.0-or-later
"""Panneau de la timeline : barre d'outils + vue multipiste."""
from __future__ import annotations

import math
from collections.abc import Callable

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QMenu, QSlider, QVBoxLayout, QWidgetAction

from montar.i18n import _
from montar.ui.editor.controller import EditorController
from montar.ui.editor.controls import SliderRow
from montar.ui.timeline.view import MAX_PPS, MIN_PPS, TimelineView
from montar.ui.widgets import ElidedLabel, button, set_icon

_SLIDER_STEPS = 1000


class TimelinePanel(QFrame):
    voiceOverRequested = pyqtSignal()
    importRequested = pyqtSignal()
    titleRequested = pyqtSignal()
    effectsRequested = pyqtSignal()
    settingsRequested = pyqtSignal(str)  # réglages du clip : thème à ouvrir
    mergeRequested = pyqtSignal()  # unifier les clips sélectionnés (rendu par la page)
    maximizeToggled = pyqtSignal(bool)  # timeline sur toute la hauteur de l'écran de montage
    detachToggled = pyqtSignal(bool)  # timeline dans une fenêtre à part (autre écran)

    def __init__(self, controller: EditorController,
                 thumbnail_for: Callable[[str], str | None],
                 peaks_for: Callable[[str], bytes | None]) -> None:
        super().__init__()
        self.setObjectName("TimelinePanel")
        self.controller = controller
        self.step = "edit"
        self.has_drawer = True
        self._shown: tuple | None = None  # contenu de la barre : libellés recalculés s'il change
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("TimelineBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(10, 4, 12, 4)
        bl.setSpacing(4)
        # à gauche : ajouter ; au milieu : ce qu'on peut faire du clip choisi ; à droite :
        # l'affichage. Les libellés s'effacent quand la largeur manque (info-bulles gardées).
        self.add_track_button = button("", "ghost", "plus", tooltip=_(
            "Ajouter un fichier, un titre ou une piste"))
        menu = QMenu(self.add_track_button)
        menu.addAction(_("Importer des fichiers…"), self.importRequested.emit)
        menu.addAction(_("Un titre"), self.titleRequested.emit)
        menu.addSeparator()
        menu.addAction(_("Piste vidéo"), lambda: self._add_track("video"))
        menu.addAction(_("Piste audio"), lambda: self._add_track("audio"))
        self.add_track_button.setMenu(menu)
        self.voice_button = button("", "ghost", "mic", tooltip=_("Enregistrer une voix off"))
        self.voice_button.clicked.connect(self.voiceOverRequested)
        self.marker_button = button("", "ghost", "bookmark",
                                    tooltip=_("Ajouter / retirer un marqueur (M) — Ctrl+← / "
                                              "Ctrl+→ : marqueur précédent / suivant"))
        self.marker_button.clicked.connect(self.toggle_marker)
        self.range_button = button("", "ghost", "brackets", tooltip=_(
            "Sélectionner une partie d'un clip en glissant (ou Maj + glisser, ou I / O)"))
        self.range_button.setCheckable(True)
        self.range_button.setProperty("variant", "toggle")
        self.range_button.toggled.connect(self._set_range_tool)
        self.curve_button = button("", "toggle", "activity", tooltip=_(
            "Courbe de volume : cliquez sur la ligne d'un clip pour poser un point, glissez-le "
            "vers le haut ou le bas"))
        self.curve_button.setCheckable(True)
        self.curve_button.toggled.connect(self._set_curves)
        for b in (self.add_track_button, self.voice_button, self.marker_button,
                  self.range_button, self.curve_button):
            bl.addWidget(b)
        bl.addStretch(1)
        self.actions = self._build_actions()
        bl.addWidget(self.actions)
        bl.addStretch(1)
        self._labels = [
            (self.add_track_button, _("Ajouter")), (self.curve_button, _("Courbe de volume")),
            (self.split_button, _("Couper")), (self.speed_button, _("Vitesse")),
            (self.volume_button, _("Volume")), (self.fade_button, _("Fondu")),
            (self.effects_button, _("Effets")), (self.color_button, _("Couleur")),
            (self.merge_button, _("Unifier")), (self.isolate_button, _("Isoler")),
            (self.settings_button, _("Réglages")),
        ]
        self._labelled = True
        self._bar = bar
        self.magnet = button("", "ghost", "magnet", tooltip=_("Magnétisme"))
        self.magnet.setCheckable(True)
        self.magnet.setChecked(True)
        self.magnet.setProperty("variant", "toggle")
        self.magnet.toggled.connect(self._set_snap)
        bl.addWidget(self.magnet)
        zoom_out = button("", "ghost", "zoom-out", tooltip=_("Dézoomer (Ctrl + molette)"))
        zoom_in = button("", "ghost", "zoom-in", tooltip=_("Zoomer (Ctrl + molette)"))
        fit = button("", "ghost", "move-horizontal", tooltip=_("Ajuster à la fenêtre"))
        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(0, _SLIDER_STEPS)
        self.zoom_slider.setFixedWidth(120)
        bl.addWidget(zoom_out)
        bl.addWidget(self.zoom_slider)
        bl.addWidget(zoom_in)
        bl.addWidget(fit)
        self.maximize_button = button("", "ghost", "maximize",
                                      tooltip=_("Agrandir la timeline (voir toutes les pistes)"))
        self.maximize_button.setCheckable(True)
        self.maximize_button.toggled.connect(self._maximize_toggled)
        self.detach_button = button("", "ghost", "external-link",
                                    tooltip=_("Ouvrir la timeline dans une fenêtre séparée"))
        self.detach_button.setCheckable(True)
        self.detach_button.toggled.connect(self._detach_toggled)
        bl.addWidget(self.maximize_button)
        bl.addWidget(self.detach_button)
        layout.addWidget(bar)

        self.view = TimelineView(controller, thumbnail_for, peaks_for)
        layout.addWidget(self.view, 1)
        self.isolate_button.clicked.connect(self.view.isolate_range)
        self.view.rangeChanged.connect(self._update_buttons)
        zoom_out.clicked.connect(lambda: self.view.set_zoom(self.view.pps / 1.5))
        zoom_in.clicked.connect(lambda: self.view.set_zoom(self.view.pps * 1.5))
        fit.clicked.connect(self.view.zoom_to_fit)
        self.zoom_slider.valueChanged.connect(self._slider_zoom)
        self.view.zoomChanged.connect(self._sync_slider)
        controller.selectionChanged.connect(lambda _id: self._update_buttons())
        controller.changed.connect(self._update_buttons)
        self._sync_slider(self.view.pps)
        self._show_labels(True)
        self.set_step("edit")

    # --- actions sur le clip choisi ----------------------------------------------------

    def _build_actions(self) -> QFrame:
        """Barre sombre : le clip choisi et ce qu'on peut en faire."""
        bar = QFrame()
        bar.setObjectName("ClipActions")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 3, 4, 3)
        layout.setSpacing(2)
        self.clip_name = ElidedLabel("", "clip-name", Qt.TextElideMode.ElideMiddle)
        self.clip_name.setMaximumWidth(170)
        layout.addWidget(self.clip_name)
        layout.addSpacing(4)

        def action(icon: str, tooltip: str, slot=None):
            b = button("", "on-dark", tooltip=tooltip)
            set_icon(b, icon, "hero_text", 18)
            if slot is not None:
                b.clicked.connect(slot)
            layout.addWidget(b)
            return b

        self.split_button = action("scissors", _("Couper (S)"), self.split)
        self.speed_button = action("gauge", _("Vitesse du clip"))
        self.speed_button.setMenu(self._speed_menu())
        self.volume_button = action("volume-2", _("Volume du clip"))
        self.volume_button.setMenu(self._volume_menu())
        self.fade_button = action("blend", _("Fondu du son ou de l'image"))
        self.fade_button.setMenu(self._fade_menu())
        self.effects_button = action("sparkles", _("Effets du clip"),
                                     self.effectsRequested.emit)
        self.color_button = action("contrast", _("Couleur du clip"),
                                   lambda: self.settingsRequested.emit("color"))
        self.merge_button = action("link", _(
            "Unifier les clips sélectionnés en un seul (Ctrl+J) — sélection : Ctrl + clic ou "
            "rectangle tracé à la souris"), self.merge)
        self.isolate_button = action("square-split-horizontal",
                                     _("Couper le clip aux bornes de la sélection"))
        self.settings_button = action("sliders-horizontal", _(
            "Afficher les réglages du clip (Tab ou double-clic sur un clip)"))
        self.settings_button.setCheckable(True)
        self.delete_button = action("trash-2", _("Supprimer (Suppr)"),
                                    lambda: self.delete(ripple=False))
        self.more_button = action("ellipsis", _("Autres actions"))
        more = QMenu(self.more_button)
        more.aboutToShow.connect(lambda: self._fill_more(more))
        self.more_button.setMenu(more)
        return bar

    def _fill_more(self, menu: QMenu) -> None:
        menu.clear()
        clip = self.controller.selected_clip()
        if clip is not None:
            self.view.fill_clip_menu(menu, clip, self.view.playhead)

    def _speed_menu(self) -> QMenu:
        menu = QMenu(self)
        for speed in (0.25, 0.5, 1.0, 1.5, 2.0, 4.0):
            text = _("Normale") if speed == 1.0 else f"× {speed:g}".replace(".", ",")
            item = menu.addAction(text, lambda s=speed: self._set_speed(s))
            item.setCheckable(True)
            item.setData(speed)
        menu.addSeparator()
        menu.addAction(_("Autre vitesse…"), lambda: self.settingsRequested.emit("speed"))

        def check() -> None:
            clip = self.controller.selected_clip()
            for item in menu.actions():
                if item.data() is not None:
                    item.setChecked(clip is not None and clip.speed == item.data())
        menu.aboutToShow.connect(check)
        return menu

    def _set_speed(self, speed: float) -> None:
        clip = self.controller.selected_clip()
        if clip is not None:
            self.controller.edit(_("Vitesse"), lambda t: t.set_speed(clip.id, speed))

    def _volume_menu(self) -> QMenu:
        """Volume des clips choisis, sans ouvrir les réglages."""
        menu = QMenu(self)
        row = SliderRow(_("Volume du clip"), 0, 200, lambda v: f"{v:.0f} %", default=100)
        row.setContentsMargins(12, 4, 12, 4)
        row.setMinimumWidth(240)

        def change(value: float) -> None:
            ids = tuple(c.id for c in self.controller.selected_clips()
                        if not self.controller.timeline.track(c.track_id).locked)

            def apply(t) -> None:
                for clip_id in ids:
                    t.clip(clip_id).volume = value / 100
            if ids:
                self.controller.edit(_("Volume"), apply, merge=(ids, "volume"))
        row.moved.connect(change)
        action = QWidgetAction(menu)
        action.setDefaultWidget(row)
        menu.addAction(action)
        self.volume_row = row

        def show() -> None:
            clip = self.controller.selected_clip()
            if clip is not None:
                row.set_value(clip.volume * 100)
        menu.aboutToShow.connect(show)
        return menu

    def _fade_menu(self) -> QMenu:
        menu = QMenu(self)
        for name, title in (("fade_in", _("Fondu d'entrée")),
                            ("fade_out", _("Fondu de sortie"))):
            sub = menu.addMenu(title)
            for seconds in (0, 0.5, 1, 2, 4):
                text = _("Aucun") if not seconds else f"{seconds:g} s".replace(".", ",")
                sub.addAction(text, lambda n=name, s=seconds, t=title: self.set_fade(n, s, t))
        return menu

    def set_fade(self, name: str, seconds: float, title: str = "") -> None:
        frames = round(seconds * self.controller.project.fps)
        ids = [c.id for c in self.controller.selected_clips()]

        def apply(t) -> None:
            for clip_id in ids:
                clip = t.clip(clip_id)
                setattr(clip, name, min(frames, clip.duration // 2))
        if ids:
            self.controller.edit(title or _("Fondu"), apply)

    def set_step(self, step: str) -> None:
        """Étape de montage : outils proposés pour le clip et hauteur des pistes."""
        self.step = step
        sound = step == "sound"
        self.view.set_step("sound" if sound else "edit")
        self.curve_button.setVisible(sound)
        self.marker_button.setVisible(not sound)
        self.range_button.setVisible(not sound)
        self.curve_button.setChecked(sound)
        self._update_buttons()

    def _set_curves(self, on: bool) -> None:
        self.view.show_curves = on
        self.view.viewport().update()

    # --- largeur ------------------------------------------------------------------------

    def _show_labels(self, on: bool) -> None:
        self._labelled = on
        for b, text in self._labels:
            b.setText(text if on else "")
            b.setProperty("labelled", on)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.fit_labels(self.width())

    def fit_labels(self, width: int) -> None:
        """Libellés si la barre complète tient dans `width`, icônes seules sinon."""
        if not self._labelled:
            self._show_labels(True)
        layout = self._bar.layout()
        layout.invalidate()
        self.actions.layout().invalidate()
        self.actions.updateGeometry()  # sinon la barre garde l'ancienne largeur en mémoire
        if self._bar.sizeHint().width() > width:
            self._show_labels(False)

    def _maximize_toggled(self, on: bool) -> None:
        set_icon(self.maximize_button, "minimize" if on else "maximize", "ink", 20)
        self.maximize_button.setToolTip(_("Réduire la timeline") if on else
                                        _("Agrandir la timeline (voir toutes les pistes)"))
        self.maximizeToggled.emit(on)

    def _detach_toggled(self, on: bool) -> None:
        set_icon(self.detach_button, "panel-bottom" if on else "external-link", "ink", 20)
        self.detach_button.setToolTip(_("Remettre la timeline dans l'écran de montage") if on
                                      else _("Ouvrir la timeline dans une fenêtre séparée"))
        self.maximize_button.setVisible(not on)
        self.detachToggled.emit(on)

    def set_maximized(self, on: bool) -> None:
        self.maximize_button.setChecked(on)

    def set_detached(self, on: bool) -> None:
        self.detach_button.setChecked(on)

    # zoom logarithmique : le curseur couvre MIN_PPS → MAX_PPS
    def _slider_zoom(self, value: int) -> None:
        ratio = value / _SLIDER_STEPS
        self.view.set_zoom(MIN_PPS * (MAX_PPS / MIN_PPS) ** ratio)

    def _sync_slider(self, pps: float) -> None:
        value = round(math.log(pps / MIN_PPS) / math.log(MAX_PPS / MIN_PPS) * _SLIDER_STEPS)
        self.zoom_slider.blockSignals(True)
        self.zoom_slider.setValue(value)
        self.zoom_slider.blockSignals(False)

    def _set_snap(self, on: bool) -> None:
        self.view.snap = on

    def _set_range_tool(self, on: bool) -> None:
        self.view.range_tool = on

    def _update_buttons(self) -> None:
        selected = self.controller.selected_clips()
        clip = self.controller.selected_clip()
        project = self.controller.project
        media = project.find_media(clip.media_id) if clip is not None and clip.media_id else None
        splittable = bool(self.controller.timeline.clips_at(self.view.playhead))
        several = len(selected) > 1
        on_audio = clip is not None and self.controller.timeline.track(
            clip.track_id).kind == "audio"
        sounds = media is not None and media.kind != "image" and (media.has_audio
                                                                  or media.kind == "audio")
        moving = media is not None and media.kind != "image"
        picture = media is not None and media.kind != "audio" and not on_audio
        step = self.step
        if several:
            self.clip_name.setText(_("{n} clips").format(n=len(selected)))
        elif clip is None:
            self.clip_name.setText("")
        elif clip.is_text:
            self.clip_name.setText(clip.text.content.split("\n")[0] or _("Texte"))
        else:
            self.clip_name.setText(media.name if media is not None else _("Clip"))
        ranged = self.view.valid_range() is not None
        for widget, on in (
            (self.clip_name, clip is not None),
            (self.split_button, splittable or clip is not None),
            (self.speed_button, moving and not several and step in ("edit", "dress")),
            (self.volume_button, sounds and step != "image"),
            (self.fade_button, clip is not None and step == "sound"),
            (self.effects_button, picture and not several and step != "sound"),
            (self.color_button, picture and not several and step == "image"),
            (self.merge_button, several),
            (self.isolate_button, ranged),
            (self.settings_button, clip is not None and self.has_drawer),
            (self.delete_button, clip is not None),
            (self.more_button, clip is not None),
        ):
            widget.setVisible(on)
        self.split_button.setEnabled(splittable or clip is not None)
        self.merge_button.setEnabled(several)
        self.isolate_button.setEnabled(ranged)
        self.delete_button.setEnabled(clip is not None)
        shown = (splittable or clip is not None, clip is not None, several, ranged, moving,
                 sounds, picture, step, self.has_drawer, self.clip_name.full_text())
        self.actions.setVisible(shown[0])
        if shown != self._shown:
            self._shown = shown
            self.fit_labels(self.width())

    def set_has_drawer(self, on: bool) -> None:
        """Réglages épinglés en colonne : le bouton qui les ouvre n'a plus lieu d'être."""
        self.has_drawer = on
        self._update_buttons()

    def _add_track(self, kind: str) -> None:
        self.controller.edit(_("Ajouter une piste"), lambda t: t.add_track(kind))

    # --- actions (aussi appelées par les raccourcis clavier) -------------------------

    def split(self) -> None:
        playhead = self.view.playhead
        selected = self.controller.selected
        clip = self.controller.selected_clip()
        target = selected if clip is not None and clip.start < playhead < clip.end else None
        self.controller.edit(_("Couper"), lambda t: t.split_at(playhead, target))

    def delete(self, ripple: bool = False) -> None:
        gap = self.view.selected_gap
        if gap is not None and not self.controller.selection:
            self.view.close_gap(gap[0], gap[1])
            return
        ids = [c.id for c in self.controller.selected_clips()]
        if not ids:
            return
        label = _("Supprimer et refermer l'espace") if ripple else _("Supprimer")

        self.controller.edit(label, lambda t: t.delete_many(ids, ripple=ripple))

    def duplicate(self) -> None:
        ids = [c.id for c in self.controller.selected_clips()]
        if not ids:
            return
        copies = self.controller.edit(_("Dupliquer"), lambda t: t.duplicate_many(ids))
        if copies:
            self.controller.select_many([c.id for c in copies])

    def copy(self) -> None:
        self.controller.copy_selection()

    def cut(self) -> None:
        if self.controller.copy_selection():
            ids = [c.id for c in self.controller.clipboard]
            self.controller.edit(_("Couper les clips"),
                                 lambda t: t.delete_many(ids))

    def paste(self, frame: int | None = None) -> None:
        clips = self.controller.clipboard
        if not clips:
            return
        at = self.view.playhead if frame is None else frame
        pasted = self.controller.edit(_("Coller"), lambda t: t.paste(clips, at))
        if pasted:
            self.controller.select_many([c.id for c in pasted])

    def paste_settings(self) -> None:
        source = self.controller.settings_source
        ids = [c.id for c in self.controller.selected_clips()]
        if source is None or not ids:
            return
        self.controller.edit(_("Coller les réglages"),
                             lambda t: t.paste_settings(source, ids))

    def merge(self) -> None:
        if len(self.controller.selection) > 1:
            self.mergeRequested.emit()

    def toggle_marker(self) -> None:
        frame = self.view.playhead
        self.controller.edit(_("Marqueur"), lambda t: t.toggle_marker(frame))

    def go_to_marker(self, direction: int) -> None:
        marker = self.controller.timeline.adjacent_marker(self.view.playhead, direction)
        if marker is not None:
            self.view.set_playhead(marker.frame, follow=True)
            self.view.seekRequested.emit(marker.frame)

    def set_playhead(self, frame: int, follow: bool = False) -> None:
        self.view.set_playhead(frame, follow)
        self._update_buttons()
