# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage. Médias du projet : import, copie dans le projet, vignettes et proxys,
médias manquants, retouche d'un média, ajout à la timeline.

Méthodes de `EditorPage`, rangées à part : elles utilisent ses attributs."""
from __future__ import annotations

import copy
import logging
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QMessageBox,
)

from montar.core.project import (
    MediaItem,
    forget_exists,
    new_id,
)
from montar.i18n import _
from montar.media.edit import MediaEdit, output_suffix, updated_media
from montar.media.edit import apply as apply_edit
from montar.media.probe import (
    AUDIO_EXTENSIONS,
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    ProbeError,
    is_supported,
    probe,
)
from montar.media.proxies import existing_proxy, needs_proxy, proxy_size
from montar.media.store import is_inside
from montar.media.thumbnails import thumbnail_path
from montar.media.waveform import waveform_path
from montar.ui.dialogs.media_editor import MediaEditorDialog
from montar.ui.editor.modules import CANCELLED
from montar.ui.home.library import LibraryDialog

log = logging.getLogger(__name__)


def media_file_filter() -> str:
    def globs(exts: set[str]) -> str:
        return " ".join(f"*{e}" for e in sorted(exts))

    every = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | IMAGE_EXTENSIONS
    return ";;".join([
        _("Médias") + f" ({globs(every)})",
        _("Vidéos") + f" ({globs(VIDEO_EXTENSIONS)})",
        _("Sons") + f" ({globs(AUDIO_EXTENSIONS)})",
        _("Images") + f" ({globs(IMAGE_EXTENSIONS)})",
    ])


class MediaActions:
    def _load_project_media(self) -> None:
        for m in self.project.media:
            thumb = thumbnail_path(self._cache, m.path)
            if thumb.exists():
                self.thumbnails[m.path] = str(thumb)
            elif m.exists and m.kind != "audio":
                self.importer.ensure_thumbnail(m)
            self._ensure_derived(m)
        self.media_panel.set_media(self.project.visible_media(), self.thumbnails)
        self._shown_media = [(m.id, id(m)) for m in self.project.media]
        self._used_media: set[str] = set()
        self._update_used_media()

    def _gather_media(self) -> None:
        """Projets d'avant la copie des médias : les fichiers encore hors du dossier du
        projet y sont copiés en tâche de fond."""
        folder = self.project.media_dir
        if folder is None:
            return
        for m in self.project.media:
            if m.exists and not is_inside(m.path, folder):
                self._copy_into_project(m, m.path)

    def _copy_into_project(self, media: MediaItem, source: str, relink: bool = False) -> None:
        if media.id in self._gathering or self.project.media_dir is None:
            return
        self._gathering[media.id] = (source, relink)
        self._copies[source] = 0.0
        self.importer.gather(media.id, source, self.project.media_dir)
        self._update_jobs()

    def _on_gathered(self, media_id: str, copy: str | None, error: str) -> None:
        source, relink = self._gathering.pop(media_id, ("", False))
        self._copies.pop(source, None)
        self._update_jobs()
        if copy is not None:
            forget_exists(copy)  # fichier tout juste copié
        media = self.project.find_media(media_id)
        if media is None or copy is None:
            if error:
                log.warning("copie de %s dans le projet impossible : %s", source, error)
                if relink:
                    QMessageBox.warning(self, _("Relier le média"), error)
            return
        probed = None
        if relink:
            try:
                probed = probe(copy)
            except ProbeError as exc:
                QMessageBox.warning(self, _("Relier le média"), str(exc))
                return
            if probed.kind != media.kind:
                QMessageBox.warning(self, _("Relier le média"),
                                    _("{name} n'est pas du même type que le média "
                                      "manquant.").format(name=Path(source).name))
                return

        def relocate(t, media_id=media_id, copy=copy, source=source, probed=probed):
            m = t.project.find_media(media_id)
            if m is None:
                return
            if probed is not None:  # nouveau fichier : ses propres mesures
                for name in ("duration", "width", "height", "fps", "has_audio",
                             "video_codec", "audio_codec"):
                    setattr(m, name, getattr(probed, name))
                m.original_path = source
            else:
                m.original_path = m.original_path or source
            m.path = copy

        label_ = (_("Relier {name}") if relink else _("Copier {name} dans le projet")).format(
            name=media.name)
        self.controller.edit(label_, relocate)
        moved = self.project.find_media(media_id)
        if moved is not None:
            if moved.kind != "audio":
                self.importer.ensure_thumbnail(moved)
            self._ensure_derived(moved)
            if relink:
                for clip in [c for c in self.project.clips if c.media_id == media_id]:
                    self.controller.timeline.fit_to_media(clip.id)
                self.media_panel.set_media(self.project.visible_media(), self.thumbnails)
                self._reload_player()

    def _app_state_changed(self, state) -> None:
        """Retour dans montar : des fichiers ont pu être supprimés ou remis entre-temps."""
        if state == Qt.ApplicationState.ApplicationActive:
            forget_exists()
            self._update_used_media()
            self.timeline.view.viewport().update()

    def missing_media(self) -> list[MediaItem]:
        return [m for m in self.project.media if not m.exists]

    def relink(self, media: MediaItem, path: str | None = None) -> None:
        """Relie un média introuvable à un fichier (copié dans le projet)."""
        if path is None:
            path, _f = QFileDialog.getOpenFileName(
                self, _("Où se trouve {name} ?").format(name=media.name),
                str(Path(media.original_path or media.path).parent), media_file_filter())
            if not path:
                return
        self._copy_into_project(media, path, relink=True)
        # les autres médias manquants sont cherchés dans le même dossier
        folder = Path(path).parent
        for other in self.missing_media():
            if other.id == media.id or other.id in self._gathering:
                continue
            for name in (Path(other.path).name, Path(other.original_path).name):
                if name and (folder / name).is_file():
                    self._copy_into_project(other, str(folder / name), relink=True)
                    break

    def open_library(self) -> None:
        items = self.library_provider()
        if not items:
            QMessageBox.information(self, _("Médiathèque"),
                                    _("Aucun média dans vos autres projets pour l'instant."))
            return
        dialog = LibraryDialog(items, self.thumbnail_provider, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.import_files(dialog.paths())

    def relink_first_missing(self) -> None:
        missing = self.missing_media()
        if missing:
            self.relink(missing[0])

    def _on_copy_progress(self, path: str, ratio: float) -> None:
        if path in self._copies:
            self._copies[path] = ratio
            self._update_jobs()

    def _ensure_derived(self, media: MediaItem) -> None:
        """Fichiers calculés d'un média : forme d'onde et, pour la 4K, proxy de l'aperçu."""
        self._ensure_waveform(media)
        if self.use_proxies and media.exists and needs_proxy(media) \
                and existing_proxy(self._cache, media) is None:
            self.importer.ensure_proxy(media)
            self._update_jobs()

    def _proxy_for(self, media: MediaItem):
        """Proxy de l'aperçu (fichier, taille) s'il est prêt."""
        if not self.use_proxies or not needs_proxy(media):
            return None
        path = existing_proxy(self._cache, media)
        return (str(path), proxy_size(media.width, media.height)) if path else None

    def _on_proxy(self, path: str, proxy) -> None:
        self._update_jobs()
        if proxy and any(m.path == path for m in self.project.media):
            self._schedule_reload()

    def _ensure_waveform(self, media: MediaItem) -> None:
        if not media.has_audio or not media.exists:
            return
        cached = waveform_path(self._cache, media.path)
        if cached.exists():
            self.waveforms[media.path] = cached.read_bytes()
        else:
            self.importer.ensure_waveform(media.path)

    def _timelapse_render(self):
        """Fonction de calcul du module Timelapse, s'il est actif."""
        import sys

        if not self.module_manager.is_active("timelapse"):
            return None
        core = sys.modules.get("montar_modules.timelapse.core")
        return getattr(core, "render", None)

    def edit_media(self, media: MediaItem) -> None:
        if not media.exists or self.project.media_dir is None:
            return
        dialog = MediaEditorDialog(media, self._engine_factory,
                                   self._timelapse_render() is not None, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted and dialog.result_mode
        edit, mode = dialog.edit, dialog.result_mode
        dialog.deleteLater()
        if accepted:
            self.start_media_edit(media, edit, mode)

    def start_media_edit(self, media: MediaItem, edit: MediaEdit, mode: str) -> None:
        """Calcule le média modifié, puis remplace l'original (« replace ») ou ajoute une
        copie (« copy ») ; calcul en tâche de fond, sous la fenêtre d'avancement."""
        folder = self.project.media_dir
        stem = Path(media.path).stem
        target = folder / f"{stem} ({_('modifié')}){output_suffix(media)}"
        n = 2
        while target.exists() or any(m.path == str(target) for m in self.project.media):
            target = folder / f"{stem} ({_('modifié')} {n}){output_suffix(media)}"
            n += 1
        key = f"edit:{media.id}:{target.name}"
        self._media_edits[key] = (media.id, mode, target)
        source, frozen, render = media.path, copy.deepcopy(media), self._timelapse_render()
        edit = copy.deepcopy(edit)

        def work(progress, cancelled):
            apply_edit(source, target, frozen, edit, progress, cancelled, render)

        self.modules.jobs.schedule(key, _("Modification de {name}").format(name=media.name),
                                   work)

    def _media_edit_done(self, key: str, error: str) -> None:
        media_id, mode, target = self._media_edits.pop(key)
        self.modules.jobs.failed.pop(key, None)  # rien à relancer : il suffit de refaire
        self._update_jobs()
        if error:
            if error != CANCELLED:
                QMessageBox.warning(self, _("Modification impossible"), error)
            return
        try:
            probed = probe(target)
        except ProbeError as exc:
            QMessageBox.warning(self, _("Modification impossible"), str(exc))
            return
        original = self.project.find_media(media_id)
        if original is None:
            return
        if mode == "replace":
            new = updated_media(original, probed, target)

            def replace(t, new=new):
                index = next(i for i, m in enumerate(t.project.media) if m.id == new.id)
                t.project.media[index] = new
                for clip in [c for c in t.project.clips if c.media_id == new.id]:
                    t.fit_to_media(clip.id)

            self.controller.edit(_("Modifier {name}").format(name=original.name), replace)
        else:
            new = updated_media(original, probed, target)
            new.id = new_id()
            self.controller.edit(_("Importer {name}").format(name=new.name),
                                 lambda t, new=new: t.project.media.append(new))
        if new.kind != "audio":
            self.importer.ensure_thumbnail(new)
        self._ensure_derived(new)
        self.media_panel.set_media(self.project.visible_media(), self.thumbnails)
        self.media_panel.select(new.id)
        self._reload_player()

    def _update_used_media(self) -> None:
        self.media_panel.set_missing(len(self.missing_media()))
        used = {c.media_id for c in self.project.clips if c.media_id}
        if used != self._used_media:
            self._used_media = used
            self.media_panel.set_used(used)

    def choose_files(self) -> None:
        files, _f = QFileDialog.getOpenFileNames(
            self, _("Importer des fichiers"), str(Path.home()), media_file_filter())
        if files:
            self.import_files(files)

    def choose_sounds(self) -> None:
        paths, _f = QFileDialog.getOpenFileNames(
            self, _("Importer des musiques ou des sons"), str(Path.home()),
            _("Sons") + " (" + " ".join(f"*{e}" for e in sorted(AUDIO_EXTENSIONS)) + ")")
        if paths:
            self.import_files(paths)

    def choose_files_for_timeline(self) -> None:
        """Timeline vide : les fichiers choisis sont importés puis posés à la suite."""
        files, _f = QFileDialog.getOpenFileNames(
            self, _("Importer des fichiers"), str(Path.home()), media_file_filter())
        if files:
            self.drop_on_timeline(files)

    def drop_on_timeline(self, paths: list[str]) -> None:
        """Fichiers déposés sur la timeline : importés, puis posés à la suite."""
        known = [m for p in paths for m in self.project.media if m.path == p]
        self._timeline_pending += [p for p in paths if is_supported(p)
                                   and not self.project.has_media_path(p)]
        if known:
            self.add_many_to_timeline(known)
        self.import_files(paths)

    def import_files(self, paths: list[str]) -> None:
        todo = [p for p in paths if is_supported(p) and not self.project.has_media_path(p)]
        skipped = [Path(p).name for p in paths if not is_supported(p)]
        if skipped:
            QMessageBox.information(
                self, _("Fichiers ignorés"),
                _("Ces fichiers ne sont pas des médias pris en charge :\n{files}").format(
                    files="\n".join(skipped)))
        todo = [p for p in dict.fromkeys(todo) if p not in self._import_queue]
        self._import_queue.extend(todo)
        for p in todo:
            self._copies[p] = 0.0
        self._update_jobs()
        self.importer.import_files(todo, self.project.media_dir)

    def _on_imported(self, path: str, item: MediaItem | None, thumb: str | None,
                     error: str) -> None:
        self._copies.pop(path, None)
        self._update_jobs()
        self._import_results[path] = (item, thumb, error)
        errors = []
        while self._import_queue and self._import_queue[0] in self._import_results:
            queued = self._import_queue.pop(0)
            item, thumb, error = self._import_results.pop(queued)
            if queued in self._recording_screens:  # écran d'un enregistrement : attend
                self._recording_screens[queued] = (item, thumb)  # sa webcam
                if item is None:
                    errors.append(f"{Path(queued).name} : {error}")
                continue
            if queued in self._recording_pending:  # webcam : les deux médias sont liés
                screen_path, webcam = self._recording_pending.pop(queued)
                screen, screen_thumb = self._recording_screens.pop(screen_path, None) \
                    or (None, None)
                if item is None:
                    errors.append(f"{Path(queued).name} : {error}")
                    if screen is not None:
                        self._add_media(screen, screen_thumb)
                else:
                    self._place_recording(screen, screen_thumb, item, webcam)
                continue
            if item is None:
                errors.append(f"{Path(queued).name} : {error}")
            elif queued in self._freeze_pending:
                self._place_freeze(item, *self._freeze_pending.pop(queued))
            elif queued in self._merge_pending:
                self._place_merged(item, thumb, self._merge_pending.pop(queued))
            elif queued in self._overlay_pending:
                self._place_overlay(item, thumb, *self._overlay_pending.pop(queued))
            elif queued in self._voice_pending:
                self._add_voice_over(item, thumb, *self._voice_pending.pop(queued))
            elif not self.project.has_media_path(item.path):
                self._add_media(item, thumb)
                if queued in self._timeline_pending:
                    self.add_to_timeline(item)
            if queued in self._timeline_pending:
                self._timeline_pending.remove(queued)
        if errors:
            QMessageBox.warning(self, _("Import impossible"), "\n".join(errors))

    def _add_media(self, item: MediaItem, thumb: str | None) -> None:
        if thumb:
            self.thumbnails[item.path] = thumb
        self._ensure_derived(item)
        self.controller.edit(_("Importer {name}").format(name=item.name),
                             lambda t: t.project.media.append(item))

    def _on_thumbnail(self, path: str, thumb: str | None) -> None:
        if not thumb:
            return
        self.thumbnails[path] = thumb
        for m in self.project.media:
            if m.path == path:
                self.media_panel.set_thumbnail(m.id, thumb)
        self.timeline.view.clear_caches()

    def _on_waveform(self, path: str, peaks: bytes | None) -> None:
        if peaks:
            self.waveforms[path] = peaks
            self.timeline.view.viewport().update()

    def remove_media(self, media: MediaItem) -> None:
        used = sum(1 for c in self.project.clips if c.media_id == media.id)
        if used:
            answer = QMessageBox.question(
                self, _("Retirer du projet"),
                _("{name} est utilisé par {n} clip(s) de la timeline, qui seront aussi "
                  "supprimés. Continuer ?").format(name=media.name, n=used))
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.controller.edit(_("Retirer {name}").format(name=media.name),
                             lambda t: t.remove_media(media.id))

    def remove_medias(self, medias: list[MediaItem]) -> None:
        """Retire plusieurs médias d'un coup (une question, une étape d'annulation)."""
        if len(medias) == 1:
            self.remove_media(medias[0])
            return
        if not medias:
            return
        ids = {m.id for m in medias}
        used = sum(1 for c in self.project.clips if c.media_id in ids)
        text = _("Retirer {n} médias du projet ?").format(n=len(medias))
        if used:
            text += " " + _("{n} clip(s) de la timeline les utilisent et seront aussi "
                            "supprimés.").format(n=used)
        answer = QMessageBox.question(self, _("Retirer du projet"), text)
        if answer != QMessageBox.StandardButton.Yes:
            return

        def operation(t):
            for media_id in ids:
                if t.project.find_media(media_id) is not None:  # webcam déjà retirée
                    t.remove_media(media_id)
        self.controller.edit(_("Retirer {n} médias").format(n=len(medias)), operation)

    def set_media_category(self, media: MediaItem, category: str) -> None:
        """Classe un son dans Musique ou Sons (panneau Médias), annulable."""
        media_id = media.id

        def operation(t):
            t.project.find_media(media_id).category = category
        label_ = _("Classer dans Musique") if category == "music" else _("Classer dans Sons")
        self.controller.edit(label_, operation)
        self.media_panel.refresh_groups()

    def add_many_to_timeline(self, medias: list[MediaItem]) -> None:
        """Pose les médias à la suite : vidéos et images sur la piste vidéo, sons sur la
        piste audio."""
        visual = [m for m in medias if m.kind != "audio"]
        sounds = [m for m in medias if m.kind == "audio"]
        for group in (visual, sounds):
            if group:
                self.timeline.view.add_medias(group, self._default_track(group[0]), None)

    def add_to_timeline(self, media: MediaItem) -> None:
        """Ajoute le média à la suite des clips de la première piste compatible."""
        self.timeline.view.add_media(media, self._default_track(media), None)

    def _default_track(self, media: MediaItem) -> str | None:
        track = self.controller.timeline.first_track("audio" if media.kind == "audio"
                                                     else "video")
        return track.id if track is not None else None

    @property
    def pending_imports(self) -> int:
        return len(self._import_queue)
