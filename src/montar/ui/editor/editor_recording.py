# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage. Enregistrement de l'écran et de la webcam, jusqu'à la pose des clips.

Méthodes de `EditorPage`, rangées à part : elles utilisent ses attributs."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PyQt6.QtCore import QRect, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QMessageBox,
)

from montar.core.project import (
    MediaItem,
)
from montar.i18n import _
from montar.media import recorder as recorder_module
from montar.media.recorder import Finisher, Recorder, pick_window, session_problem
from montar.ui.dialogs.recorder import (
    COUNTDOWN,
    CaptureHighlight,
    RecorderDialog,
    RecordingBar,
    RegionSelector,
    logical_rect,
    physical_region,
)

log = logging.getLogger(__name__)


class RecordingActions:
    def open_recorder(self) -> None:
        problem = session_problem()
        if problem:
            QMessageBox.information(self, _("Enregistrer l'écran"),
                                    _("Enregistrement impossible : {why}.").format(why=_(problem)))
            return
        if self._recorder is not None or self.project.media_dir is None:
            return
        dialog = RecorderDialog(self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        options = dialog.options()
        screen = dialog.chosen_screen()
        dialog.deleteLater()  # une fenêtre gardée à chaque enregistrement s'accumulait
        if not accepted:
            return
        area = screen.geometry() if screen is not None else None  # signalée avant le début
        if options.source == "region":  # zone dessinée à la souris sur l'écran choisi
            selector = RegionSelector(screen) if screen is not None else None
            rect = selector.select() if selector is not None else None
            if selector is not None:
                selector.deleteLater()
            if rect is None:
                return
            options.region = physical_region(screen, rect)
            area = rect.translated(screen.geometry().topLeft())
        elif options.source == "window" and recorder_module.ON_WINDOWS:
            if not options.window_title:
                return
            found = recorder_module.window_rect(options.window_title)
            area = logical_rect(found) if found is not None else None
        elif options.source == "window":  # X11 : un clic sur la fenêtre à filmer
            options.window_id, found = pick_window()
            if not options.window_id:
                return
            area = QRect(*found) if found is not None else None
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        target = self.project.media_dir / f"{_('Enregistrement')} {stamp}.mp4"
        self.start_recording(options, target, area=area)

    def start_recording(self, options, target: Path, countdown: int = COUNTDOWN,
                        area: QRect | None = None) -> None:
        """Compte à rebours (la zone filmée clignote), puis enregistrement."""
        self._recorder = Recorder(options, target)
        self._record_bar = RecordingBar()
        self._record_bar.stopRequested.connect(self.stop_recording)
        self._record_bar.countdownFinished.connect(self._begin_recording)
        self.window().showMinimized()
        self._highlight = CaptureHighlight(area) if area is not None and countdown > 0 \
            else None
        if self._highlight is not None:
            self._highlight.start()
        # ffmpeg démarre dès maintenant : la webcam s'ouvre pendant le compte à rebours, ce
        # qui est filmé avant la fin du compte à rebours est jeté
        self._camera_deadline = 0.0
        self._recorder.start(delay=countdown)
        self._record_timer.start()
        self._record_bar.start_countdown(countdown)

    CAMERA_WAIT = 20.0  # secondes d'attente au plus d'une webcam lente à s'ouvrir

    def _begin_recording(self) -> None:
        recorder = self._recorder
        if recorder is None or recorder.started:
            return
        if not recorder.camera_ready and recorder.running:
            # webcam pas encore prête : l'enregistrement attend ses premières images
            if not self._camera_deadline:
                self._camera_deadline = time.monotonic() + self.CAMERA_WAIT
                self._record_bar.set_waiting()
            if time.monotonic() < self._camera_deadline:
                QTimer.singleShot(50, self._begin_recording)
                return
        highlight, self._highlight = getattr(self, "_highlight", None), None
        if highlight is not None:  # surtout pas dans la vidéo
            highlight.close()
            highlight.deleteLater()
            QApplication.processEvents()
        recorder.begin()

    def _poll_recording(self) -> None:
        recorder = self._recorder
        if recorder is None:
            self._record_timer.stop()
            return
        if not recorder.running:  # ffmpeg s'est arrêté seul (source introuvable…)
            self.stop_recording()
            return
        if recorder.started:
            self._record_bar.set_elapsed(recorder.elapsed)

    def stop_recording(self) -> None:
        recorder, self._recorder = self._recorder, None
        self._record_timer.stop()
        highlight, self._highlight = getattr(self, "_highlight", None), None
        if highlight is not None:  # arrêt pendant le compte à rebours
            highlight.close()
            highlight.deleteLater()
        if self._record_bar is not None:
            self._record_bar.close()
            self._record_bar.deleteLater()
            self._record_bar = None
        window = self.window()
        window.showNormal()
        window.raise_()
        window.activateWindow()
        if recorder is None:
            return
        if not recorder.started and recorder.running:  # arrêt pendant le compte à rebours
            recorder.cancel()
            return
        seconds = recorder.elapsed
        if recorder.stop() and recorder.options.processed and recorder.webcam:
            # fond de la webcam flouté ou effacé : détourage puis webcam traitée, en tâche
            # de fond
            self._recording_job = True
            self._export_job = Finisher(recorder.options, recorder.target, seconds,
                                        masks_ready=recorder.masks_ready,
                                        webcam=recorder.webcam)
            self._export_settings = None
            self._export_started = time.monotonic()
            self._export_job.start()
            self._export_timer.start()
            self.export_button.setEnabled(False)
            self._update_jobs()
        elif recorder.error == "":
            self.import_recording(recorder.target, recorder.layer, recorder.webcam)
            self.recordingFinished.emit(str(recorder.target))
        else:
            self.recordingFinished.emit("")
            QMessageBox.warning(self, _("Enregistrer l'écran"),
                                _("L'enregistrement a échoué : {error}").format(
                                    error=recorder.error))

    def _recording_finished(self, job) -> None:
        self.import_recording(job.target, job.layer, job.webcam)
        self.recordingFinished.emit(str(job.target))
        if job.error and not job.cancelled:
            QMessageBox.warning(self, _("Enregistrer l'écran"), _(
                "Le fond de la webcam n'a pas pu être traité : {error}. La webcam a été "
                "gardée telle qu'elle a été filmée.").format(error=job.error))

    def import_recording(self, screen: Path, layer: Path | None, webcam: dict) -> None:
        """Importe un enregistrement : l'écran seul, ou l'écran et sa webcam (deux médias
        liés, la webcam cachée du panneau Médias)."""
        if layer is None or not webcam or not layer.exists():
            self.import_files([str(screen)])
            return
        self._recording_pending[str(layer)] = (str(screen), webcam)
        self._recording_screens[str(screen)] = None
        self.import_files([str(screen), str(layer)])

    def _place_recording(self, screen: MediaItem | None, thumb: str | None,
                         camera: MediaItem, webcam: dict) -> None:
        if screen is None:  # l'écran n'a pas pu être importé : la webcam seule
            self._add_media(camera, None)
            return
        if thumb:
            self.thumbnails[screen.path] = thumb
        camera.role = "webcam"
        screen.webcam = {"media": camera.id, **webcam}
        self._ensure_derived(screen)
        self._ensure_derived(camera)

        def add(t):
            t.project.media.append(screen)
            t.project.media.append(camera)

        self.controller.edit(_("Importer {name}").format(name=screen.name), add)
