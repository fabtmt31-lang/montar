# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage. Export de la vidéo, d'une image ou du son ; finition et scopes.

Méthodes de `EditorPage`, rangées à part : elles utilisent ses attributs."""
from __future__ import annotations

import copy
import dataclasses
import logging
import time
from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices, QImage
from PyQt6.QtWidgets import (
    QDialog,
    QMessageBox,
)

from montar.core import subtitles
from montar.core.project import (
    EXPORT_DIR,
)
from montar.engine.base import lut_path, timeline_spec
from montar.engine.export import IMAGE_FORMATS, ExportSettings, human_size, retime
from montar.engine.master_job import MasteredExport
from montar.engine.mastering import apply_master
from montar.i18n import _
from montar.ui.dialogs.export import ExportDialog
from montar.ui.dialogs.master_report import MasterReportDialog
from montar.ui.editor.finition import FinitionDialog
from montar.ui.editor.scopes import ScopesWindow

log = logging.getLogger(__name__)


class ExportActions:
    def open_export(self, fmt: str | None = None) -> None:
        if self._export_job is not None:
            QMessageBox.information(self, _("Exporter la vidéo"),
                                    _("Un export est déjà en cours."))
            return
        length = self.controller.timeline.length()

        def cut_sound() -> int:
            self.timeline.view.cut_sound_tail()
            return self.controller.timeline.length()

        if length == 0:
            QMessageBox.information(self, _("Exporter la vidéo"),
                                    _("La timeline est vide : ajoutez des médias avant "
                                      "d'exporter."))
            return
        pending = self.modules.pending_sources()
        if pending or self.modules.jobs.jobs or self._copies:
            QMessageBox.information(
                self, _("Exporter la vidéo"),
                _("Des calculs sont en cours (copie des médias ou timelapse). L'export sera "
                  "possible dès qu'ils seront terminés."))
            self._reload_player()  # relance les calculs manquants
            return
        folder = self.project.path.parent / EXPORT_DIR if self.project.path else Path.home()
        found = self.timeline.view.valid_range()
        dialog = ExportDialog(self.project, length, self.preview.canvas.image, folder,
                              self._hardware, self,
                              [f for _m, f in self.module_manager.export_formats()],
                              (found[1], found[2]) if found else None,
                              min(self.timeline.view.playhead, length - 1),
                              self._master_analysis,
                              lambda: self.open_finition(dialog),
                              self.set_mastering, cut_sound)
        if fmt:
            dialog.choose_format(fmt)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.start_export(dialog.settings())

    def start_export(self, settings: ExportSettings) -> None:
        if settings.format in IMAGE_FORMATS:
            self.export_frame(settings)
            return
        found = self.module_manager.export_format(settings.format)
        if found is not None:  # format d'un module : il fournit les réglages de l'encodeur
            module_id, fmt = found
            props = self.module_manager.guarded(
                module_id, lambda: dict(fmt.properties(settings)), None)
            if not props:
                QMessageBox.warning(self, _("Exporter la vidéo"),
                                    _("Le module « {m} » n'a pas pu préparer l'export.").format(
                                        m=module_id))
                return
            settings = dataclasses.replace(settings, custom=tuple(props.items()),
                                           hardware=False)
        size = None if settings.audio_only else (settings.width, settings.height)
        spec = timeline_spec(self.project, self._text_image, self.modules.hook, size,
                             self.modules.transition_hook, self._text_sequence,
                             subtitles=settings.subtitles == "burn")
        if settings.subtitles == "file" and self.project.subtitles:
            try:
                srt = Path(settings.path).with_suffix(".srt")
                srt.parent.mkdir(parents=True, exist_ok=True)
                srt.write_text(subtitles.to_srt(self.project.subtitles, self.project.fps,
                                                settings.range_start, settings.range_end),
                               encoding="utf-8")
            except OSError as exc:
                QMessageBox.warning(self, _("Export impossible"), str(exc))
                return
        if settings.fps != self.project.fps and (settings.range_start or settings.range_end):
            k = settings.fps / self.project.fps  # la partie suit la nouvelle fréquence
            settings = dataclasses.replace(settings, range_start=round(settings.range_start * k),
                                           range_end=round(settings.range_end * k))
        spec = retime(spec, settings.fps)
        Path(settings.path).parent.mkdir(parents=True, exist_ok=True)
        m = self.project.mastering
        if m.enabled:  # finition pro : analyse, rendu, vérification
            self._export_job = MasteredExport(self._engine_factory(), spec, settings,
                                              copy.deepcopy(m), lut_path(self.project, m.video.lut),
                                              self.project.name)
        else:
            self._export_job = self._engine_factory().export(spec, settings)
        self._export_settings = settings
        self._export_started = time.monotonic()
        self._export_job.start()
        self._export_timer.start()
        self.export_button.setEnabled(False)
        self._update_jobs()

    def export_frame(self, settings: ExportSettings) -> bool:
        """Export d'une image fixe (PNG ou JPEG) de la tête de lecture, à la taille choisie."""

        spec = timeline_spec(self.project, self._text_image, self.modules.hook,
                             (settings.width, settings.height), self.modules.transition_hook,
                             self._text_sequence, subtitles=settings.subtitles == "burn")
        m = self.project.mastering
        if m.enabled:
            spec = apply_master(spec, m, lut=lut_path(self.project, m.video.lut), audio=False)
        try:
            source = self._engine_factory().build(spec)
            try:
                data = source.render(settings.range_start, settings.width, settings.height)
            finally:
                source.close()
            image = QImage(data, settings.width, settings.height, settings.width * 4,
                           QImage.Format.Format_RGBA8888)
            Path(settings.path).parent.mkdir(parents=True, exist_ok=True)
            fmt = "JPG" if settings.format == "jpg" else "PNG"
            if settings.format == "jpg":
                image = image.convertToFormat(QImage.Format.Format_RGB888)
            if not image.save(settings.path, fmt, 92):
                raise OSError(settings.path)
        except Exception as exc:  # moteur ou écriture : message, jamais de plantage
            QMessageBox.warning(self, _("Export impossible"), str(exc))
            return False
        self.exportFinished.emit("")
        self.notify(_("Export terminé"), Path(settings.path).name, "success", settings.path)
        if self._notify_export:
            QMessageBox.information(self, _("Export terminé"), _("{name} est prêt ({size}).")
                                    .format(name=Path(settings.path).name,
                                            size=human_size(Path(settings.path).stat().st_size)))
        return True

    def _poll_export(self) -> None:
        job = self._export_job
        if job is None:
            self._export_timer.stop()
            return
        self._update_jobs()
        if not job.finished:
            return
        self._export_timer.stop()
        self._export_job = None
        merged, self._merge_job = self._merge_job, None
        animated, self._animated_job = self._animated_job, None
        recording, self._recording_job = self._recording_job, False
        self.export_button.setEnabled(True)
        self._update_jobs()
        if merged is not None:
            self._merge_rendered(job, merged)
            return
        if recording:
            self._recording_finished(job)
            return
        if animated is not None:
            if job.error and not job.cancelled:
                QMessageBox.warning(self, _("Effets animés"), _(
                    "L'effet animé n'a pas pu être préparé : {error}").format(error=job.error))
            elif not job.cancelled:
                target, start = animated
                self._overlay_pending[target] = (start, False, False)
                self.import_files([target])
            return
        self.exportFinished.emit(job.error)
        if job.cancelled:
            return
        target = Path(self._export_settings.path)
        if isinstance(job, MasteredExport) and not job.error:
            self._master_analysis = job.analysis
            matches = job.mastering.video.matches
            if matches and matches != self.project.mastering.video.matches:
                self.project.mastering.video.matches = copy.deepcopy(matches)
        if job.error:
            self.notify(_("Export impossible"), _("L'export de {name} a échoué : {error}")
                        .format(name=target.name, error=job.error), "error")
        else:
            self.notify(_("Export terminé"), target.name, "success", str(target))
        if job.error:
            QMessageBox.warning(self, _("Export impossible"),
                                _("L'export de {name} a échoué : {error}").format(
                                    name=target.name, error=job.error))
            return
        if not self._notify_export:
            return
        if isinstance(job, MasteredExport):
            MasterReportDialog(job, self).exec()
            return
        box = QMessageBox(self)
        box.setWindowTitle(_("Export terminé"))
        box.setText(_("{name} est prêt ({size}).").format(
            name=target.name, size=human_size(target.stat().st_size).lstrip("≈ ")))
        play = box.addButton(_("Lire"), QMessageBox.ButtonRole.ActionRole)
        folder = box.addButton(_("Ouvrir le dossier"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(_("Fermer"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is play:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        elif box.clickedButton() is folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.parent)))

    def set_mastering(self, mastering) -> None:
        """Réglages de la finition (annulables)."""
        self.controller.edit(_("Finition pro"),
                             lambda _t: setattr(self.project, "mastering",
                                                copy.deepcopy(mastering)))

    def _finition_spec(self):
        return timeline_spec(self.project, self._text_image, self.modules.hook,
                             transition_hook=self.modules.transition_hook,
                             text_sequence=self._text_sequence)

    def open_finition(self, parent=None):
        """Fenêtre Finition pro ; renvoie la dernière analyse."""
        if self.controller.timeline.length() == 0:
            QMessageBox.information(self, _("Finition pro"),
                                    _("La timeline est vide : ajoutez des médias avant de "
                                      "régler la finition."))
            return self._master_analysis
        dialog = FinitionDialog(self.project, self._finition_spec, self._engine_factory,
                                self.timeline.view.playhead, self._master_analysis,
                                lambda lut: lut_path(self.project, lut), parent or self)
        self.finition_dialog = dialog
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        self.finition_dialog = None
        if dialog.analysis is not None:
            self._master_analysis = dialog.analysis
        if accepted:
            m = dialog.mastering
            if not self.project.mastering.enabled and not parent:
                m.enabled = True  # régler la finition depuis l'éditeur l'active
            self.set_mastering(m)
        return self._master_analysis

    def open_scopes(self) -> ScopesWindow:
        if self.scopes is None:
            self.scopes = ScopesWindow(self)
        self.scopes.show()
        self.scopes.raise_()
        self.scopes.update_frame(self.preview.canvas.image)
        return self.scopes

    def _update_scopes(self) -> None:
        if self.scopes is not None and self.scopes.isVisible():
            self.scopes.update_frame(self.preview.canvas.image)
