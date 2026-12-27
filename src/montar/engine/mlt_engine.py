# SPDX-License-Identifier: GPL-3.0-or-later
"""Implémentation du moteur avec MLT 7 (bindings Python « mlt7 »)."""
from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import locale
import logging
import math
import os
import struct
import sys
import threading
import time
import zlib
from math import gcd

from montar.core.keyframes import ANIMATABLE, VOLUME, volume_levels
from montar.engine.base import (
    AudioOutput,
    Canvas,
    ClipSpec,
    Engine,
    EngineUnavailable,
    ExportJob,
    Source,
    SourceError,
    TimelineSpec,
    TrackSpec,
)
from montar.engine.geometry import affine_rect, crop_pixels, placement
from montar.engine.grading import grade_filters
from montar.engine.looks import color_filters, effect_filters, preset_filters
from montar.engine.lumas import PATTERNS as LUMA_PATTERNS
from montar.engine.lumas import softness as luma_softness
from montar.engine.sound import audio_filters
from montar.platform import windows

try:
    import mlt7 as mlt
except ImportError:  # pragma: no cover - dépend de l'installation
    mlt = None

log = logging.getLogger(__name__)

_init_lock = threading.Lock()
# Accès au moteur réservé à un fil à la fois : la lecture de l'aperçu, les rendus demandés
# par l'interface et les exports en tâche de fond se partagent MLT, dont une partie
# (création des producteurs et des filtres, modules chargés à la demande) n'est pas prévue
# pour deux fils à la fois ; le rendu d'une image se fait sans le verrou de Python.
ENGINE_LOCK = threading.RLock()
_factory_ready = False

# Modules MLT liés à Qt 5 : chargés dans montar (Qt 6), ils font cohabiter deux versions
# de Qt dans le même processus et peuvent figer l'interface. Les images passent alors par
# le module « pixbuf ».
_DENIED_MODULES = ("libmltqt", "libmltglaxnimate")

AUDIO_FREQUENCY = 48000
AUDIO_CHANNELS = 2

# Valeurs de la propriété « hide » d'une piste MLT.
_HIDE_VIDEO, _HIDE_AUDIO = 1, 2


_lib_get_image = None


def _native_get_image():
    """`mlt_frame_get_image` appelé via ctypes : contrairement aux bindings SWIG, l'appel
    libère le verrou global de Python, et l'interface reste fluide pendant le rendu."""
    global _lib_get_image
    if _lib_get_image is None:
        try:
            # Linux : libmlt-7.so.7 ; Windows (MSYS2) : libmlt-7.dll, à côté de l'exécutable
            name = ctypes.util.find_library("mlt-7") or ctypes.util.find_library("libmlt-7") \
                or ("libmlt-7.dll" if sys.platform == "win32" else "libmlt-7.so.7")
            lib = ctypes.CDLL(name)
            fn = lib.mlt_frame_get_image
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                           ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                           ctypes.POINTER(ctypes.c_int), ctypes.c_int]
            fn.restype = ctypes.c_int
            _lib_get_image = fn
        except (OSError, AttributeError) as exc:
            log.warning("rendu natif indisponible, repli sur les bindings : %s", exc)
            _lib_get_image = False
    return _lib_get_image or None


def _structure(spec: TimelineSpec) -> tuple:
    """Ce qui impose de reconstruire le graphe ; les réglages des clips en sont exclus."""
    tracks = []
    for t in spec.tracks:
        clips = tuple((c.path, c.kind, c.start, c.duration, c.source_in, c.speed, c.media_size,
                       c.reverse, c.sequence) for c in t.clips)
        tracks.append((t.kind, t.muted, t.hidden, t.volume, t.transitions, clips))
    return spec.canvas, tuple(tracks)


def _deny_qt5_modules() -> None:
    current = [m for m in os.environ.get("MLT_REPOSITORY_DENY", "").split(":") if m]
    os.environ["MLT_REPOSITORY_DENY"] = ":".join(
        current + [m for m in _DENIED_MODULES if m not in current])


def use_c_numeric() -> None:
    """MLT lit les nombres de ses propriétés (rectangle du filtre affine, valeurs animées…)
    selon la convention numérique du processus. Qt adopte celle du système au démarrage :
    en français, « 345.6 » serait lu « 345 » et l'élément transformé se retrouverait réduit
    en haut à gauche. Le moteur impose donc le point décimal."""
    try:
        locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:  # pragma: no cover - « C » existe toujours
        pass


def _ensure_factory() -> None:
    global _factory_ready
    if mlt is None:
        raise EngineUnavailable("bindings Python de MLT introuvables (paquet python3-mlt)")
    use_c_numeric()
    with _init_lock:
        if not _factory_ready:
            _deny_qt5_modules()
            windows.prepare()
            if mlt.Factory().init() is None:
                raise EngineUnavailable("initialisation de MLT impossible")
            _factory_ready = True


_VP9_ALPHA: bool | None = None


def reads_vp9_alpha() -> bool:
    """MLT relit-il la transparence d'une vidéo VP9 ? (essai réel sur deux images, une
    fois : selon sa version, MLT décode le VP9 sans la couche de transparence)"""
    global _VP9_ALPHA
    if _VP9_ALPHA is not None:
        return _VP9_ALPHA
    import shutil
    import subprocess
    import tempfile

    found = False
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is not None and mlt is not None:
        # Windows : MLT peut garder le fichier ouvert un moment, le dossier temporaire ne
        # doit pas faire échouer l'essai en refusant de s'effacer
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = os.path.join(folder, "essai.webm")
            try:
                done = subprocess.run(
                    [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                     "color=c=red@0.0:s=32x32:r=5:d=0.4,format=yuva420p", "-c:v",
                     "libvpx-vp9", "-pix_fmt", "yuva420p", "-deadline", "realtime", path],
                    capture_output=True, timeout=30)
                if done.returncode == 0:
                    _ensure_factory()
                    found = _alpha_kept(path)
            except (OSError, subprocess.SubprocessError, EngineUnavailable):
                found = False
    _VP9_ALPHA = found
    return found


