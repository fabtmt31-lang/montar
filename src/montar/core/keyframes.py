# SPDX-License-Identifier: GPL-3.0-or-later
"""Images clés (F-EDT-10) : position, échelle, rotation et opacité d'un clip animées entre
des valeurs posées à certains instants. Positions en images depuis le début du clip ;
interpolation linéaire, valeur tenue avant la première et après la dernière clé.

La courbe de volume d'un son suit les mêmes règles sous la clé « volume » : un facteur de 0 à 2
qui multiplie le volume du clip. Elle est indépendante des clés de l'image."""
from __future__ import annotations

import copy
import math
from bisect import bisect_right

from montar.core.project import Clip, Transform

ANIMATABLE = ("x", "y", "scale", "rotation", "opacity")
VOLUME = "volume"
SILENCE_DB = -60.0


def value_at(points: list[list[float]], frame: float, default: float) -> float:
    if not points:
        return default
    frames = [p[0] for p in points]
    i = bisect_right(frames, frame)
    if i == 0:
        return float(points[0][1])
    if i == len(points):
        return float(points[-1][1])
    (f0, v0), (f1, v1) = points[i - 1], points[i]
    return float(v0 + (v1 - v0) * (frame - f0) / max(1e-9, f1 - f0))


def transform_at(clip: Clip, frame: float) -> Transform:
    """Transformation du clip à `frame` (relatif au clip)."""
    if not clip.keyframes:
        return clip.transform
    t = copy.copy(clip.transform)
    for prop in ANIMATABLE:
        points = clip.keyframes.get(prop)
        if points:
            setattr(t, prop, value_at(points, frame, getattr(t, prop)))
    return t


def key_frames(clip: Clip) -> list[int]:
    """Instants des clés de l'image (la courbe de volume a ses propres points)."""
    return sorted({int(p[0]) for prop in ANIMATABLE
                   for p in clip.keyframes.get(prop, ())})


def clear_motion(clip: Clip) -> None:
    for prop in ANIMATABLE:
        clip.keyframes.pop(prop, None)


def volume_points(clip: Clip) -> list[list[float]]:
    return clip.keyframes.get(VOLUME, [])


def set_volume_points(clip: Clip, points: list[list[float]]) -> None:
    if points:
        clip.keyframes[VOLUME] = sorted((list(p) for p in points), key=lambda p: p[0])
    else:
        clip.keyframes.pop(VOLUME, None)


def volume_at(clip: Clip, frame: float) -> float:
    """Volume du clip à `frame` (relatif au clip), courbe comprise."""
    return clip.volume * value_at(volume_points(clip), frame, 1.0)


def volume_levels(points, duration: int) -> list[tuple[int, float]]:
    """Courbe en décibels, limitée au clip. Le moteur interpole des décibels et l'écran montre
    un facteur : des points intermédiaires font entendre la ligne dessinée."""
    if not points or duration <= 0:
        return []
    points = [list(p) for p in points]
    end = duration - 1
    frames = sorted({0, end, *(int(f) for f, _v in points if 0 <= f <= end)})
    wanted: set[int] = set(frames)
    for a, b in zip(frames, frames[1:], strict=False):
        steps = min(12, b - a)
        wanted.update(a + round((b - a) * i / steps) for i in range(1, steps))

    def level(frame: int) -> float:
        value = value_at(points, frame, 1.0)
        return round(max(SILENCE_DB, 20 * math.log10(value)), 3) if value > 0.001 \
            else SILENCE_DB
    return [(f, level(f)) for f in sorted(wanted)]


def set_key(clip: Clip, frame: int, prop: str, value: float) -> None:
    points = clip.keyframes.setdefault(prop, [])
    for p in points:
        if p[0] == frame:
            p[1] = value
            break
    else:
        points.append([frame, value])
        points.sort(key=lambda p: p[0])


def add_keyframe(clip: Clip, frame: int) -> None:
    """Clé à `frame` pour toutes les propriétés, avec leurs valeurs actuelles à cet instant."""
    current = transform_at(clip, frame)
    for prop in ANIMATABLE:
        set_key(clip, frame, prop, getattr(current, prop))


def remove_keyframe(clip: Clip, frame: int) -> None:
    """Retire les clés de `frame` ; sans clé restante, la valeur de cet instant devient fixe."""
    current = transform_at(clip, frame)
    for prop in [k for k in ANIMATABLE if k in clip.keyframes]:
        clip.keyframes[prop] = [p for p in clip.keyframes[prop] if p[0] != frame]
        if not clip.keyframes[prop]:
            del clip.keyframes[prop]
    if not key_frames(clip):
        clip.transform = current


def set_property(clip: Clip, prop: str, value: float, frame: int) -> None:
    """Réglage d'une propriété : clé à `frame` si le clip est animé, sinon valeur fixe."""
    if prop in ANIMATABLE and key_frames(clip):
        set_key(clip, frame, prop, value)
    else:
        setattr(clip.transform, prop, value)


def shift(clip: Clip, delta: int) -> None:
    """Décale les clés (coupe ou rognage du début du clip)."""
    for points in clip.keyframes.values():
        for p in points:
            p[0] = p[0] + delta
