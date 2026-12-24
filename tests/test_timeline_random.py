# SPDX-License-Identifier: GPL-3.0-or-later
"""Suites d'opérations au hasard sur la timeline : quoi qu'on enchaîne, aucun clip n'en
recouvre un autre, les clips liés restent synchronisés et rien ne sort de son média.
Plus long : MONTAR_FUZZ=5000 pytest tests/test_timeline_random.py"""
import copy
import os
import random

import pytest

from montar.core.project import MediaItem, Project
from montar.core.timeline import Timeline, TimelineError, snapshot
from montar.core.timeline import restore as restore_state

SEEDS = int(os.environ.get("MONTAR_FUZZ", "240"))
STEPS = 14
BLOCKS = 6  # une partie des graines par test : l'échec dit laquelle


def project(linked: bool, rnd: random.Random) -> Timeline:
    p = Project("Hasard", fps=25)
    p.media = [
        MediaItem("/v.mp4", "video", duration=8.0, width=640, height=360, fps=25,
                  has_audio=True, id="v"),
        MediaItem("/i.png", "image", width=32, height=24, id="i"),
        MediaItem("/s.wav", "audio", duration=10.0, has_audio=True, id="a")]
    tl = Timeline(p)
    main = tl.first_track("video")
    if linked:  # écran et webcam : même média, même instant ; plus un clip libre au-dessus
        cam = tl.add_track("video")
        for k in range(3):
            a = tl.add_clip(p.media[0], main.id)
            b = tl.add_clip(p.media[0], cam.id, a.start)
            a.group = b.group = f"g{k}"
        tl.add_clip(p.media[1], cam.id, tl.length() + rnd.randrange(50))
    else:
        for m in "vviv":
            tl.add_clip(p.find_media(m))
        for _ in range(2):
            tl.add_clip(p.find_media("a"))
    return tl


def problems(tl: Timeline) -> set[str]:
    found = set()
    for track in tl.project.tracks:
        clips = tl.clips_on(track.id)
        for a, b in zip(clips, clips[1:], strict=False):
            t = tl.transition_after(a.id)
            expected = t.duration if t is not None and t.right_id == b.id else 0
            if max(0, a.end - b.start) != expected:
                found.add("chevauchement ou transition décalée")
        for a, b in zip(clips, clips[2:], strict=False):
            if a.end > b.start:
                found.add("trois clips superposés")
    for c in tl.project.clips:
        media = tl.media_of(c)
        length = media.length_frames(tl.fps) if media is not None else None
        if c.duration < 1 or c.start < 0 or c.source_in < 0:
            found.add("position ou durée négative")
        if length is not None and c.source_in + c.duration * c.speed > length + 2 * c.speed + 1:
            found.add("clip plus long que son média")
        if c.fade_in > c.duration or c.fade_out > c.duration:
            found.add("fondu plus long que le clip")
        # clips liés joués ensemble : même image du média au même instant
        for m in tl.group_of(c):
            at = max(c.start, m.start)
            if m.track_id == c.track_id or at >= min(c.end, m.end) or c.reverse or m.reverse:
                continue
            here = c.source_in + (at - c.start) * c.speed
            there = m.source_in + (at - m.start) * m.speed
            if abs(here - there) > 3 * max(c.speed, m.speed) + 1:
                found.add("clips liés désynchronisés")
    return found


def operation(tl: Timeline, rnd: random.Random):
    p = tl.project
    if not p.clips:
        return "ajout", lambda: tl.add_clip(p.media[0])
    c, o = rnd.choice(p.clips), rnd.choice(p.clips)
    frame = rnd.choice([o.start, o.end, rnd.randrange(0, tl.length() + 20)])
    edge = rnd.choice([o.start, o.end])
    group = [x.id for x in tl.group_of(c)]
    right = tl.neighbour(c.id, "right")
    main = tl.first_track("video").id
    choices = [
        ("vitesse", lambda: tl.set_speed(c.id, rnd.choice([0.5, 0.75, 1, 1.5, 2, 4]))),
        ("rogner", lambda: tl.trim(c.id, rnd.choice(["start", "end"]), frame)),
        ("couper", lambda: tl.split_at(frame, c.id)),
        ("couper tout", lambda: tl.split_at(frame)),
        ("supprimer", lambda: tl.delete_many(group)),
        ("supprimer et refermer", lambda: tl.delete_many(group, ripple=True)),
        ("insérer un clip", lambda: tl.move_clip_insert(c.id, o.track_id, edge)),
        ("insérer un média", lambda: tl.add_clips([p.media[0], p.media[1]], main, frame, True)),
        ("image fixe", lambda: tl.insert_freeze(c.id, rnd.randrange(c.start, c.end),
                                                p.media[1], 50)),
        ("refermer un vide", lambda: tl.close_gap(c.track_id, frame)),
        ("refermer les vides", lambda: tl.close_all_gaps(c.track_id)),
        ("dupliquer", lambda: tl.duplicate_many(group)),
        ("coller", lambda: tl.paste(copy.deepcopy(tl.group_of(c)), frame)),
        ("décaler", lambda: tl.move_clips(group, rnd.randrange(-60, 60))),
        ("fréquence", lambda: tl.set_format(p.aspect, p.resolution, None,
                                            rnd.choice([25, 50]))),
        ("fondu", lambda: (setattr(c, "fade_in", c.duration // 2),
                           setattr(c, "fade_out", c.duration // 2))),
    ]
    if len(group) == 1:
        choices.append(("déplacer", lambda: tl.move_clip(c.id, o.track_id, frame)))
    if right is not None:
        choices += [("transition", lambda: tl.add_transition(c.id, right.id))] * 3
    if p.transitions:
        t = rnd.choice(p.transitions)
        choices += [
            ("durée de transition", lambda: tl.set_transition(t.id, None, rnd.randrange(2, 70))),
            ("retirer la transition", lambda: tl.remove_transition(t.id))]
    return rnd.choice(choices)


@pytest.mark.parametrize("block", range(BLOCKS))
def test_random_operations_keep_the_timeline_consistent(block):
    for seed in range(block, SEEDS, BLOCKS):
        rnd = random.Random(seed)
        tl = project(bool((seed // BLOCKS) % 2), rnd)
        done = []
        for _step in range(STEPS):
            name, run = operation(tl, rnd)
            before = snapshot(tl.project)
            try:
                run()
                tl.project.fps and tl.sanitize()
            except TimelineError:
                restore_state(tl.project, before)  # comme EditController.edit
                name += " (refusé)"
            done.append(name)
            assert not problems(tl), f"graine {seed} : {' → '.join(done)}"
