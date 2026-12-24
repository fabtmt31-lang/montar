# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage. Ce qui s'ajoute au montage : image fixe, clips unifiés, graphismes, logo
et effets animés, générateurs des modules, voix off.

Méthodes de `EditorPage`, rangées à part : elles utilisent ses attributs."""
from __future__ import annotations

import copy
import dataclasses
import logging
import shutil
import time
from pathlib import Path

from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import (
    QDialog,
    QMessageBox,
)

from montar.core.project import (
    MediaItem,
)
from montar.core.timeline import TimelineError
from montar.engine.base import timeline_spec
from montar.engine.export import ExportSettings
from montar.i18n import _
from montar.media.frames import FrameError, extract_frame, source_seconds
from montar.ui.dialogs.generator import GeneratorDialog
from montar.ui.dialogs.recorder import (
    COUNTDOWN,
)
from montar.ui.dialogs.voice_over import VoiceOverDialog
from montar.ui.graphics import graphic_size, render_graphic

log = logging.getLogger(__name__)


class InsertActions:
    FREEZE_SECONDS = 2

    def freeze_frame(self, clip_id: str) -> Path | None:
        """Image fixe : l'image affichée à la tête de lecture est extraite dans medias/ puis
        insérée dans le clip, pendant FREEZE_SECONDS secondes."""
        clip = self.controller.timeline.clip(clip_id)
        media = self.project.find_media(clip.media_id) if clip.media_id else None
        frame = self.timeline.view.playhead
        if media is None or media.kind != "video" or self.project.media_dir is None:
            return None
        if not clip.start <= frame < clip.end:
            QMessageBox.information(self, _("Image fixe"),
                                    _("Placez la tête de lecture sur le clip."))
            return None
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        target = self.project.media_dir / f"{_('Image fixe')} {stamp}.png"
        try:
            extract_frame(media.path, source_seconds(clip, frame, self.project.fps), target)
        except FrameError as exc:
            QMessageBox.warning(self, _("Image fixe"), str(exc))
            return None
        self._freeze_pending[str(target)] = (clip_id, frame)
        self.import_files([str(target)])
        return target

    def _place_freeze(self, item: MediaItem, clip_id: str, frame: int) -> None:
        duration = self.FREEZE_SECONDS * self.project.fps

        def add(t):
            t.project.media.append(item)
            return t.insert_freeze(clip_id, frame, item, duration)

        still = self.controller.edit(_("Image fixe"), add)
        if still is not None:
            self.controller.select(still.id)

    def merge_selected(self) -> bool:
        """Unifie les clips sélectionnés (même piste, sans espace entre eux) : des morceaux
        d'un même média sont recollés tout de suite ; sinon les clips (avec leurs réglages,
        effets et transitions) sont rendus dans un fichier de medias/ qui les remplace."""
        title = _("Unifier les clips")
        ids = [c.id for c in self.controller.selected_clips()]
        timeline = self.controller.timeline
        try:
            clips = timeline.merge_group(ids)
        except TimelineError as exc:
            QMessageBox.information(self, title, _(str(exc)))
            return False
        if any(timeline.track(c.track_id).locked for c in clips):
            QMessageBox.information(self, title, _("cette piste est verrouillée : "
                                                   "déverrouillez-la d'abord"))
            return False
        before = len(self.project.clips)
        joined = self.controller.edit(title, lambda t: t.join_pieces(ids))
        if joined is not None or len(self.project.clips) != before:
            self.controller.select(joined.id if joined is not None else None)
            return True
        if self._export_job is not None or self.modules.jobs.jobs \
                or self.project.media_dir is None:
            QMessageBox.information(self, title, _("Un calcul est déjà en cours : réessayez "
                                                   "dès qu'il sera terminé."))
            return False
        track = timeline.track(clips[0].track_id)
        lowest = timeline.first_track("video")
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        cw, ch = self.project.canvas_size
        if track.kind == "audio":
            settings = ExportSettings(str(self.project.media_dir / f"{_('Clips unifiés')} "
                                                                   f"{stamp}.wav"), "wav")
        elif lowest is not None and track.id == lowest.id:
            settings = ExportSettings(
                str(self.project.media_dir / f"{_('Clips unifiés')} {stamp}.mp4"), "mp4",
                width=cw, height=ch, fps=self.project.fps, quality="max")
        else:  # piste superposée : la transparence autour des clips est gardée
            settings = ExportSettings(
                str(self.project.media_dir / f"{_('Clips unifiés')} {stamp}.mov"), "mov",
                width=cw, height=ch, fps=self.project.fps,
                custom=(("f", "mov"), ("vcodec", "qtrle"), ("pix_fmt", "argb"),
                        ("acodec", "pcm_s16le"), ("ar", 48000), ("channels", 2),
                        ("mlt_image_format", "rgba")))
        spec = self._merge_spec(clips, transparent=bool(settings.custom))
        self._merge_job = [c.id for c in clips]
        self._export_job = self._engine_factory().export(spec, settings)
        self._export_settings = settings
        self._export_started = time.monotonic()
        self._export_job.start()
        self._export_timer.start()
        self.export_button.setEnabled(False)
        self._update_jobs()
        return True

    def _merge_spec(self, clips: list, transparent: bool):
        """Timeline réduite aux clips à unifier, sur leur seule piste, à partir de 0."""
        sub = copy.deepcopy(self.project)
        ids = {c.id for c in clips}
        offset = clips[0].start
        sub.clips = [c for c in sub.clips if c.id in ids]
        for c in sub.clips:
            c.start -= offset
        sub.transitions = [t for t in sub.transitions if t.left_id in ids and t.right_id in ids]
        sub.tracks = [t for t in sub.tracks if t.id == clips[0].track_id]
        for t in sub.tracks:  # coupure, masquage et volume de la piste restent appliqués
            t.muted, t.hidden, t.volume = False, False, 1.0
        spec = timeline_spec(sub, self._text_image, self.modules.hook, None,
                             self.modules.transition_hook, self._text_sequence,
                             subtitles=False)
        if transparent:
            spec = dataclasses.replace(spec, canvas=dataclasses.replace(spec.canvas,
                                                                        transparent=True))
        return spec

    def _merge_rendered(self, job, ids: list[str]) -> None:
        target = Path(self._export_settings.path)
        if job.cancelled:
            return
        if job.error:
            QMessageBox.warning(self, _("Unifier les clips"),
                                _("Le rendu des clips a échoué : {error}").format(
                                    error=job.error))
            return
        self._merge_pending[str(target)] = ids
        self.import_files([str(target)])

    def _place_merged(self, item: MediaItem, thumb: str | None, ids: list[str]) -> None:
        if thumb:
            self.thumbnails[item.path] = thumb
        self._ensure_derived(item)
        clip = self.controller.edit(_("Unifier les clips"),
                                    lambda t: t.replace_with_media(ids, item))
        if clip is not None:
            self.controller.select(clip.id)

    def insert_graphic(self, module_id: str, graphic) -> Path | None:
        """Panneau Graphiques : l'élément (image PNG à la taille du projet, dans medias/) est
        placé à la tête de lecture, au-dessus de la vidéo ou, pour un arrière-plan, dessous."""
        if self.project.media_dir is None:
            return None
        w, h = graphic_size(graphic, self.project.canvas_size)
        name = graphic.id.replace("/", "_").replace(".", "-")
        target = self.project.media_dir / f"{_('Graphique')} {name} {w}x{h}.png"
        start = self.timeline.view.playhead
        below = graphic.category == "arriere-plans"
        existing = next((m for m in self.project.media if Path(m.path) == target), None)
        if existing is not None:
            self._place_overlay(existing, None, start, below, add_media=False)
            return target
        try:
            if not target.exists():
                render_graphic(graphic, (w, h), target)
        except OSError as exc:
            QMessageBox.warning(self, _("Graphiques"), str(exc))
            return None
        self._overlay_pending[str(target)] = (start, below, False)
        self.import_files([str(target)])
        return target

    def auto_subtitles(self) -> bool:
        """Sous-titres automatiques sur le clip sélectionné, sinon le premier clip parlant."""
        candidates = [self.controller.selected_clip()] + sorted(
            self.project.clips, key=lambda c: c.start)
        for clip in candidates:
            for module_id, tool in self.modules.tools_for(clip):
                if tool.id == "transcription.sous_titres":
                    self.modules.run_tool(module_id, tool, clip)
                    return True
        QMessageBox.information(self, _("Sous-titres automatiques"), _(
            "Aucun clip avec du son à transcrire, ou le module « Sous-titres automatiques » "
            "est désactivé (accueil → Modules)."))
        return False

    def set_brand(self, kit) -> None:
        """Kit de marque : logos dans le panneau Graphiques, couleurs et polices des textes."""
        from montar.ui.home.brand import brand_families

        self.brand = kit
        self.graphics_panel.set_brand_logos(kit.logos())
        self.inspector.set_brand(kit.colors, brand_families(kit))

    def insert_animated(self, effect_id: str) -> Path | None:
        """Effet animé (panneau Éléments) : vidéo transparente aux dimensions du projet,
        préparée une fois dans medias/, puis placée à la tête de lecture au-dessus de la
        vidéo."""
        from montar.ui.animated import EFFECTS, RenderJob

        effect = EFFECTS.get(effect_id)
        if effect is None or self.project.media_dir is None:
            return None
        w, h = self.project.canvas_size
        target = self.project.media_dir / \
            f"{_('Effet animé')} {effect.id} {w}x{h} {self.project.fps}.mov"
        start = self.timeline.view.playhead
        existing = next((m for m in self.project.media if Path(m.path) == target), None)
        if existing is not None:
            self._place_overlay(existing, None, start, False, add_media=False)
            return target
        if target.exists():
            self._overlay_pending[str(target)] = (start, False, False)
            self.import_files([str(target)])
            return target
        if self._export_job is not None or self.modules.jobs.jobs:
            QMessageBox.information(self, _("Effets animés"), _(
                "Un calcul est déjà en cours : réessayez dès qu'il sera terminé."))
            return None
        self._animated_job = (str(target), start)
        self._export_job = RenderJob(effect, (w, h), self.project.fps, target)
        self._export_settings = None
        self._export_started = time.monotonic()
        self._export_job.start()
        self._export_timer.start()
        self.export_button.setEnabled(False)
        self._update_jobs()
        return target

    def insert_logo(self, logo: Path) -> Path | None:
        """Logo du kit placé en haut à droite, à la tête de lecture (copie dans medias/,
        convertie en PNG si besoin)."""
        if self.project.media_dir is None:
            return None
        logo = Path(logo)
        keep = logo.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        suffix = logo.suffix if keep else ".png"
        target = self.project.media_dir / f"{_('Logo')} {logo.stem}{suffix}"
        start = self.timeline.view.playhead
        existing = next((m for m in self.project.media if Path(m.path) == target), None)
        if existing is not None:
            self._place_overlay(existing, None, start, False, add_media=False, logo=True)
            return target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if keep:
                shutil.copy2(logo, target)
            elif not QImage(str(logo)).save(str(target), "PNG"):
                raise OSError(_("image illisible : {name}").format(name=logo.name))
        except OSError as exc:
            QMessageBox.warning(self, _("Kit de marque"), str(exc))
            return None
        self._overlay_pending[str(target)] = (start, False, True)
        self.import_files([str(target)])
        return target

    def _place_overlay(self, item: MediaItem, thumb: str | None, start: int, below: bool,
                       logo: bool = False, add_media: bool = True) -> None:
        if add_media:
            if thumb:
                self.thumbnails[item.path] = thumb

        def add(t):
            if add_media:
                t.project.media.append(item)
            clip = t.add_overlay(item, start, below)
            # une image est ajustée à la toile : l'élément garde sa taille prévue
            cw, ch = self.project.canvas_size
            if item.width and item.height:
                fit = min(cw / item.width, ch / item.height)
                if logo:  # 18 % de la largeur, en haut à droite avec une marge
                    shown = min(0.18 * cw, item.width * fit)
                    clip.transform.scale = round(shown / (item.width * fit), 4)
                    h = item.height * fit * clip.transform.scale
                    margin = 0.04 * min(cw, ch)
                    clip.transform.x = round((cw - margin - shown / 2 - cw / 2) / cw, 4)
                    clip.transform.y = round((margin + h / 2 - ch / 2) / ch, 4)
                else:
                    clip.transform.scale = round(min(1.0, 1 / fit), 4)
            return clip

        clip = self.controller.edit(_("Ajouter un graphisme"), add)
        if clip is not None:
            self.controller.select(clip.id)

    def open_generator(self) -> None:
        generators = self.module_manager.generators()
        if not generators:
            QMessageBox.information(self, _("Créer un média"),
                                    _("Aucun module actif ne propose de générateur."))
            return
        dialog = GeneratorDialog(generators, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.chosen is not None:
            self.generate(*dialog.chosen, dialog.values)

    def generate(self, module_id: str, generator, values: dict) -> Path | None:
        """Écrit le média du générateur dans le dossier du projet, puis l'importe."""
        if self.project.media_dir is None:
            return None
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        suffix = generator.suffix if generator.suffix.startswith(".") else f".{generator.suffix}"
        target = self.project.media_dir / f"{_(generator.name)} {stamp}{suffix}"
        target.parent.mkdir(parents=True, exist_ok=True)
        merged = {**generator.defaults(), **values}
        ok = self.module_manager.guarded(
            module_id, lambda: generator.generate(self.modules, merged, target) or True, False)
        if not ok or not target.exists():
            QMessageBox.warning(self, _("Créer un média"),
                                _("Le module « {m} » n'a pas pu créer le média.").format(
                                    m=module_id))
            return None
        self.import_files([str(target)])
        return target

    def _voice_over_clicked(self) -> None:
        self.open_voice_over()

    def open_voice_over(self, countdown: int = COUNTDOWN) -> VoiceOverDialog | None:
        if shutil.which("ffmpeg") is None:
            QMessageBox.information(self, _("Voix off"), _("ffmpeg est introuvable."))
            return None
        if self.project.media_dir is None:
            return None
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        target = self.project.media_dir / f"{_('Voix off')} {stamp}.wav"
        start = self.timeline.view.playhead
        dialog = VoiceOverDialog(self.player, start, self.project.fps, target, self, countdown)
        dialog.recorded.connect(lambda path, lead: self._voice_recorded(path, start, lead))
        dialog.failed.connect(self._voice_failed)
        dialog.open()
        return dialog

    def _voice_recorded(self, path: str, start: int, lead: float) -> None:
        self._voice_pending[path] = (start, round(lead * self.project.fps))
        self.import_files([path])

    def _voice_failed(self, error: str) -> None:
        QMessageBox.warning(self, _("Voix off"),
                            _("L'enregistrement a échoué : {error}").format(error=error))

    def _add_voice_over(self, item: MediaItem, thumb: str | None, start: int,
                        trim: int) -> None:
        self._ensure_derived(item)

        def add(t):
            t.project.media.append(item)
            return t.add_voice_over(item, start, trim)

        clip = self.controller.edit(_("Enregistrer une voix off"), add)
        if clip is not None:
            self.controller.select(clip.id)
