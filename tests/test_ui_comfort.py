# SPDX-License-Identifier: GPL-3.0-or-later
"""Confort de l'écran de montage (1.18) : volet des réglages, panneaux Médias et Audio,
musique plus longue que la vidéo, préférences par sections."""
from __future__ import annotations

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QPoint  # noqa: E402

from .conftest import needs_ffmpeg  # noqa: E402
from .test_ui import imported_editor, pump  # noqa: E402


def _long_music(editor):
    """Image de 5 s et musique qui la dépasse de 10 s."""
    photo = next(m for m in editor.project.media if m.kind == "image")
    song = next(m for m in editor.project.media if m.kind == "audio")
    editor.add_to_timeline(photo)
    song.duration = 15.0
    editor.add_to_timeline(song)
    fps = editor.project.fps
    picture, music = editor.project.clips
    editor.controller.edit("durées", lambda t: (
        setattr(picture, "duration", 5 * fps), setattr(music, "duration", 15 * fps)))
    return editor.project.clips


@needs_ffmpeg
def test_settings_drawer_leaves_the_preview_visible(window, media_dir):
    window.resize(1366, 768)
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    pump(100)
    wide = editor.preview.width()
    editor.show_inspector(True)
    pump(100)
    left = editor.drawer.mapTo(editor, QPoint(0, 0)).x()
    for widget in (editor.preview.fullscreen_button, editor.preview.volume_button,
                   editor.preview.canvas):
        assert widget.mapTo(editor, QPoint(widget.width(), 0)).x() <= left
    assert editor.preview.width() < wide
    window.resize(1500, 800)  # la fenêtre change de taille, volet ouvert
    pump(100)
    left = editor.drawer.mapTo(editor, QPoint(0, 0)).x()
    button = editor.preview.fullscreen_button
    assert button.mapTo(editor, QPoint(button.width(), 0)).x() <= left
    window.resize(1366, 768)
    editor.show_inspector(False)
    pump(100)
    assert editor.preview.width() == wide  # toute la place revient à l'aperçu


@needs_ffmpeg
def test_media_filters_in_one_button(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "photo.png", "son.wav"])
    panel = editor.media_panel
    shown = lambda: {it.text() for it in panel._items.values() if not it.isHidden()}  # noqa: E731
    assert panel.filter_chip.isHidden() and not panel.filter_button.isChecked()
    panel._filter_group.buttons()[1].click()  # Vidéos
    panel.usage.button("unused").click()
    assert shown() == {"red.mp4"}
    assert panel.filter_chip.text() == "Vidéos · Non utilisés" and panel.filter_button.isChecked()
    panel.filter_chip.click()  # tout revient
    assert len(shown()) == 3 and panel.filter_chip.isHidden()


@needs_ffmpeg
def test_audio_panel_levels_and_sounds(window, media_dir):
    editor = imported_editor(window, media_dir, ["photo.png", "son.wav"])
    editor.rail_buttons["audio"].click()
    panel = editor.audio_panel
    assert editor.side.currentWidget() is panel
    assert panel.sounds.count() == 1 and not panel.levels and panel.tail_box.isHidden()
    panel.sounds.itemDoubleClicked.emit(panel.sounds.item(0))
    assert len(editor.project.clips) == 1 and "dans le montage" in panel.sounds.item(0).text()
    track = editor.controller.timeline.track(editor.project.clips[0].track_id)
    assert list(panel.levels) == [track.id]
    panel.levels[track.id].moved.emit(50.0)
    panel.mutes[track.id].click()
    assert track.volume == 0.5 and track.muted
    editor.controller.undo()
    editor.controller.undo()
    track = editor.controller.timeline.track(track.id)
    assert track.volume == 1.0 and not track.muted and not panel.mutes[track.id].isChecked()
    # une piste de voix : la musique peut s'effacer dessous
    assert panel.duck.isHidden()

    def voice(t):
        media = editor.project.media[1]
        return t.add_voice_over(media, 0)
    editor.controller.edit("voix", voice)
    assert not panel.duck.isHidden() and len(panel.levels) == 2
    panel.duck.click()
    ducked = {editor.controller.timeline.track(c.track_id).voice: c.audio.duck
              for c in editor.project.clips}
    assert ducked == {True: False, False: True}


@needs_ffmpeg
def test_music_longer_than_the_video_is_offered_a_cut(window, media_dir, tmp_path):
    from montar.ui.dialogs.export import ExportDialog

    editor = imported_editor(window, media_dir, ["photo.png", "son.wav"])
    picture, music = _long_music(editor)
    panel = editor.audio_panel
    assert not panel.tail_box.isHidden() and "0:10" in panel.tail_label.text()

    def cut():
        editor.timeline.view.cut_sound_tail()
        return editor.controller.timeline.length()
    dialog = ExportDialog(editor.project, editor.controller.timeline.length(), None, tmp_path,
                          parent=editor, cut_sound=cut)
    assert not dialog.tail_box.isHidden() and dialog.duration.text() == "0:15"
    dialog.tabs.button("audio").click()
    assert dialog.tail_box.isHidden()  # pas d'écran noir dans un fichier son
    dialog.tabs.button("file").click()
    dialog.tail_button.click()
    assert dialog.tail_box.isHidden() and dialog.duration.text() == "0:05"
    picture, music = editor.project.clips
    assert music.end == picture.end and music.fade_out > 0 and panel.tail_box.isHidden()
    editor.controller.undo()
    assert not panel.tail_box.isHidden()
    panel.tail_button.click()
    assert panel.tail_box.isHidden()


@needs_ffmpeg
def test_clip_name_has_its_own_band_above_the_thumbnails(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    view = editor.timeline.view
    view.set_zoom(120)
    pump(200)
    rect = view.clip_rect(editor.project.clips[0])
    image = view.viewport().grab().toImage()
    ratio = image.devicePixelRatio()
    band = [image.pixelColor(int((rect.left() + x) * ratio), int((rect.top() + y) * ratio))
            for x in range(10, 50) for y in range(4, 14)]
    # le nom, sombre sur la couleur de la piste : pas une trace de la vignette rouge
    assert min(c.lightness() for c in band) < 90
    assert not any(c.red() > c.green() + 60 for c in band)
    below = image.pixelColor(int((rect.left() + 30) * ratio), int((rect.top() + 24) * ratio))
    assert below.red() > below.green() + 60  # la vignette commence sous le bandeau


def test_effect_sliders_are_greyed_without_a_clip(window):
    from montar.ui.dialogs.new_project import NewProjectParams

    editor = window.create_project(NewProjectParams("Vide", "16:9", "720p", 25))
    assert not any(row.isEnabled() for row in editor.effects_panel._rows.values())


def test_preferences_show_one_section_at_a_time(window):
    prefs = window.preferences
    visible = lambda: [k for k, cards in prefs._section_cards.items()  # noqa: E731
                       if any(not c.isHidden() for c in cards)]
    assert visible() == ["appearance"]
    prefs.sections.button("projects").click()
    assert visible() == ["projects"]
    prefs.show_updates()  # notification « nouvelle version »
    assert visible() == ["updates"] and prefs.sections.current() == "updates"
    assert all(prefs._section_cards.values())
