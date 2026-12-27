# SPDX-License-Identifier: GPL-3.0-or-later
"""Interface de la 1.19 : retouches, accueil « Reprendre », aperçu d'abord, réglages repliés,
étapes de montage."""
from __future__ import annotations

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl  # noqa: E402
from PyQt6.QtGui import QDropEvent  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from montar.core import keyframes  # noqa: E402
from montar.core.project import Clip, MediaItem, Project  # noqa: E402
from montar.ui.dialogs.new_project import NewProjectParams  # noqa: E402
from montar.ui.editor.finish_panel import black_passages  # noqa: E402
from montar.ui.editor.mixer import track_level  # noqa: E402

from .conftest import needs_ffmpeg  # noqa: E402
from .test_ui import imported_editor, pump, wait_until  # noqa: E402

# --- retouches -----------------------------------------------------------------------


def test_slider_shows_its_neutral_point_and_resets(app):
    from montar.ui.editor.controls import SliderRow

    row = SliderRow("Volume", 0, 200, default=100)
    row.set_value(100)
    assert row.slider.origin == 0.5 and row.reset_button.isHidden()
    seen = []
    row.moved.connect(seen.append)
    row.set_value(140)
    assert not row.reset_button.isHidden() and row.modified()
    row.reset_button.click()
    assert seen == [100] and row.value() == 100 and row.reset_button.isHidden()
    plain = SliderRow("Libre", 0, 10)  # sans réglage neutre : ni repère, ni flèche
    plain.set_value(4)
    assert plain.slider.origin is None and plain.reset_button.isHidden()


def test_icon_keeps_its_distance_from_the_text(app):
    from montar.ui.widgets import button

    b = button("Couper", icon="scissors")
    assert (b.iconSize().width(), b.iconSize().height()) == (22, 18)
    b.setText("")  # icône seule : plus de marge
    assert b.iconSize().width() == 18
    b.setText("Couper")
    assert b.iconSize().width() == 22


