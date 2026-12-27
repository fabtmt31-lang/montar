# SPDX-License-Identifier: GPL-3.0-or-later
"""Opérations de montage sur la timeline d'un projet (sans Qt).

Règles :
- une piste vidéo accepte les vidéos et les images ; une piste audio les sons et la bande
  son des vidéos ; une piste texte les clips de texte ;
- deux clips d'une même piste ne se chevauchent jamais, sauf ceux reliés par une
  transition : le clip de droite recouvre alors les dernières images du clip de gauche ;
- quand une opération décale des clips, un clip lié (la webcam d'un enregistrement) suit le
  clip qu'il accompagne ; s'il n'a plus de place sur sa piste, il en change (voir `_ripple`) ;
- un clip vidéo ou audio ne peut pas dépasser la longueur de son média (à sa vitesse).
"""
from __future__ import annotations

import copy
import pickle

from montar.core import keyframes
from montar.core.project import (
    Clip,
    Marker,
    MediaItem,
    Project,
    TextStyle,
    Track,
    Transition,
    new_id,
)
from montar.i18n import _

IMAGE_DEFAULT_SECONDS = 5
TEXT_DEFAULT_SECONDS = 5
MIN_SPEED, MAX_SPEED = 0.1, 16.0
TRACK_KINDS = ("text", "video", "audio")
TRACK_NAMES = {"text": "Texte", "video": "Vidéo", "audio": "Audio"}
TRACK_PREFIX = {"text": "T", "video": "V", "audio": "A"}
VOICE_OVER_TRACK = "Voix off"
VIDEO_TRANSITIONS = ("dissolve", "dip_black", "dip_white", "slide_left", "slide_right", "zoom",
                     "wipe_right", "wipe_left", "wipe_down", "wipe_up", "wipe_diagonal",
                     "soft_wipe_right", "soft_wipe_left", "soft_wipe_down", "soft_wipe_up",
                     "blinds", "barn_vertical", "barn_horizontal", "close", "clock", "circle",
                     "diamond", "thirds")
AUDIO_TRANSITIONS = ("dissolve",)


def transition_allowed(kind: str, track_kind: str) -> bool:
    """Les transitions des modules (identifiant avec un point) sont des transitions vidéo."""
    if track_kind == "audio":
        return kind in AUDIO_TRANSITIONS
    return kind in VIDEO_TRANSITIONS or "." in kind


TAIL_FADE = 2  # secondes : fondu d'une musique coupée à la fin de la vidéo


class TimelineError(ValueError):
    pass


