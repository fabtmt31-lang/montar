# SPDX-License-Identifier: GPL-3.0-or-later
"""Interface de la 1.19 : retouches, accueil « Reprendre », aperçu d'abord, réglages repliés,
étapes de montage."""
from __future__ import annotations

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl  # noqa: E402
from PyQt6.QtGui import QDropEvent  # noqa: E402

from montar.ui.dialogs.new_project import NewProjectParams  # noqa: E402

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