@needs_ffmpeg
def test_empty_timeline_invites_and_takes_files(window, media_dir):
    pytest.importorskip("mlt7")
    editor = window.create_project(NewProjectParams("Vide", "16:9", "720p", 25))
    view = editor.timeline.view
    assert not view.empty.isHidden() and not view.empty.import_button.isHidden()
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(media_dir / n)) for n in ("red.mp4", "clip.mp4")])
    view.dropEvent(QDropEvent(QPointF(400, 60), Qt.DropAction.CopyAction, data,
                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    assert wait_until(lambda: len(editor.project.clips) == 2)
    names = {m.id: m.name for m in editor.project.media}
    first, second = editor.project.clips
    assert [names[c.media_id] for c in (first, second)] == ["red.mp4", "clip.mp4"]
    assert second.start == first.end and view.empty.isHidden()
    assert not editor._timeline_pending


# --- accueil --------------------------------------------------------------------------


@needs_ffmpeg
def test_home_resumes_the_last_project_where_it_was_left(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    path = editor.project.path
    assert wait_until(lambda: editor.player.length == 50)
    editor.player.seek(30)
    assert wait_until(lambda: editor.timeline.view.playhead == 30)
    window.show_home()
    card = window.home.resume
    assert not card.isHidden() and card.entry.path == path
    assert card.entry.position == pytest.approx(1.2) and card.entry.duration == 2
    assert card.resume_button.text() == "Reprendre à 0:01"
    assert card.entry.still and not card._image.isNull()  # l'image où l'on s'était arrêté
    assert card.strip._clips and card.strip.position == pytest.approx(0.6)
    assert window.home.greeting.isHidden() and window.home.recent_box.isHidden()
    card.resume_button.click()  # rouvre au même endroit
    assert window.editor is not None and window.editor.project.path == path
    assert window.editor.timeline.view.playhead == 30
    assert wait_until(lambda: window.editor.preview.timecode.text() == "00:00:01:05")


def test_home_first_launch_then_recent_projects(window):
    home = window.home
    assert not home.greeting.isHidden() and home.resume.isHidden()
    assert not home.projects.empty.isHidden()
    for name in ("Un", "Deux", "Trois"):
        window.create_project(NewProjectParams(name, "16:9", "720p", 25))
    window.show_home()
    assert home.greeting.isHidden() and not home.resume.isHidden()
    assert home.projects.grid.count() == 2  # le dernier est sur la carte
    assert window.projects.projects.grid.count() == 3
    assert home.resume.resume_button.text() == "Ouvrir"  # rien à reprendre : projet vide
    home.search.setText("u")  # la recherche porte sur tous les projets
    assert home.resume.isHidden() and home.projects.grid.count() == 2
    home.search.setText("")
    assert not home.resume.isHidden()


def test_recent_project_menu_opens_from_the_dots(window, monkeypatch):
    for name in ("Un", "Deux"):
        window.create_project(NewProjectParams(name, "16:9", "720p", 25))
    window.show_home()
    pump(50)
    projects = window.home.projects
    grid = projects.grid
    opened, menus = [], []
    projects.openRequested.connect(opened.append)
    grid.menuRequested.disconnect()
    grid.menuRequested.connect(menus.append)
    from PyQt6.QtTest import QTest

    cell = grid.visualItemRect(grid.item(0))
    QTest.mouseClick(grid.viewport(), Qt.MouseButton.LeftButton,
                     pos=grid.dots_rect(cell).center())
    assert len(menus) == 1 and not opened


def test_modules_and_trash_sit_at_the_bottom(window):
    pump(50)
    nav = window.shell._nav
    y = {k: b.mapTo(window, QPoint(0, 0)).y() for k, b in nav.items()}
    order = sorted(y, key=y.get)
    assert order[-3:] == ["modules", "trash", "preferences"]
    assert y["modules"] - y["brand"] > 60


# --- éditeur « aperçu d'abord », étapes, mixage -------------------------------------------------


@needs_ffmpeg
def test_steps_open_the_right_panels(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "son.wav"])
    editor.add_many_to_timeline(list(editor.project.media))
    editor.controller.select(next(c.id for c in editor.project.clips))
    view = editor.timeline.view
    audio = next(t for t in editor.project.tracks if t.kind == "audio")
    before = view.clip_rect(next(c for c in editor.project.clips
                                 if c.track_id == audio.id)).height()
    for key, panel in (("dress", "text"), ("sound", "audio"), ("image", "effects"),
                       ("finish", "finish"), ("edit", "media")):
        editor.step_bar.buttons[key].click()
        assert editor.step == key and view.step == ("sound" if key == "sound" else "edit")
        assert editor.side.currentIndex() == editor._side_index[panel]
        assert view.show_curves is (key == "sound")
        if key == "sound":  # pistes sonores plus hautes, bouton de la courbe
            sound = next(c for c in editor.project.clips if c.track_id == audio.id)
            assert view.clip_rect(sound).height() > before
            assert not editor.timeline.curve_button.isHidden()
        if key == "image":  # les réglages de couleur s'ouvrent avec l'étape
            assert not editor.drawer.isHidden() and \
                editor.inspector.clip_tabs.is_open("color")
    assert editor.timeline.curve_button.isHidden()


@needs_ffmpeg
def test_side_panel_folds_and_makes_room_for_settings(window, media_dir):
    window.resize(1366, 768)
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    pump(100)
    media = editor.rail_buttons["media"]
    media.click()
    assert editor.side.isHidden() and not media.isChecked()  # second clic : replié
    media.click()
    assert not editor.side.isHidden() and media.isChecked()

    window.resize(1100, 680)
    editor.add_to_timeline(editor.project.media[0])
    editor.controller.select(editor.project.clips[0].id)
    pump(100)
    editor.show_settings("color")
    pump(50)
    assert editor.side.isHidden()  # fenêtre étroite : le volet laisse sa place…
    drawer = editor.drawer
    left = drawer.mapTo(window, QPoint(0, 0)).x()
    volume = editor.preview.volume_button  # l'aperçu et ses boutons restent visibles
    assert volume.mapTo(window, QPoint(volume.width(), 0)).x() <= left
    editor.show_inspector(False)
    assert not editor.side.isHidden() and media.isChecked()  # … et revient ensuite


@needs_ffmpeg
def test_clip_bar_acts_on_the_selected_clip(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    bar = editor.timeline
    assert bar.actions.isHidden() or not bar.split_button.isEnabled()
    editor.add_many_to_timeline(list(editor.project.media))
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    assert not bar.actions.isHidden() and bar.clip_name.full_text() == "clip.mp4"
    bar.view.set_playhead(clip.start + 20)
    bar.split_button.click()
    assert len(editor.project.clips) == 3
    photo = next(c for c in editor.project.clips
                 if editor.project.find_media(c.media_id).kind == "image")
    editor.controller.select(photo.id)  # une photo n'a ni vitesse ni volume
    assert bar.speed_button.isHidden() and bar.volume_button.isHidden()
    bar.delete_button.click()
    assert len(editor.project.clips) == 2


@needs_ffmpeg
def test_volume_curve_with_the_mouse(window, media_dir):
    editor = imported_editor(window, media_dir, ["son.wav"])
    editor.add_to_timeline(editor.project.media[0])
    view = editor.timeline.view
    editor.set_step("sound")
    pump(100)
    clip = editor.project.clips[0]
    rect = view.clip_rect(clip)
    port = view.viewport()

    def at(frame, level):
        return QPointF(rect.left() + frame * view.ppf, view._level_y(rect, level)).toPoint()

    left = Qt.MouseButton.LeftButton
    # un clic sur la ligne pose un point ; le second est baissé en glissant
    QTest.mousePress(port, left, pos=at(20, 1))
    QTest.mouseRelease(port, left, pos=at(20, 1))
    QTest.mousePress(port, left, pos=at(50, 1))
    QTest.mouseMove(port, at(50, 0.5))
    QTest.mouseRelease(port, left, pos=at(50, 0.5))
    points = keyframes.volume_points(editor.project.clips[0])
    assert len(points) == 2 and points[0][1] == 1.0
    assert abs(points[1][0] - 50) <= 1 and abs(points[1][1] - 0.5) < 0.06
    assert editor.project.clips[0].start == clip.start  # le clip n'a pas bougé
    assert 0.6 < keyframes.volume_at(editor.project.clips[0], 35) < 0.9
    pump(QApplication.doubleClickInterval() + 50)
    QTest.mouseDClick(port, left, pos=at(50, 0.5))  # double-clic : point retiré
    assert len(keyframes.volume_points(editor.project.clips[0])) == 1
    editor.controller.undo()
    assert len(keyframes.volume_points(editor.project.clips[0])) == 2
    editor.set_step("edit")  # hors de l'étape Son, la ligne ne gêne plus
    assert view.curve_hit(at(20, 1)) is None


@needs_ffmpeg
def test_finish_panel_lists_what_to_check(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    panel = editor.finish_panel
    editor.set_step("finish")
    assert not panel.export_button.isEnabled() and not panel.checks[0].ok
    editor.add_many_to_timeline(list(editor.project.media))
    assert black_passages(editor.project) == [] and panel.export_button.isEnabled()
    assert all(c.ok for c in panel.checks)
    photo = editor.project.clips[-1]
    editor.controller.edit("Écart", lambda t: setattr(t.clip(photo.id), "start",
                                                      photo.start + 25))
    assert black_passages(editor.project) == [(50, 75)]
    assert [c.ok for c in panel.checks].count(False) == 1


@needs_ffmpeg
def test_before_after_only_with_colour_settings(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    compare = editor.preview.compare_button
    assert compare.isHidden()
    editor.controller.edit("Couleur", lambda t: setattr(t.clip(clip.id).color,
                                                        "brightness", 0.3))
    assert not compare.isHidden()
    seen = []
    load = editor.player.load
    editor.player.load = lambda spec: (seen.append(spec), load(spec))
    compare.click()
    editor._reload_player()
    assert seen[-1].tracks[0].clips[0].color.is_identity()
    compare.click()
    editor._reload_player()
    assert seen[-1].tracks[0].clips[0].color.brightness == 0.3


@needs_ffmpeg
def test_settings_fold_by_theme(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    editor.controller.select(editor.project.clips[0].id)
    editor.show_settings("speed")
    tabs = editor.inspector.clip_tabs
    assert [k for k in ("color", "image", "audio", "speed") if tabs.is_open(k)] == ["speed"]
    tabs.headers["image"].click()
    assert tabs.is_open("image") and tabs.is_open("speed")  # les thèmes se cumulent
    tabs.headers["speed"].click()
    assert not tabs.is_open("speed")
    looks = editor.inspector.looks
    looks.picked.emit("vintage")
    assert editor.project.clips[0].preset == "vintage"


def test_mixer_level_follows_the_curve():
    project = Project("p", fps=25)
    track = next(t for t in project.tracks if t.kind == "audio")
    project.media.append(MediaItem(path="/x.wav", kind="audio", duration=4.0))
    clip = Clip(project.media[0].id, track.id, 0, 100)
    project.clips.append(clip)
    peaks = bytes([255] * 1000)
    assert track_level(project, track, 10, lambda _p: peaks) == 1.0
    keyframes.set_volume_points(clip, [[0, 1.0], [50, 0.0]])
    assert track_level(project, track, 60, lambda _p: peaks) == 0.0
    assert abs(track_level(project, track, 25, lambda _p: peaks) - 0.5) < 0.03
    track.muted = True
    assert track_level(project, track, 10, lambda _p: peaks) == 0.0