def _alpha_kept(path: str) -> bool:
    """La vidéo d'essai (transparente) est-elle relue transparente ?"""
    with ENGINE_LOCK:
        producer = mlt.Producer(_profile(Canvas(32, 32, 5)), path)
        try:
            if producer is None or not producer.is_valid():
                return False
            frame = producer.get_frame()
            frame.set("consumer.rescale", "none")
            image = frame.get_image(mlt.mlt_image_rgba, 32, 32)
            return bool(image) and image[(16 * 32 + 16) * 4 + 3] < 128
        finally:
            del producer  # fichier refermé avant d'effacer le dossier


def _profile(canvas: Canvas):
    profile = mlt.Profile()
    profile.set_explicit(1)
    profile.set_width(canvas.width)
    profile.set_height(canvas.height)
    profile.set_frame_rate(canvas.fps, 1)
    profile.set_sample_aspect(1, 1)
    d = gcd(canvas.width, canvas.height)
    profile.set_display_aspect(canvas.width // d, canvas.height // d)
    profile.set_progressive(1)
    profile.set_colorspace(709)
    return profile


# animations de texte qui déplacent ou agrandissent le texte (filtre « affine »)
TEXT_MOTIONS = {"slide", "slide_top", "slide_left", "slide_right", "zoom", "pop"}
MOTION = "montar.zoom"  # montar.api.ZOOM : zoom animé du cadre du clip


def _smooth(t: float) -> float:
    return t * t * (3 - 2 * t)


def zoom_curve(duration: int, fps: int, motions: list[dict]) -> list[tuple[int, float]]:
    """Facteur de zoom aux images clés du clip, produit des mouvements demandés.

    Chaque mouvement : `start` et `end` (facteurs, 1 = taille normale), `seconds` (durée
    du mouvement depuis le début du clip ; 0 = tout le clip), `ease` (`smooth` ou
    `linear`). Le facteur final est gardé jusqu'à la fin du clip."""
    last = max(1, duration - 1)
    specs = []
    for m in motions:
        seconds = float(m.get("seconds", 0) or 0)
        frames = last if seconds <= 0 else max(1, min(last, round(seconds * fps)))
        specs.append((float(m.get("start", 1.0)), float(m.get("end", 1.0)), frames,
                      m.get("ease", "smooth") != "linear"))
    points = {0, last}
    for _a, _b, frames, _e in specs:
        points.update(round(frames * i / 12) for i in range(13))  # courbe échantillonnée
    result = []
    for f in sorted(points):
        k = 1.0
        for a, b, frames, smooth in specs:
            t = min(1.0, f / frames)
            k *= a + (b - a) * (_smooth(t) if smooth else t)
        result.append((f, k))
    return result


def zoom_value(curve: dict[int, float], frame: int) -> float:
    """Facteur de zoom à `frame`, interpolé entre les points de `zoom_curve`."""
    if frame in curve:
        return curve[frame]
    before = max((f for f in curve if f < frame), default=None)
    after = min((f for f in curve if f > frame), default=None)
    if before is None or after is None:
        return curve[before if after is None else after]
    t = (frame - before) / (after - before)
    return curve[before] + (curve[after] - curve[before]) * t


def _anim(points: list[tuple[int, float]]) -> str:
    """Valeur animée MLT « position=valeur;… » (positions relatives au filtre)."""
    return ";".join(f"{pos}={value:g}" for pos, value in points)


def _fade_points(duration: int, fade_in: int, fade_out: int, low: float,
                 high: float) -> list[tuple[int, float]] | None:
    fade_in, fade_out = min(fade_in, duration), min(fade_out, duration - min(fade_in, duration))
    if not fade_in and not fade_out:
        return None
    points = []
    if fade_in:
        points += [(0, low), (fade_in, high)]
    else:
        points.append((0, high))
    if fade_out:
        points += [(duration - fade_out - 1, high), (duration - 1, low)]
    return points


# frei0r « alphaspot » : forme (0,3 = ellipse), centre, demi-taille, inclinaison nulle, bord
# légèrement adouci, transparence gardée là où l'image en a déjà (opération « min »)
ROUND_MASK = {"0": 0.3, "1": 0.5, "2": 0.5, "3": 0.5, "4": 0.5, "5": 0.5, "6": 0.01,
              "7": 0.0, "8": 1.0, "9": 0.45}


def _luma_file(kind: str, canvas: Canvas) -> str:
    """Motif de la transition « luma » (voir engine/lumas.py), en image PGM mise en cache."""
    from montar.engine.lumas import luma_bytes, luma_size
    from montar.platform.paths import cache_dir

    width, height = luma_size(canvas.width, canvas.height)
    folder = cache_dir() / "lumas"
    path = folder / f"{kind}-{width}x{height}.pgm"
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(f"P5 {width} {height} 255\n".encode()
                        + luma_bytes(kind, width, height))
        tmp.replace(path)
    return str(path)


class _ProducerPool:
    """Fichiers (vidéos, sons) ouverts par MLT, gardés d'une reconstruction de la timeline à
    la suivante : ouvrir un fichier coûte ~16 ms, presque tout le temps de construction
    (plusieurs secondes pour quelques centaines de clips). Chaque clip en prend une
    découpe ; deux clips qui jouent en même temps (transition, son détaché, même vidéo sur
    deux pistes) ont chacun leur fichier ouvert, pour ne pas faire sauter la lecture d'une
    position à l'autre à chaque image."""

    def __init__(self, profile, canvas: Canvas, previous: _ProducerPool | None = None) -> None:
        self.profile, self.canvas = profile, canvas
        self._free: dict[str, list] = {}
        if previous is not None and previous.canvas == canvas:
            self.profile = previous.profile  # les producteurs gardent leur profil
            self._free = {k: [p for p, _spans in v] for k, v in previous._items.items()}
        self._items: dict[str, list[tuple[object, list[tuple[int, int]]]]] = {}
        self.opened = 0  # fichiers ouverts pour cette construction (essais)

    def take(self, resource: str, start: int, end: int):
        """Producteur de `resource` libre de `start` à `end` (images de la timeline)."""
        for producer, spans in self._items.get(resource, ()):
            if all(end <= a or b <= start for a, b in spans):
                spans.append((start, end))
                return producer
        free = self._free.get(resource)
        if free:
            producer = free.pop(0)
        else:
            producer = mlt.Producer(self.profile, resource)
            if producer is None or not producer.is_valid():
                return None
            self.opened += 1
        self._items.setdefault(resource, []).append((producer, [(start, end)]))
        return producer


class _TimelineGraph:
    """Tracteur MLT : fond noir, pistes vidéo puis texte composées de bas en haut, son de
    toutes les pistes mixé. Chaque clip a sa propre découpe d'un fichier ouvert (voir
    _ProducerPool), qui porte ses filtres (ils s'appliquent ainsi aussi pendant les
    transitions). Les objets MLT doivent rester référencés tant que le tracteur est
    utilisé."""

    def __init__(self, spec: TimelineSpec, previous: _ProducerPool | None = None) -> None:
        self.pool = _ProducerPool(_profile(spec.canvas), spec.canvas, previous)
        self.profile = self.pool.profile
        self.canvas = spec.canvas
        self.length = spec.length
        self.spec = spec
        self.tractor = mlt.Tractor(self.profile)
        self._keep: list = []
        # (piste, clip) → (producteur, filtres du clip, intervalle, type de piste)
        self.nodes: dict[tuple[int, int], tuple[object, list, tuple[int, int], str]] = {}
        self._collect: list | None = None

        background = mlt.Producer(self.profile, "color:#00000000" if spec.canvas.transparent
                                  else "color:black")
        background.set("length", max(1, self.length))
        background_track = mlt.Playlist(self.profile)
        background_track.append(background, 0, max(0, self.length - 1))
        self.tractor.set_track(background_track, 0)
        self._keep += [background, background_track]

        field = self.tractor.field()
        for index, track in enumerate(spec.tracks, start=1):
            playlist = self._build_track(track, index - 1)
            hide = 0
            if track.kind == "audio" or track.hidden:
                hide |= _HIDE_VIDEO
            if track.muted:
                hide |= _HIDE_AUDIO
            playlist.set("hide", hide)
            if track.volume != 1.0:
                self._attach(playlist, "volume", {"gain": max(0.0, track.volume)})
            self.tractor.set_track(playlist, index)
            mix = mlt.Transition(self.profile, "mix")
            mix.set("always_active", 1)
            mix.set("sum", 1)
            field.plant_transition(mix, 0, index)
            self._keep += [playlist, mix]
            if track.kind == "video":
                # superposition par transparence : chaque piste est déjà à la taille de la toile
                blend = mlt.Transition(self.profile, "frei0r.cairoblend")
                blend.set("always_active", 1)
                field.plant_transition(blend, 0, index)
                self._keep.append(blend)
        self._master: list = []
        self._attach_master()

    def _attach_master(self) -> None:
        """Finition : filtres posés sur le tracteur, donc sur l'image composée et le son
        mixé de toutes les pistes."""
        for f in self._master:
            self.tractor.detach(f)
        self._collect = []
        for name, props in self.spec.master.video + self.spec.master.audio:
            self._attach(self.tractor, name, props)
        self._master, self._collect = self._collect, None

    # --- pistes ---------------------------------------------------------------------

    def update_settings(self, spec: TimelineSpec) -> bool:
        """Applique de nouveaux réglages de clips sans reconstruire le graphe (curseurs,
        déplacement dans l'aperçu). Renvoie False si la structure a changé."""
        if _structure(spec) != _structure(self.spec):
            return False
        master_changed = spec.master != self.spec.master
        for ti, (old_track, new_track) in enumerate(zip(self.spec.tracks, spec.tracks,
                                                         strict=True)):
            for ci, (old, new) in enumerate(zip(old_track.clips, new_track.clips, strict=True)):
                if old == new:
                    continue
                producer, filters, span, kind = self.nodes[(ti, ci)]
                for f in filters:
                    producer.detach(f)
                self._attach_clip_filters(producer, new, span, kind, (ti, ci))
        self.spec = spec
        if master_changed:
            self._attach_master()
        return True

    def _attach_clip_filters(self, producer, clip: ClipSpec, span: tuple[int, int],
                             track_kind: str, key: tuple[int, int]) -> None:
        self._collect = []
        if track_kind == "video":
            self._video_filters(producer, clip, span)
        self._audio_filters(producer, clip, span)
        self.nodes[key] = (producer, self._collect, span, track_kind)
        self._collect = None

    def _build_track(self, track: TrackSpec, track_index: int):
        playlist = mlt.Playlist(self.profile)
        transitions = {t.left: t for t in track.transitions}
        cursor = 0  # longueur actuelle de la playlist
        index_of: dict[int, int] = {}  # clip → position dans la playlist
        for i, clip in enumerate(track.clips):
            incoming = transitions.get(i - 1)
            if incoming is None and clip.start > cursor:
                playlist.blank(clip.start - cursor - 1)
            producer, cut_in = self._clip_producer(clip, track.kind, (track_index, i))
            index_of[i] = playlist.count()
            playlist.append(producer, cut_in, cut_in + clip.duration - 1)
            if incoming is not None:
                self._mix(playlist, index_of[i - 1], incoming, track.kind)
                index_of[i] = index_of[i - 1] + 2
            cursor = playlist.get_playtime()
        return playlist

    def _mix(self, playlist, left_index: int, t, track_kind: str) -> None:
        length = t.duration
        if track_kind == "audio":
            transition = mlt.Transition(self.profile, "mix")
        elif t.service:  # transition d'un module
            transition = mlt.Transition(self.profile, t.service)
            if transition is None or not transition.is_valid():
                log.warning("transition MLT indisponible : %s", t.service)
                transition = mlt.Transition(self.profile, "luma")
            else:
                for key, value in t.properties:
                    transition.set(key, value)
        elif t.kind in ("slide_left", "slide_right", "zoom"):
            transition = mlt.Transition(self.profile, "affine")
            start = {"slide_left": "100% 0% 100% 100% 1", "slide_right": "-100% 0% 100% 100% 1",
                     "zoom": "50% 50% 0% 0% 0"}[t.kind]
            transition.set("rect", f"0={start};{length - 1}=0% 0% 100% 100% 1")
            transition.set("fill", 1)
            transition.set("distort", 0)
        else:
            transition = mlt.Transition(self.profile, "luma")
            if t.kind in LUMA_PATTERNS:
                transition.set("resource", _luma_file(t.kind, self.canvas))
                transition.set("softness", luma_softness(t.kind))
        playlist.mix(left_index, length, transition)
        self._keep.append(transition)
        mixed = playlist.get_clip(left_index + 1)
        if track_kind != "audio":
            audio = mlt.Transition(self.profile, "mix")
            playlist.mix_add(left_index + 1, audio)
            self._keep.append(audio)
        if mixed is None:
            return
        mid = length // 2
        if t.kind == "dip_black":
            self._attach(mixed, "brightness",
                         {"level": _anim([(0, 1), (mid, 0), (length - 1, 1)])},
                         (mixed.get_in(), mixed.get_out()))
        elif t.kind == "dip_white":
            self._attach(mixed, "avfilter.eq", {
                "av.contrast": _anim([(0, 1), (mid, 0), (length - 1, 1)]),
                "av.brightness": _anim([(0, 0), (mid, 0.5), (length - 1, 0)]),
                "av.saturation": _anim([(0, 1), (mid, 0), (length - 1, 1)]),
            }, (mixed.get_in(), mixed.get_out()))

    # --- clips ------------------------------------------------------------------------

    def _clip_producer(self, clip: ClipSpec, track_kind: str, key: tuple[int, int]):
        """Producteur propre au clip, avec ses filtres ; renvoie (producteur, image d'entrée)."""
        if clip.kind == "text" and clip.sequence:  # machine à écrire : images successives
            producer = mlt.Playlist(self.profile)
            for path, frames in clip.sequence:
                step = mlt.Producer(self.profile, path)
                if step is None or not step.is_valid():
                    raise SourceError(f"MLT ne sait pas ouvrir {path}")
                step.set("length", frames)
                producer.append(step, 0, frames - 1)
                self._keep.append(step)
            span = (0, clip.duration - 1)
            self._attach_clip_filters(producer, clip, span, track_kind, key)
            self._keep.append(producer)
            return producer, 0
        if clip.kind in ("video", "audio"):  # fichier gardé ouvert, découpe propre au clip
            if clip.reverse and clip.media_length:
                # timewarp négatif : l'image j montre l'image L-1-j·k du média
                k = abs(clip.speed)
                resource = f"timewarp:{-k:g}:{clip.path}"
                cut_in = max(0, round((clip.media_length - clip.source_in
                                       - clip.duration * k) / k))
            elif clip.speed != 1.0:
                resource = f"timewarp:{clip.speed:g}:{clip.path}"
                cut_in = round(clip.source_in / clip.speed)
            else:
                resource, cut_in = clip.path, clip.source_in
            parent = self.pool.take(resource, clip.start, clip.start + clip.duration)
            if parent is None:
                raise SourceError(f"MLT ne sait pas ouvrir {clip.path}")
            producer = parent.cut(cut_in, cut_in + clip.duration - 1)
            span = (cut_in, cut_in + clip.duration - 1)
            self._attach_clip_filters(producer, clip, span, track_kind, key)
            self._keep.append(producer)
            return producer, cut_in
        producer = mlt.Producer(self.profile, clip.path)
        cut_in = 0
        if producer is None or not producer.is_valid():
            raise SourceError(f"MLT ne sait pas ouvrir {clip.path}")
        if clip.kind in ("image", "text"):
            producer.set("length", clip.duration)
            producer.set_in_and_out(0, clip.duration - 1)
        span = (cut_in, cut_in + clip.duration - 1)
        self._attach_clip_filters(producer, clip, span, track_kind, key)
        self._keep.append(producer)
        return producer, cut_in

    def _attach(self, service, name: str, props: dict, span: tuple[int, int] | None = None):
        f = mlt.Filter(self.profile, name)
        if f is None or not f.is_valid():
            log.warning("filtre MLT indisponible : %s", name)
            return None
        for key, value in props.items():
            f.set(key, value)
        if span is not None:
            f.set_in_and_out(*span)
        service.attach(f)
        self._keep.append(f)
        if self._collect is not None:
            self._collect.append(f)
        return f

    def _video_filters(self, producer, clip: ClipSpec, span: tuple[int, int]) -> None:
        t = clip.transform
        mw, mh = clip.media_size
        cw, ch = self.canvas.width, self.canvas.height
        if clip.kind in ("video", "image"):
            sw, sh = clip.source_size if clip.source_size[0] else (mw, mh)
            left, right, top, bottom = crop_pixels(sw or cw, sh or ch, t)
            if left or right or top or bottom:
                self._attach(producer, "crop", {"left": left, "right": right, "top": top,
                                                "bottom": bottom})
            if t.shape == "round":  # ellipse inscrite dans la partie gardée (rond si carrée)
                self._attach(producer, "frei0r.alphaspot", ROUND_MASK)
            if t.flip_h:
                self._attach(producer, "avfilter.hflip", {})
            if t.flip_v:
                self._attach(producer, "avfilter.vflip", {})
            for name, props in (color_filters(clip.color)
                                + preset_filters(clip.preset, clip.preset_amount)
                                + effect_filters(clip.effects)
                                + grade_filters(clip.grade, clip.lut)
                                + [f for f in clip.extra_filters if f[0] != MOTION]):
                if "in" in props and "out" in props:  # partie du clip (API 1.4)
                    rest = {k: v for k, v in props.items() if k not in ("in", "out")}
                    first = span[0] + max(0, int(props["in"]))
                    last = min(span[1], span[0] + int(props["out"]))
                    if last >= first:
                        self._attach(producer, name, rest, (first, last))
                    continue
                self._attach(producer, name, props)
        motions = [props for name, props in clip.extra_filters if name == MOTION] \
            if clip.kind in ("video", "image") else []
        keys = {name: points for name, points in clip.keyframes if name in ANIMATABLE} \
            if clip.kind in ("video", "image") else {}
        animated = clip.kind == "text" and bool(
            {clip.animation_in, clip.animation_out} & TEXT_MOTIONS)
        if keys:  # images clés : cadre, opacité et rotation animés
            self._attach_keyframed(producer, clip, keys, motions, span)
        elif not t.is_identity() or animated or motions:
            (x, y, w, h), distort = affine_rect(cw, ch, mw, mh, t)
            opacity = 1  # l'opacité du cadre affine est ignorée par MLT : filtre à part
            rect = f"{x:g} {y:g} {w:g} {h:g} {opacity:g}"
            if animated:
                rect = self._text_motion_rect(clip, x, y, w, h)
            elif motions:  # zoom autour du centre du cadre
                cx, cy = x + w / 2, y + h / 2
                rect = ";".join(
                    f"{f}={cx - w * k / 2:.2f} {cy - h * k / 2:.2f} {w * k:.2f} {h * k:.2f} "
                    f"{opacity:g}"
                    for f, k in zoom_curve(clip.duration, self.canvas.fps, motions))
            self._attach(producer, "affine", {
                "background": "color:#00000000", "transition.rect": rect,
                "transition.fill": 1, "transition.distort": 1 if distort else 0,
                "transition.fix_rotate_x": t.rotation,
            }, span)
        opacity = keys.get("opacity")
        if opacity:  # opacité animée par les images clés
            values = ";".join(f"{round(f)}={max(0.0, min(1.0, v)):g}" for f, v in opacity)
            self._attach(producer, "brightness", {"level": 1, "alpha": values}, span)
        elif t.opacity < 1:
            self._attach(producer, "brightness",
                         {"level": 1, "alpha": max(0.0, min(1.0, t.opacity))}, span)
        fade_in, fade_out = clip.fade_in, clip.fade_out
        if clip.kind == "text":
            fades = TEXT_MOTIONS | {"fade"}
            if clip.animation_in in fades:
                fade_in = max(fade_in, self._text_frames(clip, "in"))
            if clip.animation_out in fades:
                fade_out = max(fade_out, self._text_frames(clip, "out"))
        points = _fade_points(clip.duration, fade_in, fade_out, 0.0, 1.0)
        if points is not None:
            self._attach(producer, "brightness", {"level": _anim(points), "alpha": -1}, span)

    def _attach_keyframed(self, producer, clip: ClipSpec, keys: dict, motions: list,
                          span: tuple[int, int]) -> None:
        from montar.core.keyframes import value_at

        cw, ch = self.canvas.width, self.canvas.height
        mw, mh = clip.media_size
        last = max(0, clip.duration - 1)
        frames = {0, last} | {min(last, max(0, round(f))) for points in keys.values()
                              for f, _v in points}
        zoom = dict(zoom_curve(clip.duration, self.canvas.fps, motions)) if motions else {}
        frames |= set(zoom)
        points = {k: [list(p) for p in v] for k, v in keys.items()}
        rects, rotations, distorted = [], [], False
        for f in sorted(frames):
            t = dataclasses.replace(clip.transform, **{
                k: value_at(points[k], f, getattr(clip.transform, k)) for k in points})
            (x, y, w, h), distort = affine_rect(cw, ch, mw, mh, t)
            distorted = distorted or distort
            k = zoom_value(zoom, f) if zoom else 1.0
            cx, cy = x + w / 2, y + h / 2
            rects.append(f"{f}={cx - w * k / 2:.2f} {cy - h * k / 2:.2f} {w * k:.2f} "
                         f"{h * k:.2f} 1")
            rotations.append(f"{f}={t.rotation:g}")
        props = {"background": "color:#00000000", "transition.rect": ";".join(rects),
                 "transition.fill": 1, "transition.distort": 1 if distorted else 0,
                 "transition.fix_rotate_x": ";".join(rotations) if "rotation" in keys
                 else clip.transform.rotation}
        self._attach(producer, "affine", props, span)

    def _text_frames(self, clip: ClipSpec, side: str) -> int:
        """Durée de l'animation d'entrée ou de sortie (au plus la moitié du clip)."""
        frames = clip.animation_in_frames if side == "in" else clip.animation_out_frames
        frames = frames or max(1, self.canvas.fps // 2)
        return max(1, min(frames, clip.duration // 2 if clip.duration > 2 else 1))

    def _text_motion_rect(self, clip: ClipSpec, x: float, y: float, w: float,
                          h: float) -> str:
        """Cadre animé d'un texte : il arrive (ou part) en glissant, en zoomant ou en
        rebondissant, avec un ralenti en fin de mouvement."""
        cw, ch = self.canvas.width, self.canvas.height
        ax, ay = clip.anchor[0] * cw, clip.anchor[1] * ch  # centre du texte

        def frame_at(kind: str, amount: float) -> tuple[float, float, float, float]:
            """Cadre quand l'animation `kind` est à `amount` (0 : départ, 1 : en place)."""
            if kind in ("zoom", "pop"):
                if kind == "zoom":
                    k = 0.6 + 0.4 * amount
                else:  # grossit un peu trop puis revient
                    k = 0.4 + 0.8 * amount if amount < 0.7 else 1.12 - 0.12 * (amount - 0.7) / 0.3
                return ax - (ax - x) * k, ay - (ay - y) * k, w * k, h * k
            dx, dy = {"slide": (0, 0.06 * ch), "slide_top": (0, -0.06 * ch),
                      "slide_left": (-0.12 * cw, 0), "slide_right": (0.12 * cw, 0)}[kind]
            rest = 1 - amount
            return x + dx * rest, y + dy * rest, w, h

        def ease(t: float) -> float:
            return 1 - (1 - t) ** 3

        last = max(0, clip.duration - 1)
        points: dict[int, tuple[float, float, float, float]] = {0: (x, y, w, h)}
        if clip.animation_in in TEXT_MOTIONS:
            n = self._text_frames(clip, "in")
            amounts = [(0, 0.0)] + [(f, f / n) for f in range(2, n, 2)] + [(n, 1.0)]
            for f, a in amounts:
                curve = a if clip.animation_in == "pop" else ease(a)
                points[min(f, last)] = frame_at(clip.animation_in, curve)
        if clip.animation_out in TEXT_MOTIONS and clip.duration > 2:
            n = self._text_frames(clip, "out")
            first = last - n
            if first not in points:
                points[first] = (x, y, w, h)
            for f in [*range(first + 2, last, 2), last]:
                p = (f - first) / n  # 0 → 1 : il s'en va, de plus en plus vite
                points[f] = frame_at(clip.animation_out,
                                     1 - p if clip.animation_out == "pop" else 1 - p ** 3)
        return ";".join(f"{f}={r[0]:.2f} {r[1]:.2f} {r[2]:.2f} {r[3]:.2f} 1"
                        for f, r in sorted(points.items()))

    def _audio_filters(self, producer, clip: ClipSpec, span: tuple[int, int]) -> None:
        if clip.kind in ("image", "text"):
            return
        for name, props in audio_filters(clip.audio) + list(clip.audio_filters):
            self._attach(producer, name, props)
        if clip.duck:  # atténuation sous la voix (en plus du volume et des fondus)
            self._attach(producer, "volume", {"level": _anim(list(clip.duck))}, span)
        if clip.volume <= 0.001:
            self._attach(producer, "volume", {"gain": 0})
            return
        curve = volume_levels(dict(clip.keyframes).get(VOLUME), clip.duration)
        if curve:  # courbe de volume, en plus du volume et des fondus
            self._attach(producer, "volume", {"level": _anim(curve)}, span)
        base = 20 * math.log10(clip.volume)
        points = _fade_points(clip.duration, clip.fade_in, clip.fade_out, -60.0, base)
        if points is not None:
            self._attach(producer, "volume", {"level": _anim(points)}, span)
        elif clip.volume != 1.0:
            self._attach(producer, "volume", {"level": round(base, 3)})


class MltSource(Source):
    def __init__(self, spec: TimelineSpec, previous: MltSource | None = None) -> None:
        pool = previous.pool if previous is not None else None
        with ENGINE_LOCK:
            self._graph = _TimelineGraph(spec, pool)
        self.pool = self._graph.pool  # fichiers ouverts, repris par la reconstruction suivante

    @property
    def length(self) -> int:
        return self._graph.length

    def render(self, frame: int, width: int, height: int) -> bytes:
        with ENGINE_LOCK:
            return self._render(frame, width, height)

    def _render(self, frame: int, width: int, height: int) -> bytes:
        expected = width * height * 4
        if self._graph is None:
            raise SourceError("source fermée")
        if self.length == 0:
            return bytes(expected)
        tractor = self._graph.tractor
        tractor.seek(max(0, min(frame, self.length - 1)))
        mlt_frame = tractor.get_frame()
        mlt_frame.set("consumer.rescale", "bilinear")
        native = _native_get_image()
        if native is not None:
            image = ctypes.c_void_p()
            fmt = ctypes.c_int(mlt.mlt_image_rgba)
            w, h = ctypes.c_int(width), ctypes.c_int(height)
            error = native(int(mlt_frame.get_frame()), ctypes.byref(image), ctypes.byref(fmt),
                           ctypes.byref(w), ctypes.byref(h), 0)
            if (error or not image.value or fmt.value != mlt.mlt_image_rgba
                    or (w.value, h.value) != (width, height)):
                raise SourceError("image non disponible")
            return ctypes.string_at(image.value, expected)
        data = mlt_frame.get_image(mlt.mlt_image_rgba, width, height)
        if data is None or len(data) < expected:
            raise SourceError("image non disponible")
        return bytes(data[:expected])

    def update(self, spec: TimelineSpec) -> bool:
        with ENGINE_LOCK:
            return self._graph is not None and self._graph.update_settings(spec)

    def close(self) -> None:
        with ENGINE_LOCK:  # objets MLT détruits sous le verrou
            self._graph = None


def _png(path: str, width: int, height: int, rgba: tuple[int, int, int, int]) -> None:
    """Écrit une image PNG unie (sans dépendance)."""
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))
    row = b"\x00" + bytes(rgba) * width
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height,
                                                                     8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


_scaling_lock = threading.Lock()
_scaling_result: dict | None = None
_CHECK_SIZES = ((1920, 1080), (640, 360), (960, 540))


def preview_scaling_check() -> dict:
    """Diagnostic : rend un élément déplacé et réduit à plusieurs tailles d'aperçu et
    compare sa position à celle attendue. Renvoie les rectangles attendus et obtenus."""
    global _scaling_result
    with _scaling_lock:
        if _scaling_result is not None:
            return _scaling_result
        result: dict = {"ok": True, "sizes": {}}
        from montar.core.project import Transform
        from montar.platform.paths import cache_dir

        try:
            folder = cache_dir() / "selftest"
            folder.mkdir(parents=True, exist_ok=True)
            image = str(folder / "magenta.png")
            _png(image, 400, 300, (255, 0, 255, 255))
            canvas = Canvas(1920, 1080, 25)
            def spec(t: Transform) -> TimelineSpec:
                return TimelineSpec(canvas, (
                    TrackSpec("video", False, False, (ClipSpec("color:#0000ff", "image", 0, 5),)),
                    TrackSpec("video", False, False, (
                        ClipSpec(image, "image", 0, 5, media_size=(400, 300), transform=t),)),
                ))

            t = Transform(x=0.2, y=-0.1, scale=0.6)
            p = placement(1920, 1080, 400, 300, t)
            expected = (p.left, p.top, p.left + p.width, p.top + p.height)
            result["expected"] = [round(v) for v in expected]
            # comme dans l'éditeur : élément d'abord intact, puis déplacé (mise à jour rapide)
            source = MltSource(spec(Transform()))
            source.render(2, *_CHECK_SIZES[1])
            if not source.update(spec(t)):
                source = MltSource(spec(t))
            for w, h in _CHECK_SIZES:
                got = _magenta_box(source.render(2, w, h), w, h, canvas.width / w)
                result["sizes"][f"{w}x{h}"] = got
                tolerance = 4 * canvas.width / w + 2
                if got is None or max(abs(a - b) for a, b in
                                      zip(got, expected, strict=True)) > tolerance:
                    result["ok"] = False
        except Exception as exc:
            result["ok"], result["error"] = False, str(exc)
        _scaling_result = result
        return result


def _magenta_box(data: bytes, w: int, h: int, k: float) -> list[int] | None:
    xs, ys = [], []
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            i = (y * w + x) * 4
            if data[i] > 200 and data[i + 2] > 200 and data[i + 1] < 60:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return [round(min(xs) * k), round(min(ys) * k), round((max(xs) + 2) * k),
            round((max(ys) + 2) * k)]


class MltAudioOutput(AudioOutput):
    """Son joué par le consommateur MLT « sdl2_audio » sur une copie de la timeline."""

    def __init__(self, spec: TimelineSpec, previous: MltAudioOutput | None = None) -> None:
        with ENGINE_LOCK:
            self._setup(spec, previous.pool if previous is not None else None)

    def _setup(self, spec: TimelineSpec, pool: _ProducerPool | None) -> None:
        self._graph = _TimelineGraph(spec, pool)
        self.pool = self._graph.pool
        consumer = mlt.Consumer(self._graph.profile, "sdl2_audio")
        if consumer is None or not consumer.is_valid():
            raise SourceError("sortie son SDL indisponible")
        consumer.set("video_off", 1)
        consumer.set("terminate_on_pause", 0)
        consumer.set("frequency", AUDIO_FREQUENCY)
        consumer.set("channels", AUDIO_CHANNELS)
        consumer.set("real_time", 1)
        # vu-mètre : le filtre garde sur lui les niveaux du dernier son produit
        self._meter = mlt.Filter(self._graph.profile, "audiolevel")
        if self._meter is not None and self._meter.is_valid():
            self._meter.set("iec_scale", 1)
            self._graph.tractor.attach(self._meter)
        else:
            self._meter = None
        consumer.connect(self._graph.tractor)
        self._consumer = consumer

    def start(self, frame: int) -> None:
        with ENGINE_LOCK:
            self._start(frame)

    def _start(self, frame: int) -> None:
        self.stop()
        tractor = self._graph.tractor
        tractor.seek(frame)
        tractor.set_speed(1)
        self._consumer.purge()
        if self._consumer.start() != 0:
            raise SourceError("lecture du son impossible")

    def stop(self) -> None:
        with ENGINE_LOCK:
            self._graph.tractor.set_speed(0)
            if not self._consumer.is_stopped():
                self._consumer.stop()

    def position(self) -> int:
        return self._consumer.position()

    def set_volume(self, volume: float) -> None:
        self._consumer.set("volume", max(0.0, min(1.0, volume)))

    def levels(self) -> tuple[float, float]:
        meter = self._meter
        if meter is None:
            return 0.0, 0.0
        left = meter.get_double("_audio_level.0")
        right = meter.get_double("_audio_level.1") if meter.get("_audio_level.1") else left
        return left, right

    def close(self) -> None:
        with ENGINE_LOCK:
            self.stop()
            self._consumer = None
            self._meter = None
            self._graph = None


class ExportStalled(Exception):
    def __init__(self, reason: str, stopped: bool, at_start: bool = False) -> None:
        super().__init__(reason)
        self.at_start = at_start  # arrêté avant la première image
        self.stopped = stopped  # le rendu a pu être arrêté : on peut recommencer


def _is_open(path: str) -> bool | None:
    """Le fichier est-il ouvert par montar ? None si le système ne le dit pas (Windows)."""
    try:
        target = os.stat(path)
        for fd in os.listdir("/proc/self/fd"):
            try:
                found = os.stat(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if (found.st_dev, found.st_ino) == (target.st_dev, target.st_ino):
                return True
    except OSError:
        return None
    return False


class MltExport(ExportJob):
    """Export par le consommateur MLT « avformat » (FFmpeg), dans un fil dédié."""

    POLL = 0.2
    STALL_START, STALL = 60, 180  # secondes sans avancer (avant la 1re image, ensuite)
    ATTEMPTS = 3
    FALSE_STARTS = 8  # essais quand l'encodage s'arrête dès le départ (machine chargée)

    def __init__(self, spec: TimelineSpec, settings) -> None:
        self.spec, self.settings = spec, settings
        self.first = max(0, getattr(settings, "range_start", 0))
        last = getattr(settings, "range_end", 0) or spec.length
        self.total = max(1, min(last, spec.length) - self.first)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._consumer = None
        self._hardware = False  # encodeur de la carte graphique : un seul essai

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="montar-export", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._stop.set()

    def wait(self, timeout: float | None = None) -> bool:
        if self._thread is not None:
            self._thread.join(timeout)
        return self.finished

    def _run(self) -> None:
        from montar.engine import export as ex

        settings = self.settings
        target = settings.path
        intermediate = None
        try:
            if settings.format == "gif":
                intermediate = f"{target}.part.mkv"
            encoder = None
            if settings.hardware and not settings.audio_only and settings.format != "gif":
                encoder = ex.hardware_encoder(settings.codec)
            output = intermediate or f"{target}.part{os.path.splitext(target)[1]}"
            self._hardware = encoder is not None
            ok = self._encode(output, ex.consumer_properties(settings, encoder))
            if not ok and encoder is not None and not self._stop.is_set():
                log.warning("export avec %s impossible, repli sur l'encodeur logiciel",
                            encoder)
                encoder = None
                self._hardware = False
                self.done = 0
                ok = self._encode(output, ex.consumer_properties(settings, None))
            if self._stop.is_set():
                self.cancelled, self.error = True, "annulé"
                return
            if not ok:
                self.error = "l'encodage a échoué (voir le journal)"
                return
            if intermediate is not None:
                import subprocess

                done = subprocess.run(ex.gif_command(intermediate, f"{target}.part.gif",
                                                     settings.fps, settings.width),
                                      capture_output=True, text=True)
                if done.returncode != 0:
                    self.error = (done.stderr.strip().splitlines() or ["GIF impossible"])[-1]
                    return
                output = f"{target}.part.gif"
            os.replace(output, target)
        except Exception as exc:  # jamais d'exception hors du fil
            log.exception("export")
            self.error = str(exc)
        finally:
            for leftover in (f"{target}.part.mkv", f"{target}.part.gif",
                             f"{target}.part{os.path.splitext(target)[1]}"):
                if os.path.exists(leftover):
                    os.remove(leftover)
            self.finished = True

    def _encode(self, output: str, props: dict) -> bool:
        """Encode ; un rendu qui n'avance plus est arrêté puis relancé."""
        attempt = 0
        while not self._stop.is_set():
            attempt += 1
            try:
                return self._encode_once(output, props)
            except ExportStalled as exc:
                log.warning("export bloqué à %d/%d (essai %d) : %s", self.done, self.total,
                            attempt, exc)
                self.done = 0
                if not exc.stopped:  # MLT ne rend pas la main : inutile d'insister
                    break
                if attempt >= (self.FALSE_STARTS if exc.at_start else self.ATTEMPTS):
                    break
                self._stop.wait(0.2 * attempt)  # laisse souffler la machine
        if self._stop.is_set():
            return False
        raise RuntimeError("le rendu s'est bloqué ; relancez l'export ou redémarrez montar")

    def _stalled(self, output: str, since: float) -> str:
        """Le rendu est-il bloqué ? Renvoie la raison (chaîne vide s'il travaille).

        Il arrive que le fil d'encodage de MLT s'arrête dès le départ (fichier vide refermé)
        sans jamais se déclarer arrêté. Sous Linux, cela se voit : le fichier n'est plus
        ouvert. Ailleurs, et pour tout autre blocage, c'est l'absence de progrès qui compte
        (sauf à la fin : la mise en forme d'un gros fichier peut être longue)."""
        idle = time.monotonic() - since
        if idle > 2 and os.path.exists(output) and _is_open(output) is False:
            return "fichier refermé avant la fin"
        if self.done >= self.total - 1:
            return ""
        limit = self.STALL if self.done > 0 else self.STALL_START
        return f"aucun progrès depuis {idle:.0f} s" if idle > limit else ""

    @staticmethod
    def _force_stop(consumer) -> bool:
        """Arrête un rendu bloqué, sans rester bloqué avec lui."""
        stopper = threading.Thread(target=consumer.stop, name="montar-export-stop", daemon=True)
        stopper.start()
        stopper.join(15)
        return not stopper.is_alive()

    def _encode_once(self, output: str, props: dict) -> bool:
        if os.path.exists(output):  # reste d'un essai ou d'un plantage
            os.remove(output)
        use_c_numeric()
        with ENGINE_LOCK:  # le rendu lui-même se fait ensuite dans les fils de MLT
            graph = _TimelineGraph(self.spec)
            consumer = mlt.Consumer(graph.profile, "avformat", output)
        if consumer is None or not consumer.is_valid():
            raise SourceError("consommateur avformat indisponible")
        for key, value in props.items():
            consumer.set(key, value)
        self.used_encoder = str(props.get("vcodec") or props.get("acodec", ""))
        consumer.set("real_time", -max(1, min(4, (os.cpu_count() or 2) // 2)))
        consumer.set("terminate_on_pause", 1)
        # avec un point d'entrée, les positions du tracteur partent de ce point
        graph.tractor.set_in_and_out(self.first, self.first + self.total - 1)
        consumer.connect(graph.tractor)
        graph.tractor.seek(0)
        graph.tractor.set_speed(1)
        self._consumer = consumer
        if consumer.start() != 0:
            return False
        seen, since = None, time.monotonic()
        while not consumer.is_stopped():
            if self._stop.is_set():
                self._force_stop(consumer)
                break
            self.done = min(self.total, max(self.done, graph.tractor.frame()))
            state = (self.done, os.path.getsize(output) if os.path.exists(output) else 0)
            if state != seen:
                seen, since = state, time.monotonic()
            elif reason := self._stalled(output, since):
                finished = state[1] > 0 and self.done >= self.total - 1
                stopped = self._force_stop(consumer)
                self._consumer = None
                if finished and stopped:
                    break  # tout est écrit : seule l'annonce de la fin manquait
                raise ExportStalled(reason, stopped, self.done == 0 and "refermé" in reason)
            self._stop.wait(self.POLL)
        else:
            consumer.stop()
            # MLT se dit arrêté : a-t-il vraiment tout écrit ? Un faux départ laisse un
            # fichier vide ou illisible, qu'il ne faut pas donner pour bon
            reached = max(consumer.position(), graph.tractor.frame() - self.first)
            if reached < self.total - 5 and not self._stop.is_set():
                self._consumer = None
                if self._hardware:
                    return False  # carte graphique refusée : l'encodeur logiciel prend le relais
                raise ExportStalled(f"arrêt annoncé à l'image {reached}", True, reached <= 0)
        self._consumer = None
        if self._stop.is_set():
            return False
        self.done = self.total
        return os.path.exists(output) and os.path.getsize(output) > 0


class MltEngine(Engine):
    name = "MLT"

    def __init__(self) -> None:
        _ensure_factory()

    def version(self) -> str:
        return mlt.mlt_version_get_string()

    def build(self, spec: TimelineSpec, previous: Source | None = None) -> Source:
        return MltSource(spec, previous if isinstance(previous, MltSource) else None)

    def export(self, spec: TimelineSpec, settings) -> ExportJob:
        return MltExport(spec, settings)

    def audio_output(self, spec: TimelineSpec,
                     previous: AudioOutput | None = None) -> AudioOutput | None:
        if spec.length == 0:
            return None
        try:
            return MltAudioOutput(spec, previous if isinstance(previous, MltAudioOutput)
                                  else None)
        except SourceError as exc:
            log.warning("pas de son : %s", exc)
            return None
