# SPDX-License-Identifier: GPL-3.0-or-later
"""Panneau « Audio » : ajouter du son (fichiers, voix off), régler le niveau de chaque piste
et retrouver les musiques et les sons du projet."""
from __future__ import annotations

from PyQt6.QtCore import QMimeData, Qt, pyqtSignal
from PyQt6.QtGui import QDrag
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from montar.core.project import MediaItem
from montar.core.timecode import seconds_to_short
from montar.i18n import _
from montar.ui.editor.controller import EditorController
from montar.ui.editor.controls import SliderRow, section
from montar.ui.editor.media_panel import MEDIA_MIME
from montar.ui.editor.mixer import Strip, track_level
from montar.ui.editor.panels import _Panel
from montar.ui.theme import theme
from montar.ui.theme.icons import icon
from montar.ui.widgets import button

_MEDIA = Qt.ItemDataRole.UserRole


class _SoundList(QListWidget):
    """Sons du projet : se glissent vers la timeline, un double-clic les y ajoute."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("SoundList")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)

    def fit(self) -> None:
        """Hauteur de tous les sons : c'est le panneau qui défile."""
        rows = sum(max(0, self.sizeHintForRow(i)) for i in range(self.count()))
        self.setFixedHeight(rows + 4)

    def startDrag(self, _actions) -> None:  # noqa: N802 - API Qt
        item = self.currentItem()
        if item is None:
            return
        mime = QMimeData()
        mime.setData(MEDIA_MIME, item.data(_MEDIA).id.encode())
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class AudioPanel(_Panel):
    importRequested = pyqtSignal()
    voiceOverRequested = pyqtSignal()
    addRequested = pyqtSignal(object)  # MediaItem
    cutTailRequested = pyqtSignal()

    def __init__(self, controller: EditorController) -> None:
        super().__init__(_("Audio"), scroll=True)
        self.controller = controller
        row = QHBoxLayout()
        row.setSpacing(6)
        self.import_button = button(_("Importer"), "tonal", "plus",
                                    tooltip=_("Importer des musiques ou des sons"))
        self.import_button.clicked.connect(self.importRequested)
        self.voice_button = button(_("Voix off"), "tonal", "mic",
                                   tooltip=_("Enregistrer sa voix à la tête de lecture"))
        self.voice_button.clicked.connect(self.voiceOverRequested)
        row.addWidget(self.import_button, 1)
        row.addWidget(self.voice_button, 1)
        self.body.addLayout(row)

        self.tail_box = QFrame()
        self.tail_box.setObjectName("WarningBox")
        tl = QVBoxLayout(self.tail_box)
        tl.setContentsMargins(12, 10, 12, 10)
        self.tail_label = self.hint("")
        self.tail_button = button(_("Couper à la fin de la vidéo"), "secondary", "scissors")
        self.tail_button.clicked.connect(self.cutTailRequested)
        tl.addWidget(self.tail_label)
        tl.addWidget(self.tail_button)
        self.body.addWidget(self.tail_box)

        self.body.addWidget(section(_("PISTES")))
        self.levels_hint = self.hint(_("Le volume de chaque piste apparaîtra ici dès qu'un "
                                       "clip aura du son."))
        self.body.addWidget(self.levels_hint)
        self._levels_box = QVBoxLayout()
        self._levels_box.setSpacing(8)
        self.body.addLayout(self._levels_box)
        self.levels: dict[str, SliderRow] = {}  # piste → volume
        self.mutes: dict[str, QWidget] = {}
        self.strips: dict[str, Strip] = {}
        self.peaks_for = lambda _path: None  # formes d'onde (fournies par l'éditeur)
        self.duck = QCheckBox(_("Baisser la musique pendant les voix"))
        self.duck.setToolTip(_("Les sons des autres pistes s'effacent quand la piste de voix "
                               "parle"))
        self.duck.clicked.connect(self._set_duck)
        self.body.addWidget(self.duck)
        self.clean = QCheckBox(_("Nettoyer les voix"))
        self.clean.setToolTip(_("Réduit le souffle et égalise le volume des pistes de voix"))
        self.clean.clicked.connect(self._set_clean)
        self.body.addWidget(self.clean)
        self.voice_hint = self.hint(_("Une piste contient des voix ? Cliquez sur sa note de "
                                      "musique : la musique pourra baisser dessous."))
        self.body.addWidget(self.voice_hint)

        self.body.addWidget(section(_("SONS DU PROJET")))
        self.empty = self.hint(_("Aucun son importé. Glissez ici une musique, ou utilisez "
                                 "« Importer »."))
        self.body.addWidget(self.empty)
        self.sounds = _SoundList()
        self.sounds.setToolTip(_("Glissez un son vers la timeline, ou double-cliquez dessus"))
        self.sounds.itemDoubleClicked.connect(
            lambda item: self.addRequested.emit(item.data(_MEDIA)))
        self.body.addWidget(self.sounds)
        self.body.addStretch()
        self._shown_tracks: list[tuple] = []
        self._shown_sounds: list[tuple] = []
        controller.changed.connect(self.refresh)
        self.refresh()

    # --- contenu -----------------------------------------------------------------------

    def _sounding_tracks(self) -> list:
        """Pistes qui portent au moins un clip sonore, dans l'ordre de la timeline."""
        project = self.controller.project
        with_sound = set()
        for clip in project.clips:
            media = project.find_media(clip.media_id) if clip.media_id else None
            if media is not None and (media.kind == "audio" or media.has_audio):
                with_sound.add(clip.track_id)
        return [t for t in project.tracks if t.id in with_sound]

    def refresh(self) -> None:
        project, timeline = self.controller.project, self.controller.timeline
        end, tail = timeline.sound_tail()
        self.tail_box.setVisible(bool(tail))
        if tail:
            extra = (max(c.end for c in tail) - end) / project.fps
            self.tail_label.setText(_("Le son dépasse la dernière image de {t} : le film "
                                      "finira sur un écran noir.").format(
                                          t=seconds_to_short(extra)))
        tracks = self._sounding_tracks()
        labels = timeline.track_labels()
        shown = [(t.id, t.name, labels.get(t.id, ""), t.locked) for t in tracks]
        if shown != self._shown_tracks:
            self._shown_tracks = shown
            self._build_levels(tracks, labels)
        clips = {t.id: timeline.clips_on(t.id) for t in tracks}
        for t in tracks:
            self.strips[t.id].show_track(
                t, len(clips[t.id]), t.kind == "audio" and not t.voice
                and any(o.voice for o in tracks) and all(c.audio.duck for c in clips[t.id]))
        self.levels_hint.setVisible(not tracks)
        voices = {t.id for t in tracks if t.voice}
        others = self._music_clips()
        self.duck.setVisible(bool(voices) and bool(others))
        self.duck.setChecked(bool(others) and all(c.audio.duck for c in others))
        spoken = self._voice_clips()
        self.clean.setVisible(bool(spoken))
        self.clean.setChecked(bool(spoken) and all(
            c.audio.denoise > 0 and c.audio.normalize for c in spoken))
        self.voice_hint.setVisible(bool(others) and not voices)
        self._refresh_sounds()

    def _build_levels(self, tracks: list, labels: dict[str, str]) -> None:
        while self._levels_box.count():
            widget = self._levels_box.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self.levels, self.mutes, self.strips = {}, {}, {}
        for t in tracks:
            strip = Strip(t, labels.get(t.id, ""))
            strip.volumeMoved.connect(lambda v, tid=t.id: self._set_volume(tid, v))
            strip.muteToggled.connect(lambda on, tid=t.id: self._set_muted(tid, on))
            strip.voiceToggled.connect(lambda on, tid=t.id: self._set_voice(tid, on))
            self._levels_box.addWidget(strip)
            self.strips[t.id] = strip
            self.levels[t.id], self.mutes[t.id] = strip.row, strip.mute

    def _refresh_sounds(self) -> None:
        used = {c.media_id for c in self.controller.project.clips}
        sounds = [m for m in self.controller.project.visible_media() if m.kind == "audio"]
        sounds.sort(key=lambda m: m.group != "music")  # musiques d'abord
        shown = [(id(m), m.name, m.group, m.id in used) for m in sounds]
        if shown == self._shown_sounds:
            return
        self._shown_sounds = shown
        self.sounds.clear()
        for m in sounds:
            self.sounds.addItem(self._sound_item(m, m.id in used))
        self.sounds.setVisible(bool(sounds))
        self.empty.setVisible(not sounds)
        self.sounds.fit()

    def _sound_item(self, media: MediaItem, used: bool) -> QListWidgetItem:
        details = [_("Musique") if media.group == "music" else _("Son"),
                   seconds_to_short(media.duration)]
        if used:
            details.append(_("dans le montage"))
        item = QListWidgetItem(icon("music", theme().palette.forest),
                               f"{media.name}\n{' · '.join(details)}")
        item.setData(_MEDIA, media)
        return item

    def showEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().showEvent(event)
        self.sounds.fit()  # (hauteurs connues seulement une fois affiché)

    # --- réglages ----------------------------------------------------------------------

    def _music_clips(self) -> list:
        """Clips des pistes audio qui ne sont pas des pistes de voix."""
        project = self.controller.project
        tracks = {t.id for t in project.tracks
                  if t.kind == "audio" and not t.voice and not t.locked}
        return [c for c in project.clips if c.track_id in tracks]

    def _voice_clips(self) -> list:
        project = self.controller.project
        tracks = {t.id for t in project.tracks if t.voice and not t.locked}
        return [c for c in project.clips if c.track_id in tracks]

    def _set_clean(self, on: bool) -> None:
        ids = [c.id for c in self._voice_clips()]

        def change(t):
            for clip_id in ids:
                audio = t.clip(clip_id).audio
                audio.denoise = 0.5 if on else 0.0
                audio.normalize = on
        self.controller.edit(_("Nettoyer les voix"), change)

    def _set_voice(self, track_id: str, on: bool) -> None:
        self.controller.edit(_("Piste de voix"),
                             lambda t: setattr(t.track(track_id), "voice", on))

    def show_levels(self, frame: int, playing: bool) -> None:
        """Niveau de chaque piste à la tête de lecture, pendant la lecture."""
        if not self.isVisible():
            return
        project = self.controller.project
        for track in project.tracks:
            strip = self.strips.get(track.id)
            if strip is not None:
                strip.meter.set_level(track_level(project, track, frame, self.peaks_for)
                                      if playing else 0.0)

    def set_step(self, step: str) -> None:
        self.title.setText(_("Mixage") if step == "sound" else _("Audio"))

    def _set_volume(self, track_id: str, value: float) -> None:
        self.controller.edit(_("Volume de la piste"),
                             lambda t: setattr(t.track(track_id), "volume", value / 100),
                             merge=(track_id, "volume"))

    def _set_muted(self, track_id: str, on: bool) -> None:
        self.controller.edit(_("Couper le son de la piste") if on
                             else _("Remettre le son de la piste"),
                             lambda t: setattr(t.track(track_id), "muted", on))

    def _set_duck(self, on: bool) -> None:
        ids = [c.id for c in self._music_clips()]

        def change(t):
            for clip_id in ids:
                t.clip(clip_id).audio.duck = on
        self.controller.edit(_("Baisser la musique pendant les voix"), change)