class Timeline:
    def __init__(self, project: Project) -> None:
        self.project = project

    # --- lecture -----------------------------------------------------------------

    @property
    def fps(self) -> int:
        return self.project.fps

    def track(self, track_id: str) -> Track:
        for t in self.project.tracks:
            if t.id == track_id:
                return t
        raise TimelineError(f"piste inconnue : {track_id}")

    def clip(self, clip_id: str) -> Clip:
        for c in self.project.clips:
            if c.id == clip_id:
                return c
        raise TimelineError(f"clip inconnu : {clip_id}")

    def media_of(self, clip: Clip) -> MediaItem | None:
        """Média du clip (None pour un texte)."""
        if clip.is_text:
            return None
        media = self.project.find_media(clip.media_id)
        if media is None:
            raise TimelineError(f"média inconnu : {clip.media_id}")
        return media

    def clips_on(self, track_id: str, ignore: str | None = None) -> list[Clip]:
        return sorted((c for c in self.project.clips
                       if c.track_id == track_id and c.id != ignore), key=lambda c: c.start)

    def length(self) -> int:
        return max((c.end for c in self.project.clips), default=0)

    def clips_at(self, frame: int) -> list[Clip]:
        return [c for c in self.project.clips if c.start <= frame < c.end]

    def accepts(self, track: Track, media: MediaItem | None) -> bool:
        """La piste peut-elle recevoir ce média (None = clip de texte) ?"""
        if media is None:
            return track.kind == "text"
        if track.kind == "video":
            return media.kind in ("video", "image")
        if track.kind == "audio":
            return media.kind == "audio" or (media.kind == "video" and media.has_audio)
        return False

    @staticmethod
    def timing_locked(clip: Clip) -> bool:
        """Un module (ex. timelapse) peut figer la durée et le point d'entrée d'un clip."""
        return any(isinstance(v, dict) and v.get("locks_timing") for v in clip.modules.values())

    def accepts_clip(self, track: Track, clip: Clip) -> bool:
        """Un clip déjà placé ne change que pour une piste du même type."""
        return track.kind == self.track(clip.track_id).kind

    def first_track(self, kind: str) -> Track | None:
        """Piste la plus basse du type (V1, T1) ou première piste audio (A1)."""
        tracks = [t for t in self.project.tracks if t.kind == kind]
        if not tracks:
            return None
        return tracks[0] if kind == "audio" else tracks[-1]

    def track_labels(self) -> dict[str, str]:
        """Libellés courts : V1 et T1 = pistes les plus basses, A1 = première piste audio."""
        labels = {}
        for kind in TRACK_KINDS:
            tracks = [t for t in self.project.tracks if t.kind == kind]
            ordered = tracks if kind == "audio" else list(reversed(tracks))
            for i, t in enumerate(ordered, start=1):
                labels[t.id] = f"{TRACK_PREFIX[kind]}{i}"
        return labels

    def available_after(self, clip: Clip) -> int | None:
        """Images de timeline disponibles depuis le point d'entrée (None = illimité)."""
        media = self.media_of(clip)
        if media is None:
            return None
        length = media.length_frames(self.fps)
        if length is None:
            return None
        if clip.reverse:  # le haut de la plage est fixe : on peut descendre jusqu'à 0
            return max(1, int((clip.source_in + clip.duration * clip.speed) / clip.speed))
        return max(1, int((length - clip.source_in) / clip.speed))

    def available_before(self, clip: Clip) -> int | None:
        """Images de timeline dont le début du clip peut reculer (None = illimité)."""
        media = self.media_of(clip)
        if media is None or media.length_frames(self.fps) is None:
            return None
        if clip.reverse:  # reculer le début montre des images plus loin dans le média
            top = clip.source_in + clip.duration * clip.speed
            return max(0, int((media.length_frames(self.fps) - top) / clip.speed))
        return int(clip.source_in / clip.speed)

    def free_start(self, track_id: str, start: int, duration: int,
                   ignore: str | None = None) -> int:
        """Début le plus proche de `start` où `duration` images tiennent sans chevauchement."""
        start = max(0, start)
        gaps: list[tuple[int, int | None]] = []
        cursor = 0
        for c in self.clips_on(track_id, ignore):
            if c.start - cursor >= duration:
                gaps.append((cursor, c.start))
            cursor = max(cursor, c.end)
        gaps.append((cursor, None))
        best: int | None = None
        for gap_start, gap_end in gaps:
            latest = None if gap_end is None else gap_end - duration
            candidate = max(gap_start, start if latest is None else min(start, latest))
            if best is None or abs(candidate - start) < abs(best - start):
                best = candidate
        assert best is not None
        return best

    # --- transitions (lecture) ---------------------------------------------------------

    def transition(self, transition_id: str) -> Transition:
        for t in self.project.transitions:
            if t.id == transition_id:
                return t
        raise TimelineError(f"transition inconnue : {transition_id}")

    def transitions_of(self, clip_id: str) -> list[Transition]:
        return [t for t in self.project.transitions if clip_id in (t.left_id, t.right_id)]

    def transition_after(self, clip_id: str) -> Transition | None:
        return next((t for t in self.project.transitions if t.left_id == clip_id), None)

    def transition_before(self, clip_id: str) -> Transition | None:
        return next((t for t in self.project.transitions if t.right_id == clip_id), None)

    def neighbour(self, clip_id: str, side: str) -> Clip | None:
        """Clip collé (ou relié par une transition) à droite ou à gauche."""
        clip = self.clip(clip_id)
        link = self.transition_after(clip_id) if side == "right" else \
            self.transition_before(clip_id)
        if link is not None:
            return self.clip(link.right_id if side == "right" else link.left_id)
        for c in self.clips_on(clip.track_id, ignore=clip.id):
            if side == "right" and c.start == clip.end:
                return c
            if side == "left" and c.end == clip.start:
                return c
        return None

    def max_transition(self, left: Clip, right: Clip) -> int:
        """Durée maximale d'une transition entre deux clips (les autres transitions déduites)."""
        before = self.transition_before(left.id)
        after = self.transition_after(right.id)
        room_left = left.duration - (before.duration if before else 0)
        room_right = right.duration - (after.duration if after else 0)
        return max(0, min(room_left, room_right) - 1)

    # --- modifications ------------------------------------------------------------

    def default_duration(self, media: MediaItem) -> int:
        length = media.length_frames(self.fps)
        return length if length is not None else IMAGE_DEFAULT_SECONDS * self.fps

    def add_clip(self, media: MediaItem, track_id: str | None = None,
                 start: int | None = None, duration: int | None = None) -> Clip:
        if media.kind not in ("video", "image", "audio"):
            raise TimelineError(f"type de média inconnu : {media.kind}")
        if track_id:
            track = self.track(track_id)
        else:
            kind = "audio" if media.kind == "audio" else "video"
            track = self.first_track(kind) or self.add_track(kind)
        if not self.accepts(track, media):
            raise TimelineError("ce média ne peut pas être placé sur cette piste")
        lead = round(media.webcam.get("screen_in", 0.0) * self.fps) if media.webcam else 0
        if duration is None:
            duration = self.default_duration(media) - lead
        if start is None:  # à la suite des clips de la piste
            start = max((c.end for c in self.clips_on(track.id)), default=0)
        clip = Clip(media.id, track.id, 0, max(1, duration), source_in=max(0, lead))
        clip.start = self.free_start(track.id, start, clip.duration)
        self.project.clips.append(clip)
        if track.kind == "video" and self.project.webcam_of(media) is not None:
            self._add_webcam(clip, media)
        return clip

    def clip_duration(self, media: MediaItem) -> int:
        """Durée du clip que créerait `add_clip` pour ce média."""
        lead = round(media.webcam.get("screen_in", 0.0) * self.fps) if media.webcam else 0
        return max(1, self.default_duration(media) - lead)

    # --- décalages : la règle commune à toutes les opérations -----------------------------

    def _anchor(self, clip: Clip, track_id: str, ignore: set[str]) -> Clip | None:
        """Clip de la piste `track_id` que `clip` accompagne : parmi les clips liés, celui
        joué en même temps (à défaut, le plus proche)."""
        mates = [c for c in self.group_of(clip) if c.track_id == track_id
                 and c.id != clip.id and c.id not in ignore]
        return max(mates, key=lambda c: (min(c.end, clip.end) - max(c.start, clip.start),
                                         -c.start), default=None)

    def _ripple(self, points: list[tuple[str, int, int]], ignore: set[str] | None = None
                ) -> None:
        """Décale des clips. `points` : (piste, image, décalage), les clips de la piste qui
        commencent à cette image ou après ; la première piste mène. Un clip lié situé sur une
        autre piste suit celui qu'il accompagne ; si la place est prise, il change de piste
        plutôt que de recouvrir un autre clip ou de perdre la synchronisation."""
        ignore = ignore or set()
        deltas: dict[str, int] = {}
        for track_id, frame, delta in points:
            for c in self.clips_on(track_id):
                if c.start >= frame and c.id not in ignore:
                    deltas[c.id] = delta
        lead: list[str] = []
        followed: set[str] = set()
        for track_id, _frame, _delta in points:
            lead.append(track_id)
            for c in self.project.clips:
                if not c.group or c.track_id in lead or c.id in ignore or c.id in followed:
                    continue
                anchor = self._anchor(c, track_id, ignore)
                if anchor is not None:
                    deltas[c.id] = deltas.get(anchor.id, 0)
                    followed.add(c.id)
        moved = [c for c in self.project.clips if deltas.get(c.id)]
        for c in moved:
            c.start = max(0, c.start + deltas[c.id])
        self._settle([c for c in moved if c.track_id != points[0][0]])

    def _clashes(self, clip: Clip) -> bool:
        """Le clip en recouvre-t-il un autre de sa piste (hors transition) ?"""
        linked = {frozenset((t.left_id, t.right_id)): t.duration
                  for t in self.transitions_of(clip.id)}
        for c in self.clips_on(clip.track_id, ignore=clip.id):
            overlap = min(c.end, clip.end) - max(c.start, clip.start)
            if overlap > 0 and overlap != linked.get(frozenset((c.id, clip.id)), 0):
                return True
        return False

    def _settle(self, clips: list[Clip]) -> None:
        """Les clips qui en recouvrent un autre passent, au même instant, sur la piste libre
        du même type la plus proche au-dessus (au besoin une nouvelle)."""
        for clip in sorted(clips, key=lambda c: c.start):
            if not self._clashes(clip):
                continue
            self._drop_transitions(clip.id)
            if not self._clashes(clip):
                continue
            track = self.track(clip.track_id)
            same = [t for t in self.project.tracks if t.kind == track.kind]
            above = list(reversed(same[:same.index(track)]))
            if track.kind == "audio":  # l'ordre des pistes de son ne change rien
                above += same[same.index(track) + 1:]
            free = next((t for t in above if not t.locked
                         and self._fits(t.id, [(clip.start, clip.end)])), None)
            if free is None:
                free = self.insert_track(track.kind, self.project.tracks.index(track))
            clip.track_id = free.id

    def _open_cut(self, track_id: str, frame: int) -> int:
        """Point d'insertion à `frame` : au milieu d'une transition, elle est retirée (ses
        deux clips redeviennent bord à bord) ; au milieu d'un clip, c'est son bord le plus
        proche. Renvoie l'image où insérer."""
        frame = max(0, frame)
        for t in list(self.project.transitions):
            if t.track_id == track_id and t in self.project.transitions:
                left, right = self.clip(t.left_id), self.clip(t.right_id)
                if right.start <= frame <= left.end:
                    self.remove_transition(t.id)
                    return left.end
        under = next((c for c in self.clips_on(track_id) if c.start < frame < c.end), None)
        if under is None:
            return frame
        edge = under.start if frame < (under.start + under.end) / 2 else under.end
        return self._open_cut(track_id, edge)

    @staticmethod
    def _clamp_fades(clip: Clip) -> None:
        clip.fade_in = min(clip.fade_in, clip.duration)
        clip.fade_out = min(clip.fade_out, clip.duration)

    def add_clips(self, medias: list[MediaItem], track_id: str | None, frame: int | None,
                  insert: bool = False) -> list[Clip]:
        """Pose plusieurs médias à la suite à partir de `frame` (None : à la fin de la piste).
        Avec `insert`, les clips qui suivent sur la piste (et ceux qui leur sont liés) se
        décalent pour faire la place : rien n'est recouvert."""
        if not medias:
            return []
        if track_id is None:
            kind = "audio" if medias[0].kind == "audio" else "video"
            track_id = (self.first_track(kind) or self.add_track(kind)).id
        if frame is None:
            frame = max((c.end for c in self.clips_on(track_id)), default=0)
        track = self.track(track_id)
        medias = [m for m in medias if self.accepts(track, m)]
        if not medias:
            raise TimelineError("ces médias ne peuvent pas être placés sur cette piste")
        if insert:
            frame = self._open_cut(track_id, frame)
            self._ripple([(track_id, frame, sum(self.clip_duration(m) for m in medias))])
        clips = []
        cursor = frame
        for media in medias:
            clip = self.add_clip(media, track_id, cursor)
            clips.append(clip)
            cursor = clip.end
        return clips

    def gap_at(self, track_id: str, frame: int) -> tuple[int, int] | None:
        """Espace vide de la piste contenant `frame`, suivi d'un clip : (début, fin)."""
        cursor = 0
        for c in self.clips_on(track_id):
            if cursor <= frame < c.start:
                return cursor, c.start
            cursor = max(cursor, c.end)
        return None

    def close_gap(self, track_id: str, frame: int) -> int:
        """Referme l'espace vide de la piste à `frame` : les clips suivants (et ceux qui
        leur sont liés) reculent. Renvoie le nombre d'images supprimées."""
        gap = self.gap_at(track_id, frame)
        if gap is None:
            return 0
        start, end = gap
        self._ripple([(track_id, end, start - end)])
        return end - start

    def close_all_gaps(self, track_id: str) -> int:
        """Referme tous les espaces vides de la piste, début compris."""
        total = 0
        while (gap := self._first_gap(track_id)) is not None:
            closed = self.close_gap(track_id, gap[0])
            if not closed:
                break
            total += closed
        return total

    def _first_gap(self, track_id: str) -> tuple[int, int] | None:
        cursor = 0
        for c in self.clips_on(track_id):
            if c.start > cursor:
                return cursor, c.start
            cursor = max(cursor, c.end)
        return None

    # --- enregistrements avec webcam ----------------------------------------------------

    def _add_webcam(self, screen: Clip, media: MediaItem) -> Clip:
        """Pose la webcam d'un enregistrement au-dessus de son écran (même instant, même
        durée), à sa place ; les deux clips sont liés."""
        from montar.core.recording import layout_transforms

        camera = self.project.webcam_of(media)
        assert camera is not None
        offset = round(media.webcam.get("webcam_in", 0.0) * self.fps) \
            + (screen.source_in - round(media.webcam.get("screen_in", 0.0) * self.fps))
        available = camera.length_frames(self.fps) or screen.duration
        duration = max(1, min(screen.duration, available - max(0, offset)))
        video = [t for t in self.project.tracks if t.kind == "video"]  # de haut en bas
        above = video[:video.index(self.track(screen.track_id))]
        track = next((t for t in reversed(above)
                      if self.free_start(t.id, screen.start, duration) == screen.start), None)
        if track is None:
            track = self.insert_track("video", self.project.tracks.index(
                self.track(screen.track_id)))
        cam = Clip(camera.id, track.id, screen.start, duration, source_in=max(0, offset))
        cw, ch = self.project.canvas_size
        screen.transform, cam.transform = layout_transforms(
            (cw, ch), (media.width, media.height), (camera.width, camera.height),
            media.webcam.get("layout", {}))
        screen.group = cam.group = screen.group or new_id()
        self.project.clips.append(cam)
        return cam

    def group_of(self, clip: Clip) -> list[Clip]:
        """Clips liés à `clip` (lui compris)."""
        if not clip.group:
            return [clip]
        return [c for c in self.project.clips if c.group == clip.group]

    def unlink(self, clip_id: str) -> None:
        for c in self.group_of(self.clip(clip_id)):
            c.group = ""

    def is_webcam(self, clip: Clip) -> bool:
        media = None if clip.is_text else self.project.find_media(clip.media_id)
        return media is not None and media.role == "webcam"

    def webcam_clips(self, clip_id: str) -> list[Clip]:
        """Clips de webcam liés au clip (un enregistrement découpé en a plusieurs)."""
        return [c for c in self.group_of(self.clip(clip_id)) if self.is_webcam(c)]

    def _recording_media(self, clip_id: str) -> MediaItem | None:
        """Média de l'écran d'un enregistrement dont le clip fait partie."""
        for c in self.group_of(self.clip(clip_id)):
            media = None if c.is_text else self.project.find_media(c.media_id)
            if media is not None and media.webcam:
                return media
        return None

    def _range_pieces(self, clips: list[Clip], start: int, end: int) -> list[Clip]:
        """Parties de `clips` comprises dans [start, end[ (coupées aux bornes)."""
        return [self.isolate(c.id, start, end) for c in list(clips)
                if c.start < end and start < c.end]

    def remove_webcam(self, clip_id: str, start: int, end: int) -> None:
        """Retire la webcam d'un enregistrement de `start` à `end` : elle s'efface puis
        revient en fondu ; en écran partagé, l'écran reprend toute l'image sur ce passage."""
        from montar.core.recording import FADE_SECONDS, zoom_keys

        clip = self.clip(clip_id)
        group = self.group_of(clip)
        cams = [c for c in group if self.is_webcam(c)]
        if not cams:
            raise TimelineError("ce clip n'a pas de webcam")
        media = self._recording_media(clip_id)
        layout = media.webcam.get("layout", {}) if media is not None else {}
        screens = [c for c in group if not self.is_webcam(c)]
        fade = max(1, round(FADE_SECONDS * self.fps))
        for piece in self._range_pieces(cams, start, end):
            left, right = self.neighbour(piece.id, "left"), self.neighbour(piece.id, "right")
            if left is not None and left.group == piece.group:
                left.fade_out = min(fade, left.duration // 2)
            if right is not None and right.group == piece.group:
                right.fade_in = min(fade, right.duration // 2)
            self.delete(piece.id)
        if not str(layout.get("position", "")).startswith("split"):
            return
        for piece in self._range_pieces(screens, start, end):
            left, right = self.neighbour(piece.id, "left"), self.neighbour(piece.id, "right")
            full = type(piece.transform)()
            piece.keyframes |= zoom_keys(
                piece.transform, full, piece.duration, fade,
                enter=left is not None and left.group == piece.group,
                leave=right is not None and right.group == piece.group)
            piece.transform = full

    def webcam_fullscreen(self, clip_id: str, start: int, end: int) -> None:
        """Webcam en plein écran de `start` à `end`, avec un zoom à l'entrée et à la sortie."""
        from montar.core.recording import (
            FADE_SECONDS,
            full_transform,
            small_transform,
            zoom_keys,
        )

        cams = self.webcam_clips(clip_id)
        if not cams:
            raise TimelineError("ce clip n'a pas de webcam")
        canvas = self.project.canvas_size
        for piece in self._range_pieces(cams, start, end):
            camera = self.media_of(piece)
            size = (camera.width, camera.height) if camera is not None else canvas
            left, right = self.neighbour(piece.id, "left"), self.neighbour(piece.id, "right")
            small = small_transform(canvas, size, piece.transform)
            full = full_transform(canvas, size)
            piece.keyframes |= zoom_keys(
                small, full, piece.duration, max(1, round(FADE_SECONDS * self.fps)),
                enter=left is not None and left.group == piece.group,
                leave=right is not None and right.group == piece.group)
            piece.transform = full

    def add_text(self, style: TextStyle, start: int, track_id: str | None = None,
                 duration: int | None = None) -> Clip:
        track = self.track(track_id) if track_id else (self.first_track("text")
                                                       or self.add_track("text"))
        if track.kind != "text":
            raise TimelineError("un texte se place sur une piste texte")
        clip = Clip("", track.id, 0, duration or TEXT_DEFAULT_SECONDS * self.fps,
                    text=copy.deepcopy(style))
        clip.start = self.free_start(track.id, start, clip.duration)
        self.project.clips.append(clip)
        return clip

    def move_clip(self, clip_id: str, track_id: str, start: int) -> Clip:
        clip = self.clip(clip_id)
        track = self.track(track_id)
        if not self.accepts_clip(track, clip):
            track = self.track(clip.track_id)
        self._drop_transitions(clip_id)
        clip.track_id = track.id
        clip.start = self.free_start(track.id, start, clip.duration, ignore=clip.id)
        return clip

    def move_clip_insert(self, clip_id: str, track_id: str, frame: int) -> Clip:
        """Déplace un clip en l'insérant à `frame` (bord d'un autre clip) : les clips qui
        suivent sur la piste d'arrivée, et ceux qui leur sont liés, se décalent pour lui
        faire la place. Sur la même piste, la place qu'il quitte se referme. Ses propres
        clips liés (webcam) le suivent."""
        clip = self.clip(clip_id)
        track = self.track(track_id)
        if not self.accepts_clip(track, clip):
            raise TimelineError("ce clip ne peut pas aller sur cette piste")
        moving = self.group_of(clip)
        ids = {c.id for c in moving}
        others = [c for c in self.clips_on(track.id) if c.id not in ids]
        # repère : le clip voisin du point d'insertion (il peut bouger entre-temps)
        after = next((c for c in others if c.start == frame), None)
        before = next((c for c in reversed(others) if c.end == frame), None)
        origin = clip.start
        if track.id == clip.track_id:
            left, right = self.neighbour(clip_id, "left"), self.neighbour(clip_id, "right")
            if clip.start <= frame <= clip.end or \
                    (after is not None and right is not None and after.id == right.id) or \
                    (before is not None and left is not None and before.id == left.id):
                return clip  # il y est déjà
            end = clip.end - self._overlap_after(clip)
            length = clip.duration - self._overlaps(clip)
            for c in moving:
                self._drop_transitions(c.id)
            self._ripple([(track.id, end, -length)], ignore=ids)
            if after is None and before is None and frame >= end:
                frame -= length
        else:
            for c in moving:
                self._drop_transitions(c.id)
        if after is not None:
            frame = after.start
        elif before is not None:
            frame = before.end
        # le clip et les siens ne comptent pas pendant qu'on leur fait la place
        self.project.clips = [c for c in self.project.clips if c.id not in ids]
        try:
            frame = self._open_cut(track.id, frame)
            self._ripple([(track.id, frame, clip.duration)])
        finally:
            self.project.clips += moving
        clip.track_id = track.id
        for c in moving:
            c.start = frame if c.id == clip.id else max(0, c.start + frame - origin)
        self._settle([c for c in moving if c.id != clip.id])
        return clip

    def _overlap_after(self, clip: Clip) -> int:
        after = self.transition_after(clip.id)
        return after.duration if after is not None else 0

    def _overlaps(self, clip: Clip) -> int:
        """Images que le clip partage avec ses voisins (transitions)."""
        return sum(t.duration for t in self.transitions_of(clip.id))

    def move_clips(self, clip_ids: list[str], delta: int) -> list[Clip]:
        """Décale ensemble plusieurs clips (sélection multiple), chacun sur sa piste ; refusé
        si l'un d'eux arrive avant le début ou sur un autre clip."""
        group = set(clip_ids)
        clips = [self.clip(cid) for cid in clip_ids]
        if not clips or delta == 0:
            return clips
        if min(c.start for c in clips) + delta < 0:
            raise TimelineError("les clips ne peuvent pas commencer avant le début")
        for c in clips:
            start, end = c.start + delta, c.end + delta
            for other in self.clips_on(c.track_id):
                if other.id not in group and other.start < end and start < other.end:
                    raise TimelineError("la place est déjà occupée")
        for c in clips:  # les transitions vers un clip resté en place disparaissent
            for t in self.transitions_of(c.id):
                if not {t.left_id, t.right_id} <= group:
                    self.project.transitions.remove(t)
            c.start += delta
        return clips

    def _aligned(self, clip: Clip, edge: str) -> list[Clip]:
        """Clips liés à `clip` dont le bord `edge` est au même endroit (l'écran et sa webcam :
        on les rogne ensemble)."""
        if not clip.group:
            return []
        at = clip.start if edge == "start" else clip.end
        return [c for c in self.group_of(clip) if c.id != clip.id
                and (c.start if edge == "start" else c.end) == at]

    def trim_bounds(self, clip_id: str, edge: str) -> tuple[int, int]:
        """Positions possibles du bord `edge` ("start" ou "end") du clip (et des clips liés
        rognés avec lui)."""
        low, high = self._trim_bounds_one(clip_id, edge)
        for mate in self._aligned(self.clip(clip_id), edge):
            mate_low, mate_high = self._trim_bounds_one(mate.id, edge)
            low, high = max(low, mate_low), min(high, mate_high)
        return low, max(low, high)

    def _trim_bounds_one(self, clip_id: str, edge: str) -> tuple[int, int]:
        clip = self.clip(clip_id)
        if self.timing_locked(clip):
            return (clip.start, clip.start) if edge == "start" else (clip.end, clip.end)
        if edge == "start" and self.transition_before(clip_id) is not None:
            return clip.start, clip.start  # bord occupé par une transition
        if edge == "end" and self.transition_after(clip_id) is not None:
            return clip.end, clip.end
        others = self.clips_on(clip.track_id, ignore=clip.id)
        other_transition = self.transition_after(clip_id) if edge == "start" else \
            self.transition_before(clip_id)
        reserved = other_transition.duration if other_transition else 0
        if edge == "start":
            prev_end = max((c.end for c in others if c.end <= clip.start), default=0)
            before = self.available_before(clip)
            low = prev_end if before is None else max(prev_end, clip.start - before)
            return low, clip.end - 1 - reserved
        next_start = min((c.start for c in others if c.start >= clip.end), default=None)
        after = self.available_after(clip)
        high = clip.start + after if after is not None else None
        limits = [x for x in (next_start, high) if x is not None]
        return clip.start + 1 + reserved, min(limits) if limits else 1 << 30

    def trim(self, clip_id: str, edge: str, frame: int) -> Clip:
        """Rogne le clip ; un clip lié dont le bord est au même endroit est rogné pareil."""
        clip = self.clip(clip_id)
        if edge not in ("start", "end"):
            raise TimelineError(f"bord inconnu : {edge}")
        low, high = self.trim_bounds(clip_id, edge)
        frame = max(low, min(high, frame))
        for mate in self._aligned(clip, edge):
            self._trim_one(mate, edge, frame)
        return self._trim_one(clip, edge, frame)

    def _trim_one(self, clip: Clip, edge: str, frame: int) -> Clip:
        if edge == "start":
            delta = frame - clip.start
            clip.start, clip.duration = frame, clip.duration - delta
            keyframes.shift(clip, -delta)  # les clés restent au même instant de la vidéo
            if self.available_before(clip) is not None and not clip.reverse:
                clip.source_in = max(0, clip.source_in + round(delta * clip.speed))
        elif edge == "end":
            if clip.reverse and self.media_of(clip) is not None:  # la fin montre le bas
                removed = clip.duration - (frame - clip.start)
                clip.source_in = max(0, clip.source_in + round(removed * clip.speed))
            clip.duration = frame - clip.start
        else:
            raise TimelineError(f"bord inconnu : {edge}")
        self._clamp_fades(clip)
        return clip

    def split(self, clip_id: str, frame: int) -> Clip | None:
        """Coupe le clip à `frame` ; renvoie la seconde partie (None si hors du clip)."""
        clip = self.clip(clip_id)
        if self.timing_locked(clip):
            return None
        before = self.transition_before(clip_id)
        after = self.transition_after(clip_id)
        low = clip.start + (before.duration if before else 0)
        high = clip.end - (after.duration if after else 0)
        if not low < frame < high:
            return None
        offset = frame - clip.start
        second = copy.deepcopy(clip)
        second.id = new_id()
        second.start, second.duration = frame, clip.duration - offset
        keyframes.shift(second, -offset)
        if clip.reverse and self.media_of(clip) is not None:
            # à l'envers : la première partie montre le haut de la plage, la seconde le bas
            clip.source_in += round(second.duration * clip.speed)
        elif self.available_before(clip) is not None:
            second.source_in = clip.source_in + round(offset * clip.speed)
        clip.duration, clip.fade_out, second.fade_in = offset, 0, 0
        self._clamp_fades(clip)
        self._clamp_fades(second)
        if after is not None:
            after.left_id = second.id
        self.project.clips.insert(self.project.clips.index(clip) + 1, second)
        return second

    def isolate(self, clip_id: str, start: int, end: int) -> Clip:
        """Coupe le clip aux deux bornes de la plage et renvoie la partie du milieu."""
        clip = self.clip(clip_id)
        start, end = max(clip.start, start), min(clip.end, end)
        if end <= start:
            raise TimelineError("plage vide")
        if self.timing_locked(clip) and (start, end) != (clip.start, clip.end):
            raise TimelineError("ce clip ne peut pas être coupé")
        middle = self.split(clip_id, start) if start > clip.start else clip
        if middle is None:
            raise TimelineError("impossible de couper ici (transition)")
        if end < middle.end and self.split(middle.id, end) is None:
            raise TimelineError("impossible de couper ici (transition)")
        return middle

    def split_at(self, frame: int, clip_id: str | None = None) -> list[Clip]:
        """Coupe le clip indiqué, ou à défaut tous les clips sous la tête de lecture."""
        if clip_id:  # le clip et ceux qui lui sont liés
            targets = [c.id for c in self.group_of(self.clip(clip_id))
                       if c.start < frame < c.end]
        else:
            targets = [c.id for c in self.clips_at(frame)]
        parts = [part for cid in targets if (part := self.split(cid, frame)) is not None]
        # chaque côté de la coupe forme son propre groupe de clips liés
        for group in {p.group for p in parts if p.group}:
            after = new_id()
            for c in self.project.clips:
                if c.group == group and c.start >= frame:
                    c.group = after
        return parts

    def delete(self, clip_id: str, ripple: bool = False) -> None:
        if ripple:
            self.delete_many([clip_id], ripple=True)
            return
        clip = self.clip(clip_id)
        self._drop_transitions(clip_id)
        self.project.clips.remove(clip)

    def delete_many(self, clip_ids: list[str], ripple: bool = False) -> None:
        """Supprime des clips ; avec `ripple`, chaque piste referme son espace et les clips
        liés aux clips décalés (webcam d'un enregistrement, sur une autre piste) suivent."""
        clips = [self.clip(cid) for cid in dict.fromkeys(clip_ids)]
        if not ripple:
            for c in clips:
                self.delete(c.id)
            return
        # clips liés supprimés ensemble : une seule fermeture, menée par le plus long (l'écran,
        # sur la piste la plus basse à durée égale)
        order = {t.id: i for i, t in enumerate(self.project.tracks)}
        batches: dict[tuple, list[Clip]] = {}
        for c in clips:
            batches.setdefault((c.group, c.start) if c.group else (c.id,), []).append(c)
        for batch in sorted(batches.values(), key=lambda b: -max(c.start for c in b)):
            batch.sort(key=lambda c: (-c.duration, -order[c.track_id]))
            points = [(c.track_id, c.end - self._overlap_after(c),
                       self._overlaps(c) - c.duration) for c in batch]
            for c in batch:
                self.delete(c.id)
            self._ripple(points)

    def duplicate_many(self, clip_ids: list[str]) -> list[Clip]:
        """Duplique des clips ; les copies de clips liés forment leur propre groupe et se
        posent ensemble, à la première place libre pour toutes."""
        batches: dict[str, list[Clip]] = {}
        for cid in dict.fromkeys(clip_ids):
            clip = self.clip(cid)
            batches.setdefault(clip.group or clip.id, []).append(clip)
        copies = []
        for batch in batches.values():
            if len(batch) == 1:
                copies.append(self.duplicate(batch[0].id))
                continue
            offset = max(c.end for c in batch) - min(c.start for c in batch)
            while (hit := next((o.end - c.start for c in batch for o in self.clips_on(c.track_id)
                                if o.start < c.end + offset and c.start + offset < o.end),
                               None)) is not None:
                offset = hit
            group = new_id()
            for c in batch:
                copy_ = copy.deepcopy(c)
                copy_.id, copy_.group, copy_.start = new_id(), group, c.start + offset
                self.project.clips.append(copy_)
                copies.append(copy_)
        return copies

    def duplicate(self, clip_id: str) -> Clip:
        """Copie du clip, posée juste après lui ; elle n'est liée à aucun autre clip."""
        clip = self.clip(clip_id)
        copy_ = copy.deepcopy(clip)
        copy_.id = new_id()
        copy_.group = ""
        end = max(clip.end, self.neighbour(clip_id, "right").end
                  if self.transition_after(clip_id) else clip.end)
        copy_.start = self.free_start(clip.track_id, end, clip.duration)
        self.project.clips.append(copy_)
        return copy_

    def _fits(self, track_id: str, spans: list[tuple[int, int]]) -> bool:
        clips = self.clips_on(track_id)
        return all(c.end <= start or c.start >= end for start, end in spans for c in clips)

    def paste(self, clips: list[Clip], frame: int) -> list[Clip]:
        """Colle des copies de clips (presse-papiers) : le plus tôt démarre à `frame`, les
        écarts entre eux sont gardés. Chaque piste d'origine va sur elle-même si la place
        est libre, sinon sur une autre piste du même type, sinon sur une nouvelle piste.
        Les clips liés copiés ensemble restent liés entre eux."""
        known = {t.id: t for t in self.project.tracks}
        clips = [c for c in clips if c.is_text or self.project.find_media(c.media_id)]
        if not clips:
            return []
        first = min(c.start for c in clips)
        by_track: dict[str, list[Clip]] = {}
        for c in clips:
            by_track.setdefault(c.track_id, []).append(c)
        order = {t.id: i for i, t in enumerate(self.project.tracks)}
        # du bas vers le haut : une nouvelle piste vidéo se pose au-dessus de la précédente
        sources = sorted(by_track, key=lambda tid: -order.get(tid, -1))
        groups: dict[str, str] = {}
        pasted: list[Clip] = []
        used: set[str] = set()
        for source in sources:
            items = by_track[source]
            kind = known[source].kind if source in known else (
                "text" if items[0].is_text else
                "audio" if self.project.find_media(items[0].media_id).kind == "audio"
                else "video")
            spans = [(frame + c.start - first, frame + c.start - first + c.duration)
                     for c in items]
            candidates = [source] if source in known else []
            candidates += [t.id for t in self.project.tracks
                           if t.kind == kind and t.id != source]
            target = next((tid for tid in candidates if tid not in used
                           and not self.track(tid).locked and self._fits(tid, spans)), None)
            if target is None:
                target = self.add_track(kind).id
            used.add(target)
            for c, (start, _end) in zip(items, spans, strict=True):
                copy_ = copy.deepcopy(c)
                copy_.id = new_id()
                copy_.track_id = target
                copy_.start = start
                copy_.group = groups.setdefault(c.group, new_id()) if c.group else ""
                self.project.clips.append(copy_)
                pasted.append(copy_)
        return pasted

    SETTINGS = ("color", "preset", "preset_amount", "effects", "grade", "volume", "audio")

    def paste_settings(self, source: Clip, clip_ids: list[str]) -> list[Clip]:
        """Applique l'étalonnage, les filtres, les effets et le son de `source` aux clips."""
        changed = []
        for cid in dict.fromkeys(clip_ids):
            clip = self.clip(cid)
            if clip.id == source.id or self.track(clip.track_id).locked:
                continue
            for name in self.SETTINGS:
                setattr(clip, name, copy.deepcopy(getattr(source, name)))
            changed.append(clip)
        return changed

    def _synced(self, clip: Clip) -> list[Clip]:
        """Clips liés qui jouent exactement en même temps que `clip` (même début, même
        durée) : l'écran et sa webcam changent de vitesse ou de sens ensemble."""
        return [c for c in self.group_of(clip) if c.id != clip.id
                and c.start == clip.start and c.duration == clip.duration]

    def set_speed(self, clip_id: str, speed: float) -> Clip:
        """Change la vitesse ; la durée suit, les clips suivants de la piste se décalent et
        les transitions sont gardées (raccourcies si le clip devient trop court). Les clips
        liés joués en même temps (webcam d'un enregistrement, même découpée) suivent."""
        clip = self.clip(clip_id)
        if self.media_of(clip) is None or self.media_of(clip).kind == "image":
            raise TimelineError("la vitesse ne s'applique qu'aux vidéos et aux sons")
        speed = max(MIN_SPEED, min(MAX_SPEED, round(speed, 3)))
        for edge in (clip.start, clip.end):  # la webcam d'un seul tenant : coupée au même endroit
            for mate in self.group_of(clip):
                if mate.track_id != clip.track_id and mate.start < edge < mate.end:
                    self.split(mate.id, edge)
        mates = [c for c in self.group_of(clip) if c.track_id != clip.track_id
                 and clip.start <= c.start and c.end <= clip.end]
        if any(self.timing_locked(c) for c in (clip, *mates)):
            raise TimelineError("retirez d'abord l'effet qui fixe la vitesse de ce clip")
        if speed == clip.speed:
            return clip
        chosen = clip
        if not self.transitions_of(clip.id):  # mène : celui dont une transition est à garder
            clip = next((c for c in mates if self.transitions_of(c.id)
                         and (c.start, c.end, c.speed) == (clip.start, clip.end, clip.speed)),
                        clip)
            mates = [c for c in mates if c.id != clip.id] + ([chosen] if clip is not chosen
                                                             else [])
        links = [(t.left_id, t.right_id, t.kind, t.duration)
                 for t in self.transitions_of(clip.id)]
        for _left, _right, _kind, _duration in links:
            self.remove_transition(self.transitions_of(clip.id)[0].id)
        loose = [self.clip(cid) for m in mates for t in self.transitions_of(m.id)
                 for cid in (t.left_id, t.right_id)]
        start, old_end, ratio = clip.start, clip.end, clip.speed / speed
        self._set_speed_one(clip, start, old_end, ratio)
        for mate in mates:
            self._drop_transitions(mate.id)
            self._set_speed_one(mate, start, old_end, ratio, clip.end)
        points = dict.fromkeys([clip.track_id, *(c.track_id for c in mates)])
        self._ripple([(track_id, old_end, clip.end - old_end) for track_id in points],
                     ignore={clip.id, *(c.id for c in mates)})
        for left, right, kind, duration in links:
            try:
                self.add_transition(left, right, kind, duration)
            except TimelineError:
                pass  # clip devenu trop court pour une transition
        self._settle(loose)
        return chosen

    def _set_speed_one(self, clip: Clip, origin: int, old_end: int, ratio: float,
                       limit: int | None = None) -> None:
        """Étire ou resserre un clip autour de `origin` : durées multipliées par `ratio`."""
        first = origin + round((clip.start - origin) * ratio)
        last = max(first + 1, origin + round((clip.end - origin) * ratio))
        if limit is not None:
            first = min(first, limit - 1)
            last = max(first + 1, min(last, limit))
        media = self.media_of(clip)
        if media is not None and media.kind != "image":
            clip.speed = round(max(MIN_SPEED, min(MAX_SPEED, clip.speed / ratio)), 3)
        clip.start, clip.duration = first, last - first
        clip.duration = min(clip.duration, self.available_after(clip) or clip.duration)
        self._clamp_fades(clip)

    def set_reverse(self, clip_id: str, reverse: bool) -> Clip:
        clip = self.clip(clip_id)
        for mate in self._synced(clip):
            self._set_reverse_one(mate, reverse)
        return self._set_reverse_one(clip, reverse)

    def _set_reverse_one(self, clip: Clip, reverse: bool) -> Clip:
        media = self.media_of(clip)
        if media is None or media.kind == "image":
            raise TimelineError("la lecture inversée ne s'applique qu'aux vidéos et aux sons")
        if self.timing_locked(clip):
            raise TimelineError("retirez d'abord l'effet qui fixe la vitesse de ce clip")
        clip.reverse = reverse
        return clip

    def insert_freeze(self, clip_id: str, frame: int, image: MediaItem,
                      duration: int) -> Clip:
        """Image fixe : coupe le clip à `frame`, décale la suite de `duration` images et place
        l'image à cet endroit."""
        clip = self.clip(clip_id)
        if self.track(clip.track_id).kind != "video":
            raise TimelineError("une image fixe se place sur une piste vidéo")
        if not clip.start <= frame < clip.end:
            raise TimelineError("placez la tête de lecture sur le clip")
        before = self.transition_before(clip_id)
        if before is not None and frame < clip.start + before.duration:
            raise TimelineError("impossible de couper ici (transition)")
        if frame > clip.start:  # le clip et les siens (webcam), au même endroit
            others = {c.id for c in self.group_of(clip)}
            self.split_at(frame, clip_id)
            if any(c.start < frame < c.end for c in self.project.clips if c.id in others):
                raise TimelineError("impossible de couper ici (transition)")
        self._ripple([(clip.track_id, frame, duration)])
        still = Clip(image.id, clip.track_id, frame, max(1, duration))
        still.transform = copy.deepcopy(clip.transform)
        self.project.clips.append(still)
        return still

    def detach_audio(self, clip_id: str) -> Clip:
        """Place le son d'un clip vidéo sur une piste audio et coupe le son du clip vidéo."""
        clip = self.clip(clip_id)
        media = self.media_of(clip)
        if media is None or media.kind != "video" or not media.has_audio:
            raise TimelineError("ce clip n'a pas de son à détacher")
        track = self.first_track("audio") or self.add_track("audio")
        audio = Clip(media.id, track.id, 0, clip.duration, source_in=clip.source_in,
                     speed=clip.speed, reverse=clip.reverse, volume=clip.volume,
                     fade_in=clip.fade_in, fade_out=clip.fade_out,
                     audio=copy.deepcopy(clip.audio))
        if any(c.start < clip.end and clip.start < c.end for c in self.clips_on(track.id)):
            track = self.add_track("audio")
            audio.track_id = track.id
        audio.start = self.free_start(track.id, clip.start, clip.duration)
        clip.volume = 0.0
        keyframes.set_volume_points(audio, clip.keyframes.pop(keyframes.VOLUME, []))
        self.project.clips.append(audio)
        return audio

    # --- marqueurs -------------------------------------------------------------------

    def markers(self) -> list[Marker]:
        return sorted(self.project.markers, key=lambda m: m.frame)

    def marker(self, marker_id: str) -> Marker:
        for m in self.project.markers:
            if m.id == marker_id:
                return m
        raise TimelineError(f"marqueur inconnu : {marker_id}")

    def toggle_marker(self, frame: int) -> Marker | None:
        """Ajoute un marqueur à `frame`, ou retire celui qui s'y trouve déjà."""
        existing = next((m for m in self.project.markers if m.frame == frame), None)
        if existing is not None:
            self.project.markers.remove(existing)
            return None
        number = len(self.project.markers) + 1
        marker = Marker(max(0, frame), _("Marqueur {n}").format(n=number))
        self.project.markers.append(marker)
        return marker

    def move_marker(self, marker_id: str, frame: int) -> None:
        self.marker(marker_id).frame = max(0, frame)

    def rename_marker(self, marker_id: str, name: str) -> None:
        self.marker(marker_id).name = name.strip()

    def remove_marker(self, marker_id: str) -> None:
        self.project.markers.remove(self.marker(marker_id))

    def adjacent_marker(self, frame: int, direction: int) -> Marker | None:
        """Marqueur suivant (direction 1) ou précédent (-1) de `frame`."""
        markers = self.markers()
        if direction > 0:
            return next((m for m in markers if m.frame > frame), None)
        return next((m for m in reversed(markers) if m.frame < frame), None)

    # --- graphismes ---------------------------------------------------------------------

    def add_overlay(self, media: MediaItem, start: int, below: bool = False) -> Clip:
        """Place une image à `start` exactement, sur une piste vidéo libre à cet endroit :
        au-dessus de la piste principale (élément, cadre…) ou, avec `below`, en dessous de
        toutes (arrière-plan). Une piste est ajoutée au besoin."""
        duration = max(1, self.default_duration(media))
        video = [t for t in self.project.tracks if t.kind == "video"]  # de haut en bas
        candidates = video[-1:] if below else video[:-1]
        track = next((t for t in candidates
                      if self.free_start(t.id, start, duration) == start), None)
        if track is None:
            low, high = self.track_block("video")
            track = self.insert_track("video", high if below else low)
        clip = Clip(media.id, track.id, max(0, start), duration)
        self.project.clips.append(clip)
        return clip

    # --- voix off ----------------------------------------------------------------------

    def add_voice_over(self, media: MediaItem, start: int, trim: int = 0) -> Clip:
        """Place un enregistrement à `start` exactement, sur une piste « Voix off » libre à cet
        endroit (créée au besoin) ; les `trim` premières images (son capté avant le début de
        la lecture) sont retirées."""
        trim = max(0, min(trim, self.default_duration(media) - 1))
        duration = max(1, self.default_duration(media) - trim)
        tracks = [t for t in self.project.tracks if t.kind == "audio"]
        tracks.sort(key=lambda t: t.name != _(VOICE_OVER_TRACK))  # les pistes « Voix off » d'abord
        track = next((t for t in tracks if t.name == _(VOICE_OVER_TRACK)
                      and self.free_start(t.id, start, duration) == start), None)
        if track is None:
            track = self.add_track("audio")
            track.name = _(VOICE_OVER_TRACK)
            track.voice = True
        clip = Clip(media.id, track.id, max(0, start), duration)
        clip.source_in = trim
        self.project.clips.append(clip)
        return clip

    def sound_tail(self) -> tuple[int, list[Clip]]:
        """(fin de la dernière image, sons qui la dépassent d'au moins une seconde).

        Le film dure autant que le clip le plus long : une musique de 70 s sous 15 s d'images
        laisse 55 s d'écran noir. Les pistes de voix et les pistes verrouillées ne comptent
        pas, ni un son posé entièrement après les images (placé là exprès)."""
        kinds = {t.id: t for t in self.project.tracks}
        end = max((c.end for c in self.project.clips
                   if kinds[c.track_id].kind != "audio"), default=0)
        sounds = [c for c in self.project.clips
                  if kinds[c.track_id].kind == "audio" and not kinds[c.track_id].voice
                  and not kinds[c.track_id].locked
                  and c.start < end and c.end >= end + self.fps]
        return end, sounds

    def cut_sound_tail(self) -> list[Clip]:
        """Arrête les sons à la dernière image, sur un fondu de sortie de deux secondes
        (sauf si le clip en a déjà un)."""
        end, sounds = self.sound_tail()
        for clip in sounds:
            self.trim(clip.id, "end", end)
            if clip.fade_out == 0:
                clip.fade_out = min(TAIL_FADE * self.fps, clip.duration // 2)
        return sounds

    def add_track(self, kind: str) -> Track:
        if kind not in TRACK_KINDS:
            raise TimelineError(f"type de piste inconnu : {kind}")
        track = Track(kind, _(TRACK_NAMES[kind]))
        tracks = self.project.tracks
        if kind == "text":  # au-dessus de tout
            tracks.insert(0, track)
        elif kind == "video":  # au-dessus des autres pistes vidéo, sous les textes
            tracks.insert(sum(1 for t in tracks if t.kind == "text"), track)
        else:
            tracks.append(track)
        return track

    def track_block(self, kind: str) -> tuple[int, int]:
        """Indices (début, fin) où une piste du type peut se placer : textes, vidéos, audio."""
        rank = TRACK_KINDS.index(kind)
        low = sum(1 for t in self.project.tracks if TRACK_KINDS.index(t.kind) < rank)
        return low, low + sum(1 for t in self.project.tracks if t.kind == kind)

    def insert_track(self, kind: str, index: int) -> Track:
        """Nouvelle piste à la position `index`, ramenée parmi les pistes du même type."""
        if kind not in TRACK_KINDS:
            raise TimelineError(f"type de piste inconnu : {kind}")
        low, high = self.track_block(kind)
        track = Track(kind, _(TRACK_NAMES[kind]))
        self.project.tracks.insert(max(low, min(high, index)), track)
        return track

    def move_track(self, track_id: str, index: int) -> None:
        """Déplace une piste vers la position `index` (comptée avant le déplacement)."""
        track = self.track(track_id)
        tracks = self.project.tracks
        old = tracks.index(track)
        tracks.remove(track)
        if index > old:
            index -= 1
        low, high = self.track_block(track.kind)
        tracks.insert(max(low, min(high, index)), track)

    def move_clip_to_new_track(self, clip_id: str, index: int, start: int) -> Clip:
        """Déplace un clip sur une nouvelle piste insérée à la position `index`."""
        clip = self.clip(clip_id)
        track = self.insert_track(self.track(clip.track_id).kind, index)
        return self.move_clip(clip_id, track.id, start)

    def remove_track(self, track_id: str) -> None:
        track = self.track(track_id)
        if track.kind != "text" and sum(1 for t in self.project.tracks
                                        if t.kind == track.kind) <= 1:
            raise TimelineError("il faut garder au moins une piste de ce type")
        self.project.tracks.remove(track)
        self.project.clips = [c for c in self.project.clips if c.track_id != track_id]
        self.sanitize()

    def remove_media(self, media_id: str) -> None:
        media = self.project.find_media(media_id)
        camera = self.project.webcam_of(media) if media is not None else None
        removed = {media_id} | ({camera.id} if camera is not None else set())
        self.project.media = [m for m in self.project.media if m.id not in removed]
        self.project.clips = [c for c in self.project.clips if c.media_id not in removed
                              or c.is_text]
        self.sanitize()

    def fit_canvas_to(self, media_id: str, with_fps: bool = False) -> None:
        """Toile du projet à la taille du média (format connu s'il correspond, sinon libre) ;
        avec `with_fps`, le projet prend aussi sa fréquence d'images."""
        from montar.core import formats

        media = self.project.find_media(media_id)
        if media is None or media.kind not in ("video", "image") or not media.width:
            raise TimelineError("la taille de ce média est inconnue")
        aspect, resolution, size = formats.format_for(media.width, media.height)
        fps = None
        if with_fps and media.kind == "video" and media.fps:
            fps = min(formats.FRAME_RATES, key=lambda r: abs(r - media.fps))
        self.set_format(aspect, resolution, size, fps)

    def set_format(self, aspect: str, resolution: str, size: tuple[int, int] | None = None,
                   fps: int | None = None) -> None:
        """Format de la toile ; une autre fréquence d'images convertit positions et durées."""
        old_fps = self.project.fps
        try:
            self.project.set_format(aspect, resolution, size, fps)
        except ValueError as exc:
            raise TimelineError(str(exc)) from exc
        if fps is not None and fps != old_fps:
            self._retime(old_fps, fps)

    def _retime(self, old: int, new: int) -> None:
        """Positions et durées (en images) converties à une autre fréquence."""
        k = new / old
        for c in self.project.clips:
            end = round(c.end * k)
            c.start = round(c.start * k)
            c.duration = max(1, end - c.start)
            c.source_in = round(c.source_in * k)
            c.fade_in, c.fade_out = round(c.fade_in * k), round(c.fade_out * k)
            self._clamp_fades(c)
            c.keyframes = {name: [[p[0] * k, p[1]] for p in points]
                           for name, points in c.keyframes.items()}
        for t in list(self.project.transitions):  # recouvrement exact des deux clips
            left = next((c for c in self.project.clips if c.id == t.left_id), None)
            right = next((c for c in self.project.clips if c.id == t.right_id), None)
            if left is not None and right is not None:
                t.duration = left.end - right.start
                if t.duration < 1:
                    self.project.transitions.remove(t)
        for track in self.project.tracks:  # clips d'une image, arrondis sur leur voisin
            cursor = 0
            for c in self.clips_on(track.id):
                before = self.transition_before(c.id)
                late = cursor - (before.duration if before is not None else 0) - c.start
                if late > 0:
                    c.start, c.duration = c.start + late, max(1, c.duration - late)
                cursor = c.end
        for m in self.project.markers:
            m.frame = round(m.frame * k)
        for sub in self.project.subtitles:
            sub.start, sub.end = round(sub.start * k), max(round(sub.start * k) + 1,
                                                           round(sub.end * k))

    # --- transitions (modifications) -------------------------------------------------

    def add_transition(self, left_id: str, right_id: str, kind: str = "dissolve",
                       duration: int | None = None) -> Transition:
        left, right = self.clip(left_id), self.clip(right_id)
        track = self.track(left.track_id)
        if right.track_id != track.id or right.start != left.end:
            raise TimelineError("une transition relie deux clips qui se suivent sur une piste")
        if not transition_allowed(kind, track.kind):
            kind = "dissolve"
        if self.transition_after(left_id) or self.transition_before(right_id):
            raise TimelineError("ces clips sont déjà reliés par une transition")
        limit = self.max_transition(left, right)
        if limit < 2:
            raise TimelineError("les clips sont trop courts pour une transition")
        # leurs clips liés qui se suivent aussi (webcams) : fondu de même durée
        twins = [(a, b) for a, b in self._twin_clips(left, right)
                 if self.max_transition(a, b) >= 2]
        limit = min([limit, *(self.max_transition(a, b) for a, b in twins)])
        length = max(2, min(limit, duration or self.fps))
        transition = Transition(track.id, left_id, right_id, kind, length)
        self.project.transitions.append(transition)
        self.project.transitions += [Transition(a.track_id, a.id, b.id, "dissolve", length)
                                     for a, b in twins]
        self._ripple([(track.id, right.start, -length)])
        return transition

    def _twin_clips(self, left: Clip, right: Clip) -> list[tuple[Clip, Clip]]:
        """Clips liés à `left` et à `right` qui se suivent, comme eux, sur une autre piste."""
        if not left.group or not right.group:
            return []
        return [(a, b) for a in self.group_of(left) for b in self.group_of(right)
                if a.track_id == b.track_id != left.track_id and a.id != b.id
                and a.end == b.start == left.end
                and not self.transition_after(a.id) and not self.transition_before(b.id)]

    def _twin_transitions(self, t: Transition) -> list[Transition]:
        """Transitions des clips liés (webcams) posées en même temps que `t`."""
        left, right = self.clip(t.left_id), self.clip(t.right_id)
        if not left.group or not right.group:
            return []
        lefts = {c.id for c in self.group_of(left)}
        rights = {c.id for c in self.group_of(right)}
        return [o for o in self.project.transitions if o.track_id != t.track_id
                and o.left_id in lefts and o.right_id in rights and o.duration == t.duration]

    def set_transition(self, transition_id: str, kind: str | None = None,
                       duration: int | None = None) -> Transition:
        t = self.transition(transition_id)
        if kind is not None:
            if transition_allowed(kind, self.track(t.track_id).kind):
                t.kind = kind
        if duration is not None:
            right = self.clip(t.right_id)
            linked = [t, *self._twin_transitions(t)]
            limits = []
            for o in linked:
                a, b = self.clip(o.left_id), self.clip(o.right_id)
                limits.append(self.max_transition(a, b))
            length = max(2, min(*limits, duration))
            delta = t.duration - length
            for o in linked:
                o.duration = length
            self._ripple([(t.track_id, right.start, delta)])
        return t

    def remove_transition(self, transition_id: str) -> None:
        t = self.transition(transition_id)
        right = self.clip(t.right_id)
        for o in [t, *self._twin_transitions(t)]:
            self.project.transitions.remove(o)
        self._ripple([(t.track_id, right.start, t.duration)])

    def fit_to_media(self, clip_id: str) -> Clip:
        """Après remplacement du média (par une version modifiée, plus courte par exemple) :
        le clip garde sa place mais ne dépasse plus la fin du média."""
        clip = self.clip(clip_id)
        media = self.media_of(clip)
        length = media.length_frames(self.fps) if media is not None else None
        if length is None:
            return clip
        if clip.source_in >= length:
            clip.source_in = 0
        available = max(1, int((length - clip.source_in) / clip.speed))
        if clip.duration > available:
            clip.duration = available
            after = self.transition_after(clip_id)
            if after is not None:  # la transition garde ce qui recouvre encore la suite
                right = self.clip(after.right_id)
                after.duration = clip.end - right.start
                if after.duration < 2:
                    self.project.transitions.remove(after)
                    clip.duration = min(available, right.start - clip.start)
            self._clamp_fades(clip)
            self.sanitize()
        return clip

    def sanitize(self) -> None:
        """Retire les transitions dont les clips ne sont plus en place."""
        ids = {c.id: c for c in self.project.clips}
        kept = []
        for t in self.project.transitions:
            left, right = ids.get(t.left_id), ids.get(t.right_id)
            if (left is not None and right is not None and left.track_id == t.track_id
                    and right.track_id == t.track_id and left.end - right.start == t.duration):
                kept.append(t)
        self.project.transitions = kept

    def shift_after(self, track_id: str, frame: int, delta: int,
                    ignore: str | None = None) -> None:
        """Décale de `delta` les clips de la piste commençant à `frame` ou après, et ceux
        qui leur sont liés sur d'autres pistes."""
        self._ripple([(track_id, frame, delta)], {ignore} if ignore else None)

    def _pieces(self, a: Clip, b: Clip) -> bool:
        """`b` est-il la suite exacte de `a` (même média, mêmes réglages, vitesse normale) ?"""
        keep = ("id", "start", "duration", "source_in", "fade_in", "fade_out")
        fields_a = {k: v for k, v in a.__dict__.items() if k not in keep}
        fields_b = {k: v for k, v in b.__dict__.items() if k not in keep}
        return (fields_a == fields_b and a.speed == 1.0 and not a.reverse and not a.is_text
                and not a.modules and not a.keyframes and a.end == b.start
                and a.source_in + a.duration == b.source_in
                and self.transition_after(a.id) is None)

    def _absorb(self, left: Clip, right: Clip) -> Clip:
        after = self.transition_after(right.id)
        left.duration += right.duration
        left.fade_out = right.fade_out
        if after is not None:
            after.left_id = left.id
        self.project.clips.remove(right)
        return left

    def merge_contiguous(self, clip_id: str) -> Clip:
        """Réunit le clip avec ses voisins s'ils sont la suite exacte du même média
        (mêmes réglages, vitesse normale) : l'inverse d'une coupe."""
        clip = self.clip(clip_id)
        for side in ("left", "right"):
            other = self.neighbour(clip.id, side)
            if other is None:
                continue
            left, right = (other, clip) if side == "left" else (clip, other)
            if self._pieces(left, right):
                clip = self._absorb(left, right)
        return clip

    def merge_group(self, clip_ids: list[str]) -> list[Clip]:
        """Clips à unifier, dans l'ordre : sur une même piste, chacun suivi du suivant sans
        espace (bord à bord ou par une transition) ; TimelineError sinon."""
        clips = sorted((self.clip(cid) for cid in dict.fromkeys(clip_ids)),
                       key=lambda c: c.start)
        if len(clips) < 2:
            raise TimelineError("sélectionnez au moins deux clips qui se suivent")
        if len({c.track_id for c in clips}) > 1:
            raise TimelineError("les clips à unifier doivent être sur la même piste")
        if any(c.is_text for c in clips):
            raise TimelineError("les textes ne peuvent pas être unifiés")
        on_track = self.clips_on(clips[0].track_id)
        for a, b in zip(clips, clips[1:], strict=False):
            t = self.transition_after(a.id)
            touching = a.end == b.start or (t is not None and t.right_id == b.id)
            if not touching or on_track.index(b) != on_track.index(a) + 1:
                raise TimelineError("les clips doivent se suivre, sans espace entre eux")
        return clips

    def join_pieces(self, clip_ids: list[str]) -> Clip | None:
        """Recolle, sans nouveau calcul, des morceaux consécutifs d'un même média (l'inverse
        de coupes) ; None (rien n'est modifié) si les clips ne le sont pas."""
        clips = self.merge_group(clip_ids)
        if not all(self._pieces(a, b) for a, b in zip(clips, clips[1:], strict=False)):
            return None
        first = clips[0]
        for other in clips[1:]:
            self._absorb(first, other)
        return first

    def replace_with_media(self, clip_ids: list[str], media: MediaItem) -> Clip:
        """Remplace des clips qui se suivent par un seul clip du média `media` (rendu de ces
        clips), à la même place ; les transitions avec les clips voisins sont gardées."""
        clips = self.merge_group(clip_ids)
        track_id, start, end = clips[0].track_id, clips[0].start, clips[-1].end
        if self.project.find_media(media.id) is None:
            self.project.media.append(media)
        clip = Clip(media.id, track_id, start, end - start)
        before, after = self.transition_before(clips[0].id), self.transition_after(clips[-1].id)
        if before is not None:
            before.right_id = clip.id
        if after is not None:
            after.left_id = clip.id
        for c in clips:
            self._drop_transitions(c.id)
            self.project.clips.remove(c)
        self.project.clips.append(clip)
        return clip

    def _drop_transitions(self, clip_id: str) -> None:
        self.project.transitions = [t for t in self.project.transitions
                                    if clip_id not in (t.left_id, t.right_id)]


def snapshot(project: Project) -> bytes:
    """Copie de l'état modifiable du projet (pour annuler / rétablir), sérialisée : bien
    plus rapide qu'une copie objet par objet (2,6 ms au lieu de 21 ms pour 300 clips), et
    deux états identiques donnent les mêmes octets (comparaison immédiate)."""
    return pickle.dumps((project.media, project.tracks, project.clips, project.transitions,
                         project.markers, project.subtitles, project.subtitle_style,
                         project.subtitles_shown, project.mastering,
                         (project.aspect, project.resolution, project.fps, project.width,
                          project.height)), protocol=pickle.HIGHEST_PROTOCOL)


def restore(project: Project, state: bytes) -> None:
    (project.media, project.tracks, project.clips, project.transitions,
     project.markers, project.subtitles, project.subtitle_style,
     project.subtitles_shown, project.mastering,
     (project.aspect, project.resolution, project.fps, project.width,
      project.height)) = pickle.loads(state)
