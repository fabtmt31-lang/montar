# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests de l'interface (plateforme Qt « offscreen »)."""
import dataclasses
import hashlib
import json
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets")
pytest.importorskip("PyQt6.QtSvg")

from PyQt6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QRectF, Qt, QTimer  # noqa: E402
from PyQt6.QtGui import QMouseEvent, QShortcut  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox, QPushButton  # noqa: E402

from montar import __version__  # noqa: E402
from montar.core import (
    keyframes,  # noqa: E402
    updates,  # noqa: E402
)
from montar.core import mastering as cm  # noqa: E402
from montar.core.project import Project  # noqa: E402
from montar.core.settings import Settings  # noqa: E402
from montar.ui.dialogs.new_project import NewProjectDialog, NewProjectParams  # noqa: E402

from .conftest import needs_ffmpeg  # noqa: E402
from .test_updates import _write, asset, release_json  # noqa: E402


@pytest.fixture(scope="module")
def app():
    from montar.ui import gc_guard
    from montar.ui.theme import theme
    from montar.ui.theme.manager import load_fonts

    instance = QApplication.instance() or QApplication(["montar-tests"])
    gc_guard.install(instance)  # comme l'application : jamais dans un autre fil
    load_fonts()
    theme().apply("light")
    return instance


@pytest.fixture
def window(app, isolated_home, monkeypatch):
    from montar.ui.main_window import MainWindow

    for name in ("warning", "information"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))
    w = MainWindow(Settings(tour_done=True), isolated_home / ".config/montar/settings.json")
    w.show()
    yield w
    w.close()
    # fenêtre détruite tout de suite : laissées à la sortie de Python, les fenêtres des
    # tests étaient détruites dans le désordre et le processus plantait en se fermant
    w.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def pump(ms: int = 50) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_until(predicate, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        pump(50)
    return predicate()


def test_new_project_dialog(app):
    d = NewProjectDialog(aspect="9:16")
    d.name_edit.setText("  Teaser  ")
    p = d.params()
    assert (p.name, p.aspect, p.resolution, p.fps) == ("Teaser", "9:16", "1080p", 25)
    assert "1080 × 1920" in d.info.text()
    d.name_edit.setText("")
    assert not d.create_button.isEnabled()


def test_create_project_and_back_home(window, isolated_home):
    editor = window.create_project(NewProjectParams("Mon vlog", "1:1", "720p", 30))
    assert editor is not None
    path = editor.project.path
    assert path == isolated_home / "Vidéos" / "Montar" / "Mon vlog" / "Mon vlog.montar"
    assert Project.load(path).canvas_size == (720, 720)
    window.show_home()
    assert window.editor is None
    assert [e.name for e in window.recent.entries()] == ["Mon vlog"]
    assert window.home.projects.grid.count() == 1


def test_theme_switch(window):
    from montar.ui.theme import theme

    window.preferences._set_theme("dark")
    assert theme().palette.dark and window.settings.theme == "dark"
    window.preferences._set_theme("light")
    assert not theme().palette.dark


def imported_editor(window, media_dir, names):
    pytest.importorskip("mlt7")
    editor = window.create_project(NewProjectParams("Montage", "16:9", "720p", 25))
    editor.import_files([str(media_dir / n) for n in names])
    assert wait_until(lambda: editor.pending_imports == 0
                      and len(editor.project.media) == len(names))
    return editor


@needs_ffmpeg
def test_import_order_and_duplicates(window, media_dir):
    names = ["son.wav", "clip.mp4", "photo.png", "vertical.mp4"]
    editor = imported_editor(window, media_dir, names)
    editor.import_files([str(media_dir / "clip.mp4")])  # déjà importé : ignoré
    pump(200)
    assert [m.name for m in editor.project.media] == names
    grid = editor.media_panel.grid
    assert len(grid.media_items()) == 4
    # grille unique rangée par rubrique : vidéos, images, puis sons
    from montar.ui.editor.media_panel import ROLE_HEADER
    rows = [grid.item(i).data(ROLE_HEADER) or grid.item(i).text() for i in range(grid.count())]
    assert rows == ["video", "clip.mp4", "vertical.mp4", "image", "photo.png", "sound",
                    "son.wav"]


@needs_ffmpeg
def test_timeline_editing_and_preview(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "son.wav", "red.mp4"])
    clip_media, sound, red = editor.project.media
    view = editor.timeline.view

    # double-clic / « Ajouter à la timeline »
    editor.add_to_timeline(clip_media)
    editor.add_to_timeline(red)
    editor.add_to_timeline(sound)
    clips = editor.project.clips
    assert [(c.start, c.duration) for c in clips] == [(0, 50), (50, 50), (0, 75)]
    assert wait_until(lambda: editor.player.length == 100)

    # aperçu : image rouge au milieu du second clip
    frames = []
    editor.player.frameReady.connect(lambda img, f: frames.append((f, img)))
    editor.player.seek(75)
    assert wait_until(lambda: any(f == 75 for f, _i in frames))
    image = next(img for f, img in frames if f == 75)
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert color.red() > 200 and color.blue() < 60
    assert editor.preview.timecode.text() == "00:00:03:00"
    assert view.playhead == 75

    # raccourci S : coupe le clip sous la tête de lecture
    editor.controller.select(None)
    QTest.keyClick(window, Qt.Key.Key_S)
    assert len(editor.project.clips) == 4
    assert editor.undo_button.isEnabled()
    QTest.keyClick(window, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert len(editor.project.clips) == 3

    # glisser le second clip vers la droite avec la souris
    view.snap = False
    second = editor.project.clips[1]
    rect = view.clip_rect(second)
    start = QPoint(int(rect.center().x()), int(rect.center().y()))
    end = start + QPoint(int(20 * view.ppf), 0)
    drag(view.viewport(), start, end)
    assert editor.controller.selected == second.id
    moved = editor.controller.selected_clip()
    assert moved.start == 70

    # rogner la fin du premier clip
    first = editor.project.clips[0]
    rect = view.clip_rect(first)
    edge = QPoint(int(rect.right()) - 2, int(rect.center().y()))
    drag(view.viewport(), edge, edge - QPoint(int(10 * view.ppf), 0))
    assert editor.project.clips[0].duration == 40

    # couper le son de la piste A1 via son en-tête
    a1 = editor.controller.timeline.first_track("audio")
    row = next(r for r in view.rows() if r.track.id == a1.id)
    (key, button_rect), *_ = view._header_buttons(row)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=button_rect.center())
    assert a1.muted

    # lecture
    editor.player.seek(0)
    editor.player.play()
    assert wait_until(lambda: editor.player.playing)
    assert wait_until(lambda: not editor.player.playing, 10)
    assert editor.player.position == editor.player.length - 1

    # enregistrement automatique
    assert editor.save()
    saved = Project.load(editor.project.path)
    assert [(c.start, c.duration) for c in saved.clips] == [(0, 40), (70, 50), (0, 75)]
    assert next(t for t in saved.tracks if t.id == a1.id).muted


@needs_ffmpeg
def test_timeline_multi_selection_and_merge(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    red, blue = editor.project.media
    editor.add_to_timeline(red)  # 0–50
    editor.add_to_timeline(blue)  # 50–100
    view, controller = editor.timeline.view, editor.controller
    view.snap = False
    a, b = editor.project.clips
    ctrl = Qt.KeyboardModifier.ControlModifier

    def center(clip):
        r = view.clip_rect(clip)
        return QPoint(int(r.center().x()), int(r.center().y()))

    # Ctrl + clic : ajoute puis retire de la sélection
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=center(a))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, ctrl, center(b))
    assert controller.selection == [a.id, b.id] and controller.selected == b.id
    assert editor.timeline.merge_button.isEnabled()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, ctrl, center(b))
    assert controller.selection == [a.id]

    # rectangle tracé dans un espace vide : sélectionne les clips touchés
    row = view.clip_rect(a)
    below = QPoint(int(view.frame_to_x(110)), int(row.bottom()) + 4)
    drag(view.viewport(), below, QPoint(int(view.frame_to_x(25)), int(row.center().y())))
    assert set(controller.selection) == {a.id, b.id}

    # les deux clips glissent ensemble
    drag(view.viewport(), center(a), center(a) + QPoint(int(20 * view.ppf), 0))
    assert (a.start, b.start) == (20, 70)
    controller.undo()
    a, b = editor.project.clips

    # unifier deux morceaux d'un même média : recollés sans calcul
    controller.select(a.id)
    view.set_playhead(25)
    editor.timeline.split()
    first, second = sorted((c for c in editor.project.clips if c.media_id == red.id),
                           key=lambda c: c.start)
    controller.select_many([first.id, second.id])
    QTest.keyClick(window, Qt.Key.Key_J, ctrl)
    assert [c.duration for c in editor.project.clips if c.media_id == red.id] == [50]

    # médias différents : rendu dans medias/ puis un seul clip à la place
    controller.select_many([c.id for c in editor.project.clips])
    editor.timeline.merge_button.click()
    assert wait_until(lambda: len(editor.project.clips) == 1, 60)
    merged = editor.project.clips[0]
    media = editor.project.find_media(merged.media_id)
    assert (merged.start, merged.duration) == (0, 100)
    assert media.path.endswith(".mp4") and "medias" in media.path
    assert controller.selected == merged.id
    controller.undo()
    assert len(editor.project.clips) == 2


@needs_ffmpeg
def test_remove_media_removes_its_clips(window, media_dir, monkeypatch):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    editor.remove_media(editor.project.media[0])
    assert editor.project.media == [] and editor.project.clips == []
    editor.controller.undo()
    assert len(editor.project.media) == 1 and len(editor.project.clips) == 1


def drag(widget, start: QPoint, end: QPoint,
         modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    QTest.mousePress(widget, Qt.MouseButton.LeftButton, modifiers, start)
    steps = 6
    for i in range(1, steps + 1):
        point = start + (end - start) * i / steps
        event = QMouseEvent(QEvent.Type.MouseMove, QPointF(point), QPointF(point),
                            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, modifiers)
        QApplication.sendEvent(widget, event)
    QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, modifiers, end)


# --- J2 ----------------------------------------------------------------------------------


@needs_ffmpeg
def test_inspector_sliders_edit_clip_and_merge_history(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    inspector = editor.inspector
    assert inspector.pages.currentWidget() is inspector._clip
    scale = next(r for r in inspector._sliders if r.getter(clip) == 100 and r._max == 400)
    for value in (90, 80, 70, 60):  # glissement du curseur : une seule étape d'annulation
        scale.moved.emit(value)
    assert clip.transform.scale == pytest.approx(0.6)
    editor.controller.undo()
    assert editor.project.clips[0].transform.scale == 1.0
    assert not editor.controller.history.can_undo or \
        editor.controller.history.undo_label() != "Échelle"


@needs_ffmpeg
def test_text_transition_filter_and_detach(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    red, blue = editor.project.media
    editor.add_to_timeline(red)
    editor.add_to_timeline(blue)
    first, second = editor.project.clips

    # transition depuis le panneau Transitions
    editor.controller.select(first.id)
    assert editor.transitions_panel.target() == (first, second)
    editor.add_transition("dissolve")
    transition = editor.project.transitions[0]
    assert editor.controller.selected_transition == transition.id
    assert editor.inspector.pages.currentWidget() is editor.inspector._transition
    assert second.start == 50 - transition.duration

    # filtre prédéfini sur le second clip
    editor.controller.select(second.id)
    editor.filters_panel._apply("bw")
    assert second.preset == "bw"

    # texte ajouté à la tête de lecture sur une nouvelle piste T1
    editor.timeline.set_playhead(10)
    editor.add_text("lower_third")
    text = editor.controller.selected_clip()
    assert text.is_text and text.start == 10 and text.text.background == "#FFFFFF"
    assert editor.controller.timeline.track(text.track_id).kind == "text"
    assert editor.inspector.pages.currentWidget() is editor.inspector._text
    editor.inspector.text_edit.setPlainText("Fabien · Monteur")
    assert text.text.content == "Fabien · Monteur"

    # l'aperçu affiche le texte : le rendu final contient du blanc (bandeau) en bas à gauche
    frames = []
    editor.player.frameReady.connect(lambda img, f: frames.append((f, img)))
    editor._reload_player()
    editor.player.seek(20)
    assert wait_until(lambda: any(f == 20 for f, _i in frames))
    image = next(img for f, img in frames if f == 20)
    bounds = editor._selection_rect()
    assert bounds is not None
    scale = image.width() / editor.project.canvas_size[0]
    color = image.pixelColor(int((bounds.left() + 4) * scale), int(bounds.center().y() * scale))
    assert color.red() > 200 and color.green() > 200 and color.blue() > 200

    # déplacement du texte dans l'aperçu
    x0 = text.text.x
    editor._on_preview_box("move", editor._selection_rect().translated(192, 0))
    editor.preview.canvas.dragFinished.emit()
    assert text.text.x == pytest.approx(x0 + 192 / editor.project.canvas_size[0])

    # sauvegarde et relecture
    assert editor.save()
    saved = Project.load(editor.project.path)
    assert saved.transitions[0].kind == "dissolve"
    assert any(c.is_text and c.text.content == "Fabien · Monteur" for c in saved.clips)


@needs_ffmpeg
def test_detach_audio_from_menu_logic(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    editor.inspector._detach_audio()
    assert clip.volume == 0
    audio = [c for c in editor.project.clips if c is not clip][0]
    assert editor.controller.timeline.track(audio.track_id).kind == "audio"
    editor.controller.undo()
    assert len(editor.project.clips) == 1 and editor.project.clips[0].volume == 1.0


@needs_ffmpeg
def test_transition_drop_on_junction(window, media_dir):
    from PyQt6.QtCore import QMimeData
    from PyQt6.QtGui import QDropEvent

    from montar.ui.editor.panels import TRANSITION_MIME

    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4", "photo.png"])
    red, blue, photo = editor.project.media
    for m in (red, blue, photo):
        editor.add_to_timeline(m)
    a, b, c = editor.project.clips
    view = editor.timeline.view
    view.snap = False
    rect_b = view.clip_rect(b)
    # près de la jonction b|c (et non a|b) : la transition va entre b et c
    near_bc = QPoint(int(rect_b.right()) - 6, int(rect_b.center().y()))
    assert view.junction_at(near_bc) == (b, c)
    assert view.junction_at(QPoint(int(rect_b.center().x()), int(rect_b.center().y()))) is None
    mime = QMimeData()
    mime.setData(TRANSITION_MIME, b"dip_black")
    event = QDropEvent(QPointF(near_bc), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    view.dropEvent(event)
    t = editor.project.transitions[0]
    assert (t.left_id, t.right_id, t.kind) == (b.id, c.id, "dip_black")
    assert editor.controller.selected_transition == t.id


@needs_ffmpeg
def test_preview_follows_drag(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    clip_media, photo = editor.project.media
    editor.add_to_timeline(clip_media)
    v2 = editor.controller.edit("piste", lambda t: t.add_track("video"))
    editor.timeline.view.add_media(photo, v2.id, 0)
    image_clip = editor.controller.selected_clip()
    editor.player.seek(5)
    assert wait_until(lambda: editor.player.length > 0)
    pump(300)
    frames = []
    editor.player.frameReady.connect(lambda img, f: frames.append(f))
    start = editor._selection_rect()
    for i in range(1, 16):
        editor._on_preview_box("move", start.translated(10 * i, 0))
        pump(40)
    editor.preview.canvas.dragFinished.emit()
    assert len(frames) >= 5  # l'aperçu est mis à jour pendant le geste
    assert image_clip.transform.x == pytest.approx(150 / editor.project.canvas_size[0], abs=1e-3)
    editor.controller.undo()  # tout le geste = une seule étape
    assert editor.controller.selected_clip() is None or \
        editor.project.clips[-1].transform.x == 0


# --- J3 ----------------------------------------------------------------------------------


@needs_ffmpeg
def test_timelapse_tool_with_marked_range(window, media_dir, monkeypatch):

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])  # 50 images
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    view = editor.timeline.view
    view.set_playhead(10)
    QTest.keyClick(window, Qt.Key.Key_I)
    view.set_playhead(42)
    QTest.keyClick(window, Qt.Key.Key_O)
    assert view.selection_range == (clip.id, 10, 42)

    tools = dict((t.id, (m, t)) for m, t in editor.modules.tools_for(clip, "speed"))
    assert "timelapse.apply" in tools
    import importlib

    dialog_module = importlib.import_module("montar_modules.timelapse.dialog")
    monkeypatch.setattr(dialog_module.TimelapseDialog, "exec",
                        lambda self: dialog_module.QDialog.DialogCode.Accepted)
    module_id, tool = tools["timelapse.apply"]
    editor.modules.run_tool(module_id, tool, clip)
    segment = editor.controller.selected_clip()
    assert segment.modules["timelapse"]["source_frames"] == 32
    assert segment.duration == 2  # ×16 par défaut
    assert [c.duration for c in sorted(editor.project.clips, key=lambda c: c.start)] == \
        [10, 2, 8]
    assert "TL ×16" in editor.modules.badges(segment)

    # le pré-calcul se lance en arrière-plan puis remplace l'aperçu provisoire
    editor._reload_player()
    assert editor.modules.jobs.jobs  # tâche en cours, aperçu provisoire par saut d'images
    assert wait_until(lambda: not editor.modules.jobs.jobs, 30)
    assert not editor.modules.jobs.failed
    override = editor.modules.hook(segment, editor.project.media[0])
    assert override is not None and override.path.endswith(".mp4") and override.speed == 1.0

    # retirer le timelapse réunit les trois morceaux
    remove = dict((t.id, (m, t)) for m, t in editor.modules.tools_for(segment))
    editor.modules.run_tool(*remove["timelapse.remove"], segment)
    assert len(editor.project.clips) == 1 and editor.project.clips[0].duration == 50
    editor.controller.undo()
    assert len(editor.project.clips) == 3


@needs_ffmpeg
def test_missing_module_keeps_settings(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.edit_clip("x", clip.id,
                                lambda c: c.modules.update({"inconnu.effet": {"a": 1}}))
    editor.controller.select(clip.id)
    assert editor.inspector.missing.isVisibleTo(editor.inspector)
    assert "inconnu.effet" in editor.inspector.missing.text()
    assert editor.save()
    assert Project.load(editor.project.path).clips[0].modules == {"inconnu.effet": {"a": 1}}


# --- 0.4.1 : manipulation dans l'aperçu ---------------------------------------------------


def _canvas_drag(canvas, start, end, modifiers=Qt.KeyboardModifier.NoModifier, steps=10):
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, modifiers, start.toPoint())
    for i in range(1, steps + 1):
        p = start + (end - start) * (i / steps)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.Type.MouseMove, p, p, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
            modifiers))
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, modifiers, end.toPoint())


@pytest.fixture
def canvas(app):
    from PyQt6.QtGui import QImage

    from montar.ui.editor.preview import PreviewCanvas

    c = PreviewCanvas()
    c.resize(640, 360)  # 1 pixel écran = 2 pixels de la toile
    c.set_canvas(1280, 720)
    image = QImage(640, 360, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.darkGreen)
    c.set_image(image)
    c.show()
    boxes = []
    c.boxChanged.connect(lambda mode, rect: boxes.append((mode, rect)))
    yield c, boxes
    c.close()


def test_corner_resize_keeps_opposite_corner(canvas):
    c, boxes = canvas
    c.set_selection(QRectF(200, 100, 400, 300))
    # coin bas-droit (600, 400) → (450, 400) dans la toile, soit (300, 200) → (225, 200) écran
    _canvas_drag(c, QPointF(300, 200), QPointF(225, 200),
                 Qt.KeyboardModifier.ControlModifier)
    mode, rect = boxes[-1]
    assert mode == "scale"
    assert (rect.left(), rect.top()) == pytest.approx((200, 100), abs=0.5)
    # proportions conservées
    assert rect.width() / rect.height() == pytest.approx(4 / 3, abs=1e-3)
    assert rect.right() < 600


def test_move_snaps_to_centre_with_guides(canvas):
    c, boxes = canvas
    c.set_selection(QRectF(100, 100, 400, 200))  # centre (300, 200)
    # centre amené près du centre de la toile (640, 360) à 6 px près
    _canvas_drag(c, QPointF(150, 100), QPointF(150 + 167, 100 + 77))
    mode, rect = boxes[-1]
    assert mode == "move" and (rect.center().x(), rect.center().y()) == (640, 360)
    # avec Ctrl, pas d'aimantation
    boxes.clear()
    c.set_selection(QRectF(100, 100, 400, 200))
    _canvas_drag(c, QPointF(150, 100), QPointF(150 + 167, 100 + 77),
                 Qt.KeyboardModifier.ControlModifier)
    assert boxes[-1][1].center() != QPointF(640, 360)


def test_rotated_selection_hit_test(canvas):
    c, _boxes = canvas
    c.set_selection(QRectF(440, 310, 400, 100), 90)  # bande verticale une fois tournée
    assert c._hit(QPointF(320, 180)) == ("move", -1)
    assert c._hit(QPointF(320 + 90, 180)) is None  # dans le cadre non tourné, pas tourné
    assert c._hit(QPointF(320, 180 + 90)) == ("move", -1)
    # coin haut-gauche tourné de 90° : en haut à droite
    assert c._hit(QPointF(320 + 25, 180 - 100)) == ("scale", 0)


@needs_ffmpeg
def test_preview_resize_matches_render(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    clip_media, photo = editor.project.media
    editor.add_to_timeline(clip_media)
    v2 = editor.controller.edit("piste", lambda t: t.add_track("video"))
    editor.timeline.view.add_media(photo, v2.id, 0)
    image_clip = editor.controller.selected_clip()
    image_clip.transform.crop_left = 0.2
    editor.player.seek(5)
    pump(200)
    start = editor._selection_rect()
    target = QRectF(start.left(), start.top(), start.width() * 0.5, start.height() * 0.5)
    editor._on_preview_box("scale", target)
    editor.preview.canvas.dragFinished.emit()
    got = editor._selection_rect()
    assert (got.left(), got.top(), got.width()) == pytest.approx(
        (target.left(), target.top(), target.width()), abs=0.5)


# --- 0.4.1 : timeline ----------------------------------------------------------------------


@needs_ffmpeg
def test_timeline_range_isolate_new_track_and_reorder(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    red, blue = editor.project.media
    editor.add_to_timeline(red)
    editor.add_to_timeline(blue)
    first, second = editor.project.clips
    view, panel = editor.timeline.view, editor.timeline
    view.snap = False
    vp = view.viewport()

    # Maj + glisser sur un clip : sélection d'une plage, puis « Isoler »
    r = view.clip_rect(first)
    y = int(r.center().y())
    a, b = QPoint(int(r.left() + r.width() * 0.25), y), QPoint(int(r.left() + r.width() * 0.75), y)
    drag(vp, a, b, Qt.KeyboardModifier.ShiftModifier)
    assert view.selection_range is not None and view.selection_range[0] == first.id
    assert first.start == 0  # le clip n'a pas bougé
    assert panel.isolate_button.isEnabled()
    _cid, start, end = view.selection_range
    panel.isolate_button.click()
    middle = editor.controller.selected_clip()
    assert (middle.start, middle.end) == (start, end)
    assert len(editor.project.clips) == 4 and view.selection_range is None

    # glisser un clip sur la limite haute de V1 : nouvelle piste vidéo au-dessus
    v1 = editor.controller.timeline.first_track("video")
    rect = view.clip_rect(second)
    row_top = view._row_rect(next(r for r in view.rows() if r.track.id == v1.id)).top()
    grab = QPoint(int(rect.center().x()), int(rect.center().y()))
    drag(vp, grab, QPoint(grab.x(), row_top))
    tracks = [t for t in editor.project.tracks if t.kind == "video"]
    assert len(tracks) == 2 and second.track_id == tracks[0].id != v1.id

    # glisser l'en-tête de la nouvelle piste sous V1 : l'ordre des pistes change
    new_row = next(r for r in view.rows() if r.track.id == second.track_id)
    v1_row = next(r for r in view.rows() if r.track.id == v1.id)
    start_pt = QPoint(30, view._row_rect(new_row).center().y())
    drag(vp, start_pt, QPoint(30, view._row_rect(v1_row).bottom() - 2))
    videos = [t.id for t in editor.project.tracks if t.kind == "video"]
    assert videos == [v1.id, second.track_id]
    editor.controller.undo()
    assert [t.id for t in editor.project.tracks if t.kind == "video"] == \
        [second.track_id, v1.id]


@needs_ffmpeg
def test_detached_clip_hides_waveform(window, media_dir, monkeypatch):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    view = editor.timeline.view
    painted = []
    monkeypatch.setattr(view, "_paint_waveform", lambda _p, c, *a: painted.append(c.id))
    view.viewport().repaint()
    assert clip.id in painted
    editor.controller.edit("détacher", lambda t: t.detach_audio(clip.id))
    painted.clear()
    view.viewport().repaint()
    assert clip.id not in painted and len(painted) == 1  # seul le clip audio détaché
    assert "mute" in view._badges(clip, editor.project.media[0])



@needs_ffmpeg
def test_timelapse_job_cancel_and_retry(window, media_dir, monkeypatch):
    import importlib
    import sys

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    core = importlib.import_module("montar_modules.timelapse.core")
    editor.controller.edit("tl", lambda t: core.apply(t, clip.id, 0, 40, core.Settings()))
    # ffmpeg remplacé par un processus qui ne répond plus
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    real = core.ffmpeg_command
    monkeypatch.setattr(core, "ffmpeg_command", lambda *a: (sleeper, 3))
    editor._reload_player()
    jobs = editor.modules.jobs
    assert wait_until(lambda: jobs.jobs and editor.busy.isVisibleTo(editor))
    # calcul en cours : le projet est protégé (fenêtre au-dessus, raccourcis coupés)
    assert editor.busy.geometry() == editor.rect()
    assert not any(s.isEnabled() for s in editor.findChildren(QShortcut))
    editor.busy.cancel_button.click()
    assert wait_until(lambda: not jobs.jobs, 5)
    assert editor.failed_box.isVisibleTo(editor) and "annulé" in editor.failed_label.text()
    assert not editor.busy.isVisibleTo(editor)
    assert all(s.isEnabled() for s in editor.findChildren(QShortcut))
    editor._reload_player()
    pump(200)
    assert not jobs.jobs  # une annulation n'est pas relancée d'elle-même
    monkeypatch.setattr(core, "ffmpeg_command", real)
    editor.retry_button.click()
    assert wait_until(lambda: not jobs.jobs and not jobs.failed, 30)
    assert not editor.failed_box.isVisibleTo(editor)
    segment = next(c for c in editor.project.clips if c.modules)
    assert editor.modules.hook(segment, editor.project.media[0]) is not None


# --- 0.5 : dossier de projet --------------------------------------------------------------


@needs_ffmpeg
def test_import_copies_media_into_project(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    folder = editor.project.path.parent / "medias"
    assert {Path(m.path) for m in editor.project.media} == {folder / "clip.mp4",
                                                              folder / "photo.png"}
    assert {m.original_path for m in editor.project.media} == {
        str(media_dir / "clip.mp4"), str(media_dir / "photo.png")}
    editor.import_files([str(media_dir / "clip.mp4")])  # déjà importé : ignoré
    pump(300)
    assert len(editor.project.media) == 2 and editor.pending_imports == 0
    assert not editor.jobs_box.isVisibleTo(editor)


@needs_ffmpeg
def test_old_project_moves_into_folder_and_gathers_media(window, isolated_home, media_dir):
    from montar.core.project import MediaItem
    from montar.media.probe import probe

    root = isolated_home / "Vidéos" / "Montar"
    root.mkdir(parents=True, exist_ok=True)
    old = Project("Ancien")
    item = probe(str(media_dir / "clip.mp4"))
    old.media.append(MediaItem(**{**item.__dict__}))
    old.save(root / "Ancien.montar")
    editor = window.open_project(root / "Ancien.montar")
    assert editor.project.path == root / "Ancien" / "Ancien.montar"
    assert not (root / "Ancien.montar").exists()
    copy = root / "Ancien" / "medias" / "clip.mp4"
    assert wait_until(lambda: editor.project.media[0].path == str(copy))
    assert editor.project.media[0].original_path == str(media_dir / "clip.mp4")
    assert copy.exists() and (media_dir / "clip.mp4").exists()  # l'original est intact
    assert editor.save()
    assert Project.load(editor.project.path).media[0].path == str(copy)


# --- J4 : export ------------------------------------------------------------------------


@needs_ffmpeg
def test_acceptance_scenario_export(window, media_dir, monkeypatch):
    """Cahier des charges §10 : projet 16:9 → 3 vidéos + 1 musique → couper, ordonner,
    2 transitions, un titre → Timelapse ×20 sur une portion → export MP4 1080p → relecture."""
    import importlib
    import json
    import shutil
    import subprocess

    from montar.ui.dialogs.export import ExportDialog

    editor = window.create_project(NewProjectParams("Recette", "16:9", "1080p", 25))
    editor.import_files([str(media_dir / n) for n in ("clip.mp4", "red.mp4", "blue.mp4",
                                                     "son.wav")])
    assert wait_until(lambda: editor.pending_imports == 0 and len(editor.project.media) == 4)
    by_name = {m.name: m for m in editor.project.media}
    for name in ("clip.mp4", "red.mp4", "blue.mp4", "son.wav"):
        editor.add_to_timeline(by_name[name])
    ctl = editor.controller
    clips = lambda: sorted((c for c in editor.project.clips  # noqa: E731
                            if ctl.timeline.track(c.track_id).kind == "video"),
                           key=lambda c: c.start)
    first, red, blue = clips()
    ctl.edit("couper", lambda t: t.split_at(25, first.id))
    ctl.edit("ordonner", lambda t: t.move_clip(blue.id, blue.track_id, 400))  # bleu à la fin
    ctl.edit("combler", lambda t: t.move_clip(blue.id, blue.track_id, red.end))
    a, b, c, d = clips()
    ctl.edit("t1", lambda t: t.add_transition(a.id, b.id, "dissolve"))
    ctl.edit("t2", lambda t: t.add_transition(c.id, d.id, "dip_black"))
    editor.add_text("title")
    core = importlib.import_module("montar_modules.timelapse.core")
    red_clip = next(x for x in clips() if x.media_id == by_name["red.mp4"].id)
    ctl.edit("tl", lambda t: core.apply(t, red_clip.id, red_clip.start + 5,
                                        red_clip.start + 45, core.Settings(factor=20)))
    editor._reload_player()
    assert wait_until(lambda: not editor.modules.jobs.jobs, 60)
    assert not editor.modules.pending_sources()

    monkeypatch.setattr(ExportDialog, "exec", lambda self: ExportDialog.DialogCode.Accepted)
    editor._notify_export = False
    results = []
    editor.exportFinished.connect(results.append)
    editor.open_export()
    assert editor._export_job is not None and not editor.export_button.isEnabled()
    assert editor.busy.isVisibleTo(editor) and "Recette.mp4" in editor.busy.title.text()
    assert wait_until(lambda: results, 180)
    assert results == [""]
    target = editor.project.path.parent / "exports" / "Recette.mp4"
    out = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries",
                          "stream=codec_type,codec_name,width,height:format=duration",
                          "-of", "json", str(target)], capture_output=True, text=True,
                         check=True).stdout
    data = json.loads(out)
    streams = {s["codec_type"]: s for s in data["streams"]}
    assert (streams["video"]["codec_name"], streams["video"]["width"],
            streams["video"]["height"]) == ("h264", 1920, 1080)
    assert streams["audio"]["codec_name"] == "aac"
    length = editor.controller.timeline.length()
    assert float(data["format"]["duration"]) == pytest.approx(length / 25, abs=0.15)
    # relecture par un lecteur tiers : ffmpeg décode tout le fichier sans erreur
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-xerror", "-i", str(target),
                    "-f", "null", "-"], check=True, capture_output=True)
    assert editor.export_button.isEnabled() and not editor.busy.isVisibleTo(editor)


@needs_ffmpeg
def test_export_dialog_settings(window, media_dir):
    from montar.ui.dialogs.export import ExportDialog

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    dialog = ExportDialog(editor.project, 50, None, editor.project.path.parent / "exports")
    s = dialog.settings()
    assert (s.format, s.codec, s.width, s.height, s.fps, s.quality) == \
        ("mp4", "h264", 1280, 720, 25, "balanced")
    assert s.path.endswith("Montage.mp4") and not dialog.recommended.isHidden()
    dialog.video_formats.buttons["gif"].click()
    s = dialog.settings()
    assert s.format == "gif" and (s.width, s.height) == (854, 480) and s.path.endswith(".gif")
    assert not dialog.resolutions.buttons["1080p"].isEnabled()
    dialog.tabs.button("audio").click()
    s = dialog.settings()
    assert s.audio_only and s.format == "mp3" and s.path.endswith("Montage.mp3")
    assert dialog.summary_output.text() == "MP3" and dialog.summary_size.text().startswith("≈")
    dialog.quality.setValue(2)
    assert dialog.settings().quality == "max" and dialog.recommended.isHidden()


@needs_ffmpeg
def test_preferences_switches_apply_to_editor(window, media_dir, monkeypatch):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    view = editor.timeline.view
    painted = []
    monkeypatch.setattr(view, "_paint_waveform", lambda _p, c, *a: painted.append(c.id))
    prefs = window.preferences
    prefs.switches["video_waveforms"].click()  # désactivé
    assert window.settings.video_waveforms is False and view.video_waveforms is False
    view.viewport().repaint()
    assert painted == []
    prefs.switches["hardware_export"].click()
    assert editor._hardware is True
    prefs.switches["snap"].click()
    assert window.settings.snap is False
    assert editor.timeline.magnet.isChecked()  # projet ouvert : inchangé
    saved = Settings.load(window._settings_file)
    assert (saved.video_waveforms, saved.hardware_export, saved.snap) == (False, True, False)


# --- J5 ---------------------------------------------------------------------------------


@needs_ffmpeg
def test_media_panel_search_and_usage(window, media_dir):
    from montar.ui.thumbgrid import ROLE_USED

    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png", "son.wav"])
    clip, photo, son = editor.project.media
    panel = editor.media_panel
    editor.add_to_timeline(photo)
    item = panel._items
    assert item[photo.id].data(ROLE_USED) and not item[clip.id].data(ROLE_USED)
    shown = lambda: {m for m, it in item.items() if not it.isHidden()}  # noqa: E731
    panel.usage.button("used").click()
    assert shown() == {photo.id}
    panel.usage.button("unused").click()
    assert shown() == {clip.id, son.id}
    panel.search.setText("SON")
    assert shown() == {son.id}
    panel.usage.button("all").click()
    panel.search.clear()
    assert shown() == {clip.id, photo.id, son.id}
    editor.controller.undo()  # le clip de la photo disparaît : plus de pastille
    assert not item[photo.id].data(ROLE_USED)


@needs_ffmpeg
@pytest.mark.parametrize("mode", ["copy", "replace"])
def test_edit_media_copy_or_replace(window, media_dir, mode):
    from montar.media.edit import MediaEdit

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    media = editor.project.media[0]
    editor.add_to_timeline(media)
    clip = editor.project.clips[0]
    edit = MediaEdit(trim_in=0.0, trim_out=1.0, rotation=90)
    editor.start_media_edit(media, edit, mode)
    assert editor.busy.isVisibleTo(editor)
    assert wait_until(lambda: not editor._media_edits, 60)
    assert not editor.busy.isVisibleTo(editor)
    medias = editor.project.media
    if mode == "copy":
        assert len(medias) == 2 and medias[0].path == media.path
        new = medias[1]
        assert new.id != media.id and clip.media_id == media.id
    else:
        assert len(medias) == 1 and medias[0].id == media.id
        new = medias[0]
        assert clip.duration == 25  # le clip ne dépasse plus le média raccourci
        editor.controller.undo()
        assert editor.project.media[0].path == media.path  # l'original revient
    assert "(modifié)" in new.name and (new.width, new.height) == (360, 640)
    assert new.duration == pytest.approx(1.0, abs=0.1)


@needs_ffmpeg
def test_media_editor_dialog_preview(window, media_dir):
    from montar.engine import get_engine
    from montar.ui.dialogs.media_editor import MediaEditorDialog

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    dialog = MediaEditorDialog(editor.project.media[0], get_engine, True, editor)
    assert not dialog.replace_button.isEnabled()  # rien de modifié
    dialog.crop_rows["crop_left"].moved.emit(25)
    dialog._rotate(90)
    dialog.color_rows["saturation"].moved.emit(-100)
    assert dialog.replace_button.isEnabled()
    # un seul grand lecteur : l'image arrive du fil de lecture, réglages appliqués
    assert wait_until(lambda: dialog.screen.pixmap() is not None
                      and not dialog.screen.pixmap().isNull())
    assert wait_until(lambda: dialog.screen.pixmap().height() > dialog.screen.pixmap().width())
    assert dialog.edit.output_size(editor.project.media[0]) == (360, 480)
    dialog.view.set_current("original")  # bascule (ou C maintenue) : l'original
    dialog._view_changed()
    assert wait_until(lambda: dialog.screen.pixmap().width() > dialog.screen.pixmap().height())
    dialog.view.set_current("edited")
    dialog._view_changed()
    dialog.position.setValue(10)
    dialog._mark("in")
    dialog.position.setValue(40)
    dialog._mark("out")
    assert dialog.edit.segment(editor.project.media[0]) == pytest.approx((0.4, 1.6))
    assert dialog.trim_bar.kept[0] == pytest.approx(0.4 / editor.project.media[0].duration)
    # lecture en boucle sur la partie gardée
    dialog.toggle_play()
    assert wait_until(lambda: dialog.player.playing)
    assert wait_until(lambda: 10 <= dialog.position.value() < 40)
    dialog.toggle_play()
    assert wait_until(lambda: not dialog.player.playing)
    dialog.timelapse.setChecked(True)
    assert dialog.edit.timelapse["factor"] == 16
    dialog.reject()
    assert dialog.player is None


@needs_ffmpeg
def test_screen_recording_is_imported(window, media_dir, tmp_path, monkeypatch):
    import shutil as _shutil
    import subprocess as _subprocess

    if _shutil.which("Xvfb") is None:
        pytest.skip("Xvfb absent")
    from montar.media.recorder import RecordOptions

    xvfb = _subprocess.Popen(["Xvfb", ":96", "-screen", "0", "640x360x24"],
                             stdout=_subprocess.DEVNULL, stderr=_subprocess.DEVNULL)
    try:
        pump(1000)
        monkeypatch.setenv("DISPLAY", ":96")
        editor = imported_editor(window, media_dir, ["clip.mp4"])
        target = editor.project.media_dir / "Enregistrement test.mp4"
        results = []
        editor.recordingFinished.connect(results.append)
        editor.start_recording(RecordOptions(geometry=(0, 0, 640, 360), microphone=False),
                               target, countdown=0)
        assert editor._record_bar is not None and editor._recorder.running
        pump(2000)
        editor.stop_recording()
        assert results == [str(target)] and editor._record_bar is None
        assert wait_until(lambda: len(editor.project.media) == 2)
        recorded = editor.project.media[1]
        assert recorded.path == str(target) and recorded.kind == "video"
        assert (recorded.width, recorded.height) == (640, 360)
    finally:
        xvfb.terminate()
        xvfb.wait(5)


@needs_ffmpeg
def test_apply_effect_or_module(window, media_dir, monkeypatch):
    from montar.ui.dialogs.apply_effect import ROLE_ACTION, ApplyEffectDialog
    from montar.ui.editor.apply import actions_for

    editor = imported_editor(window, media_dir, ["clip.mp4", "son.wav"])
    clip_media, son = editor.project.media
    editor.add_to_timeline(clip_media)
    editor.add_to_timeline(son)
    video = next(c for c in editor.project.clips if c.media_id == clip_media.id)
    audio = next(c for c in editor.project.clips if c.media_id == son.id)
    kinds = {(a.kind, a.key) for a in actions_for(video, True, editor.modules)}
    assert {("tool", "timelapse.apply"), ("preset", "sepia"), ("effect", "blur")} <= kinds
    # pour un son : seulement les sous-titres automatiques
    assert [a.key for a in actions_for(audio, False, editor.modules)] == \
        ["transcription.sous_titres"]

    # fenêtre : recherche, catégories vides masquées
    dialog = ApplyEffectDialog(actions_for(video, True, editor.modules), "test")
    dialog.search.setText("délavées")  # cherche aussi dans les descriptions
    shown = [dialog.list.item(i) for i in range(dialog.list.count())
             if not dialog.list.item(i).isHidden()]
    assert [i.data(ROLE_ACTION).key for i in shown if i.data(ROLE_ACTION)] == ["fade"]
    assert len(shown) == 2 and dialog.apply_button.isEnabled()  # titre « FILTRES » + délavé

    # application sur une plage : le clip est coupé, seule la partie du milieu est filtrée
    editor.timeline.view.selection_range = (video.id, 10, 30)
    chosen = {}

    def fake_exec(self):
        self.select(*chosen["target"])
        self._accept()
        return ApplyEffectDialog.DialogCode.Accepted

    monkeypatch.setattr(ApplyEffectDialog, "exec", fake_exec)
    chosen["target"] = ("preset", "sepia")
    editor.open_apply(video.id)
    parts = sorted((c for c in editor.project.clips if c.media_id == clip_media.id),
                   key=lambda c: c.start)
    assert [(c.start, c.end, c.preset) for c in parts] == [(0, 10, ""), (10, 30, "sepia"),
                                                           (30, 50, "")]
    assert editor.side.currentWidget() is editor.filters_panel
    chosen["target"] = ("effect", "vignette")
    editor.open_apply(parts[0].id)
    assert parts[0].effects.vignette == 0.5 and editor.side.currentWidget() is \
        editor.effects_panel

    # outil d'un module (Timelapse) par la même fenêtre
    import importlib

    tl_dialog = importlib.import_module("montar_modules.timelapse.dialog")
    monkeypatch.setattr(tl_dialog.TimelapseDialog, "exec",
                        lambda self: tl_dialog.QDialog.DialogCode.Accepted)
    chosen["target"] = ("tool", "timelapse.apply")
    editor.open_apply(parts[2].id)
    assert any("timelapse" in c.modules for c in editor.project.clips)


def _unlink_released(editor, path: Path) -> None:
    """Supprime un média ; sous Windows, un fichier ouvert (lecteur de l'aperçu) ne peut pas
    l'être : l'aperçu le relâche d'abord."""
    def unlink() -> bool:
        try:
            path.unlink()
        except PermissionError:
            return False
        return True

    if not unlink():
        editor.player._close.emit()
        assert wait_until(unlink, 10)


@needs_ffmpeg
def test_save_as_and_relink(window, media_dir, tmp_path, monkeypatch):
    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    editor.add_to_timeline(editor.project.media[0])
    original = editor.project.path
    copy_editor = window.save_project_as("Montage bis")
    assert copy_editor is window.editor and copy_editor.project.name == "Montage bis"
    assert copy_editor.project.path.parent.name == "Montage bis"
    assert len(copy_editor.project.media) == 2 and len(copy_editor.project.clips) == 1
    assert all(str(copy_editor.project.path.parent) in m.path
               for m in copy_editor.project.media)
    assert original.exists()

    # médias supprimés du disque : bandeau, puis reliaison (avec recherche des autres)
    elsewhere = tmp_path / "ailleurs"
    elsewhere.mkdir()
    for m in copy_editor.project.media:
        _shutil = __import__("shutil")
        _shutil.copy(m.path, elsewhere / Path(m.path).name)
        _unlink_released(copy_editor, Path(m.path))
    # retour dans montar après avoir supprimé les fichiers : existence relue
    copy_editor._app_state_changed(Qt.ApplicationState.ApplicationActive)
    panel = copy_editor.media_panel
    assert panel.missing_box.isVisibleTo(panel) and "2" in panel.missing_label.text()
    clip_media = copy_editor.project.media[0]
    copy_editor.relink(clip_media, str(elsewhere / "clip.mp4"))
    assert wait_until(lambda: not copy_editor.missing_media(), 30)
    assert all(m.exists and "medias" in m.path for m in copy_editor.project.media)
    copy_editor._update_used_media()
    assert not panel.missing_box.isVisibleTo(panel)

    # accueil : dupliquer un projet
    window.show_home()
    window.duplicate(original)
    assert "Montage (copie)" in [e.name for e in window.recent.entries()]


@needs_ffmpeg
def test_trash_and_library_pages(window, media_dir, monkeypatch):
    from montar.ui.home.library import LibraryDialog

    editor = imported_editor(window, media_dir, ["clip.mp4", "photo.png"])
    first = editor.project.path
    assert editor.save()
    other = window.create_project(NewProjectParams("Autre", "16:9", "720p", 25))
    # médiathèque : médias des autres projets, ajoutés (copiés) au projet ouvert
    items = other.library_provider()
    assert {i.media.name for i in items} == {"clip.mp4", "photo.png"}
    monkeypatch.setattr(LibraryDialog, "exec", lambda self: (
        self.library.grid.selectAll(), LibraryDialog.DialogCode.Accepted)[1])
    other.open_library()
    assert wait_until(lambda: len(other.project.media) == 2)
    assert all(str(other.project.path.parent) in m.path for m in other.project.media)
    window.show_home()
    window.shell.show_page("library")
    assert window.library_page.library.grid.count() == 2  # même fichier : une seule fois
    # corbeille : mettre, restaurer
    window.move_to_trash(first)
    assert not first.exists() and "Montage" not in [e.name for e in window.recent.entries()]
    window.shell.show_page("trash")
    assert window.trash_page.rows.count() == 1
    window.trash_page._restore(window.trash.entries()[0])
    assert first.exists() and "Montage" in [e.name for e in window.recent.entries()]


# --- J5-C : aperçu ---------------------------------------------------------------------------


def test_shuttle_speeds():
    from montar.ui.editor.player import shuttle

    assert shuttle(1, False, 1) == 1  # L à l'arrêt : lecture
    assert [shuttle(s, True, 1) for s in (1, 2, 4, 8)] == [2, 4, 8, 8]
    assert shuttle(4, True, -1) == -1  # changement de sens : ×1
    assert shuttle(-2, True, -1) == -4


@needs_ffmpeg
def test_preview_shuttle_zoom_volume_fullscreen(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    player, preview = editor.player, editor.preview
    assert wait_until(lambda: player.length == 50)

    # L, L : lecture avant ×2 ; K : pause ; J depuis la fin : lecture arrière
    QTest.keyClick(window, Qt.Key.Key_L)
    assert wait_until(lambda: player.playing)
    QTest.keyClick(window, Qt.Key.Key_L)
    assert wait_until(lambda: player.speed == 2)
    assert preview.speed_label.text() == "▶▶ ×2"
    QTest.keyClick(window, Qt.Key.Key_K)
    assert wait_until(lambda: not player.playing and player.speed == 1)
    player.seek(40)
    assert wait_until(lambda: player.position == 40)
    QTest.keyClick(window, Qt.Key.Key_J)
    assert wait_until(lambda: player.speed == -1)
    assert wait_until(lambda: not player.playing)  # arrivé au début
    assert player.position == 0

    # zoom 200 % : le cadre dépasse la zone et se déplace à la molette
    canvas = preview.canvas
    preview.set_zoom(2.0)
    assert preview.zoom_button.text() == "200 %"
    big = canvas.frame_rect()
    assert big.width() > canvas.width()
    canvas.pan_by(-10_000, 0)
    assert canvas.frame_rect().right() == pytest.approx(canvas.width(), abs=0.5)
    preview.set_zoom(None)
    assert canvas.frame_rect().width() <= canvas.width() + 0.5

    # volume : mémorisé dans les préférences
    preview.volume_slider.setValue(40)
    assert player.volume == pytest.approx(0.4)
    assert window.settings.preview_volume == pytest.approx(0.4)
    preview.mute_action.setChecked(True)
    assert player.volume == 0.0 and window.settings.preview_volume == pytest.approx(0.4)

    # plein écran, refermé par Échap
    preview.toggle_fullscreen()
    full = preview.fullscreen
    assert full is not None and full.isVisible()
    full.activateWindow()
    QTest.qWaitForWindowActive(full)
    QTest.keyClick(full, Qt.Key.Key_Escape)
    assert wait_until(lambda: preview.fullscreen is None)

    # plein écran : barre de lecture, puis double-clic pour quitter (plantait : la fonction
    # branchée sur le double-clic renvoyait une valeur à Qt)
    preview.toggle_fullscreen()
    full = preview.fullscreen
    assert full.bar.isVisible() and full.position.maximum() == 49
    full.play_button.click()
    assert wait_until(lambda: player.playing)
    full.play_button.click()
    assert wait_until(lambda: not player.playing)
    QTest.mouseDClick(full.canvas, Qt.MouseButton.LeftButton, pos=full.canvas.rect().center())
    assert wait_until(lambda: preview.fullscreen is None)
    player.seek(10)
    assert wait_until(lambda: player.position == 10)


# --- J5-D : sauvegarde et stockage --------------------------------------------------------------


def test_manual_save_asks_before_closing(window, monkeypatch):
    editor = window.create_project(NewProjectParams("Manuel", "16:9", "720p", 25))
    window.settings.autosave = False
    window.settings.backup_minutes = 5
    editor.apply_preferences(window.settings)
    assert editor.backup_every == 300
    editor.controller.edit("piste", lambda t: t.add_track("video"))
    assert editor.dirty and not editor._save_timer.isActive()
    saved_tracks = len(Project.load(editor.project.path).tracks)

    answers = [QMessageBox.StandardButton.Cancel]
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: answers.pop()))
    window.show_home()
    assert window.editor is editor  # annulé : le projet reste ouvert
    answers.append(QMessageBox.StandardButton.Discard)
    window.show_home()
    assert window.editor is None
    assert len(Project.load(editor.project.path).tracks) == saved_tracks


def test_preferences_storage_card(window, isolated_home, monkeypatch):
    prefs = window.preferences
    thumbs = window.cache / "thumbnails"
    thumbs.mkdir(parents=True, exist_ok=True)
    (thumbs / "x.jpg").write_bytes(b"0" * 2_000_000)
    prefs.refresh_storage()
    assert "2 Mo" in prefs._cache_row.subtitle_label.text()
    assert prefs.clear_cache_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    prefs.clear_cache_button.click()
    assert not thumbs.exists() and not prefs.clear_cache_button.isEnabled()
    prefs.backup_interval.button("10").click()
    assert window.settings.backup_minutes == 10
    prefs.autosave.click()
    assert window.settings.autosave is False


# --- J5-E : marqueurs et voix off ---------------------------------------------------------------


@needs_ffmpeg
def test_markers_in_timeline(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    view = editor.timeline.view
    assert wait_until(lambda: editor.player.length == 50)
    editor.player.seek(20)
    assert wait_until(lambda: view.playhead == 20)
    QTest.keyClick(window, Qt.Key.Key_M)
    assert [m.frame for m in editor.project.markers] == [20]
    editor.player.seek(0)
    assert wait_until(lambda: view.playhead == 0)
    QTest.keyClick(window, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
    assert wait_until(lambda: view.playhead == 20)

    # glisser le fanion dans la règle
    view.snap = False
    vp = view.viewport()
    x0 = int(view.frame_to_x(20))
    assert view.marker_at(QPoint(x0, 20)) is not None
    drag(vp, QPoint(x0, 20), QPoint(int(view.frame_to_x(35)), 20))
    assert editor.project.markers[0].frame == 35
    editor.controller.undo()
    assert editor.project.markers[0].frame == 20


class _FakeVoice:
    """Enregistreur de test : un vrai fichier WAV, sans micro."""

    def __init__(self, device, target):
        self.target, self.error, self.started = target, "", 0.0
        self.running = False

    def start(self):
        import subprocess
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=300:duration=2", "-ac", "1", "-ar", "48000",
                        str(self.target)], check=True)
        self.running, self.started = True, time.monotonic()

    @property
    def elapsed(self):
        return time.monotonic() - self.started

    def captured(self):
        return 0.2

    def stop(self):
        self.running = False
        return True


@needs_ffmpeg
def test_voice_over_recording(window, media_dir, monkeypatch):
    import montar.ui.dialogs.voice_over as vo

    monkeypatch.setattr(vo, "VoiceRecorder", _FakeVoice)
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    assert wait_until(lambda: editor.player.length == 50)
    editor.player.seek(10)
    assert wait_until(lambda: editor.timeline.view.playhead == 10)
    dialog = editor.open_voice_over(countdown=0)
    dialog.record_button.click()
    assert wait_until(lambda: dialog.recording and editor.player.playing)
    dialog.record_button.click()  # Arrêter
    assert wait_until(lambda: any(c.track_id != editor.project.clips[0].track_id
                                  for c in editor.project.clips))
    voice = editor.project.clips[-1]
    track = editor.controller.timeline.track(voice.track_id)
    assert track.name == "Voix off"
    assert (voice.start, voice.source_in, voice.duration) == (10, 5, 45)
    assert not editor.player.playing
    assert Path(editor.project.find_media(voice.media_id).path).parent == editor.project.media_dir


# --- J5-F : types de modules ---------------------------------------------------------------------


@needs_ffmpeg
def test_module_types_in_editor(window, media_dir):
    from montar.ui.dialogs.export import ExportDialog

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)

    # effet audio : appliqué par « Appliquer un effet ou un module… », réglé dans Effets
    from montar.ui.editor.apply import actions_for
    action = next(a for a in actions_for(clip, True, editor.modules, True)
                  if a.key == "essentiels.egaliseur")
    editor.apply_action(action, clip.id)
    clip = editor.project.clips[0]
    editor.show_side("effects")
    panel = editor.effects_panel
    control = next(c for e, c, audio in panel._module_controls
                   if audio and e.id == "essentiels.egaliseur" and c.param.key == "graves")
    assert control.widget.isEnabled()
    control.widget.slider.setValue(1000)
    assert abs(clip.modules["essentiels.egaliseur"]["graves"] - 12) < 0.01
    assert editor.modules.hook(clip, editor.project.media[0]).audio_filters

    # fenêtre « Appliquer… » : les effets audio y figurent
    kinds = {a.kind for a in actions_for(clip, True, editor.modules, True)}
    assert "audio_effect" in kinds

    # transitions des modules dans le panneau
    assert editor.transitions_panel._module_grid.count() == 3

    # générateur : image créée dans medias/ puis importée
    _m, gen = next((m, g) for m, g in editor.module_manager.generators()
                   if g.id == "essentiels.fond")
    path = editor.generate("essentiels", gen, {"couleur": "#123456"})
    assert path.parent == editor.project.media_dir
    assert wait_until(lambda: len(editor.project.media) == 2)
    assert editor.project.media[1].kind == "image"

    # format d'export d'un module
    dialog = ExportDialog(editor.project, 50, None, Path("/tmp"), parent=editor,
                          extra_formats=[f for _m, f in editor.module_manager.export_formats()])
    dialog.video_formats.buttons["essentiels.mkv"].click()
    assert dialog.target().suffix == ".mkv" and dialog.settings().format == "essentiels.mkv"
    assert "MKV" in dialog.summary_output.text()
    dialog.close()


# --- J5-G : interface en anglais -----------------------------------------------------------------


def test_english_interface(app, isolated_home, monkeypatch):
    from montar import i18n
    from montar.ui.main_window import MainWindow

    for name in ("warning", "information"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))
    i18n.set_language("en")
    try:
        w = MainWindow(Settings(language="en", tour_done=True),
                       isolated_home / ".config/montar/settings.json")
        w.show()
        editor = w.create_project(NewProjectParams("Movie", "16:9", "720p", 25))
        assert editor.export_button.text() == "Export"
        assert [t.name for t in editor.project.tracks] == ["Video", "Music"]
        assert editor.preview.zoom_button.text() == "Fit"
        w.show_home()
        w.close()
        w.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    finally:
        i18n.set_language("fr")


def test_language_preference(window):
    prefs = window.preferences
    prefs.language.setCurrentIndex(prefs.language.findData("en"))
    assert window.settings.language == "en"



# --- J6 : panneau Modules et effets intégrés -------------------------------------------------


def test_graphics_panel(window):
    from PyQt6.QtGui import QImage

    editor = window.create_project(NewProjectParams("Graphiques", "16:9", "720p", 25))
    panel = editor.graphics_panel
    graphics = {g.id: g for g in panel.graphics()}
    assert len(graphics) >= 35 and "graphismes.wow" in graphics
    panel.search.setText("cœur")
    assert {g.id for _t, g in panel.tiles()} == {"graphismes.coeur", "graphismes.coeur_arc"}
    panel.search.clear()

    path = editor.insert_graphic("graphismes", graphics["graphismes.wow"])
    assert wait_until(lambda: len(editor.project.clips) == 1)
    im = QImage(str(path))
    assert im.hasAlphaChannel() and im.width() == round(720 * 0.45)
    assert im.pixelColor(0, 0).alpha() == 0  # fond transparent
    clip = editor.project.clips[0]
    assert clip.transform.scale < 1  # taille prévue, pas ajustée à la toile
    # même élément une seconde fois : le média est réutilisé, une autre piste au besoin
    editor.insert_graphic("graphismes", graphics["graphismes.wow"])
    assert len(editor.project.media) == 1 and len(editor.project.clips) == 2
    # arrière-plan plein cadre, sous les autres pistes
    editor.insert_graphic("graphismes", graphics["graphismes.coucher"])
    assert wait_until(lambda: len(editor.project.clips) == 3)
    background = editor.project.clips[-1]
    video = [t for t in editor.project.tracks if t.kind == "video"]
    assert background.track_id == video[-1].id
    im = QImage(editor.project.find_media(background.media_id).path)
    assert (im.width(), im.height()) == (1280, 720)


def test_extensions_install_folder_and_reload(window, tmp_path):
    from montar.plugins.devtools import new_module
    from montar.ui.home.extensions import provides

    card = window.preferences.extensions
    folder = new_module(tmp_path / "dev", kinds=["effet-video", "graphisme"])
    card.install_folder(str(folder), link=True)
    info = window.modules.modules["dev"]
    assert info.active and info.path.is_symlink()
    assert provides(info) == "Apporte : 1 effets vidéo, 1 graphismes"
    code = (folder / "__init__.py").read_text().replace('"Négatif"', '"Inversé"')
    (folder / "__init__.py").write_text(code)
    card.reload()
    assert window.modules.modules["dev"].loaded.effects[0].name == "Inversé"
    assert [a.text() for a in card.install_button.menu().actions()][1:] == [
        "Depuis un dossier…", "Lier un dossier (développement)…"]


# --- P2-1 -------------------------------------------------------------------------------------


@needs_ffmpeg
def test_freeze_frame_safe_zone_and_lock(window, media_dir):
    editor = imported_editor(window, media_dir, ["redblue.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    assert wait_until(lambda: editor.player.length == 50)
    editor.player.seek(30)
    assert wait_until(lambda: editor.timeline.view.playhead == 30)
    editor.controller.select(clip.id)
    editor.inspector.freeze_button.click()
    assert wait_until(lambda: len(editor.project.clips) == 3)
    still = editor.controller.selected_clip()
    media = editor.project.find_media(still.media_id)
    assert media.kind == "image" and (still.start, still.duration) == (30, 50)
    from PyQt6.QtGui import QImage
    image = QImage(media.path)
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert color.blue() > color.red()  # à 1,2 s la vidéo est bleue
    assert sorted(c.start for c in editor.project.clips) == [0, 30, 80]

    # lecture inversée depuis l'inspecteur
    editor.controller.select(editor.project.clips[0].id)
    editor.inspector.reverse_check.setChecked(True)
    assert editor.project.clips[0].reverse

    # zone de sécurité mémorisée
    editor.preview.safe_button.click()
    assert editor.preview.canvas.safe_zone and window.settings.safe_zone

    # verrou : clic sur le cadenas de l'en-tête, puis plus de modification possible
    view = editor.timeline.view
    row = next(r for r in view.rows() if r.track.id == still.track_id)
    lock = dict(view._header_buttons(row))["lock"]
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=lock.center())
    assert editor.controller.timeline.track(still.track_id).locked
    count = len(editor.project.clips)
    editor.controller.select(still.id)
    editor.timeline.delete()
    assert len(editor.project.clips) == count


# --- P2-2 -------------------------------------------------------------------------------------


@needs_ffmpeg
def test_export_frame_range_accent_and_trash_days(window, media_dir, tmp_path):
    from PyQt6.QtGui import QImage

    from montar.ui.dialogs.export import ExportDialog
    from montar.ui.theme import theme

    editor = imported_editor(window, media_dir, ["redblue.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    editor._notify_export = False
    dialog = ExportDialog(editor.project, 50, None, tmp_path, parent=editor,
                          selection=(10, 30), playhead=40)
    dialog.part.buttons["range"].click()
    s = dialog.settings()
    assert (s.range_start, s.range_end) == (10, 30)
    dialog.tabs.set_current("image")
    dialog._tab_changed("image")
    s = dialog.settings()
    assert s.format == "png" and s.range_start == 40 and dialog.target().suffix == ".png"
    dialog.close()
    assert editor.export_frame(s)
    image = QImage(s.path)
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert (image.width(), image.height()) == (s.width, s.height) and color.blue() > 200

    prefs = window.preferences
    prefs.accent_buttons["#3A8C86"].click()
    assert window.settings.accent == "#3A8C86" and theme().palette.forest == "#3A8C86"
    prefs.accent_buttons["#2F7A56"].click()
    prefs.trash_days.button("90").click()
    assert window.settings.trash_days == 90 and window.trash_page.days == 90


# --- P2-3 -------------------------------------------------------------------------------------


@needs_ffmpeg
def test_hover_preview_notifications_typewriter(window, media_dir, tmp_path):
    from montar.ui.thumbgrid import ROLE_PAYLOAD

    editor = imported_editor(window, media_dir, ["redblue.mp4"])
    grid = editor.media_panel.grid
    item = grid.media_items()[0]
    original = item.data(Qt.ItemDataRole.DecorationRole)
    rect = grid.visualItemRect(item)

    def hover(x):
        pos = QPointF(rect.left() + x, rect.center().y())
        QApplication.sendEvent(grid.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, pos, pos, Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))

    hover(2)
    assert wait_until(lambda: grid._strips.get(item.data(ROLE_PAYLOAD).path) is not None)
    hover(2)
    first = item.data(Qt.ItemDataRole.DecorationRole).toImage()
    hover(rect.width() - 2)
    last = item.data(Qt.ItemDataRole.DecorationRole).toImage()
    c1, c2 = (im.pixelColor(im.width() // 2, im.height() // 2) for im in (first, last))
    assert c1.red() > c1.blue() and c2.blue() > c2.red()  # début rouge, fin bleue
    grid.leaveEvent(QEvent(QEvent.Type.Leave))
    assert item.data(Qt.ItemDataRole.DecorationRole).cacheKey() == original.cacheKey()

    # notification d'export, cloche de l'en-tête
    editor.add_to_timeline(editor.project.media[0])
    editor._notify_export = False
    from montar.engine.export import ExportSettings
    before = window.notifications.unread
    assert editor.export_frame(ExportSettings(str(tmp_path / "i.png"), "png", "", 64, 36, 25,
                                              range_start=5, range_end=6))
    assert window.notifications.unread == before + 1
    assert editor.bell.text() == str(window.notifications.unread)
    assert "i.png" in [a.text() for a in editor.bell.build_menu().actions()][0]

    # machine à écrire proposée en animation d'entrée
    assert editor.inspector._anims["animation_in"].button("typewriter") is not None


def test_text_animation_settings(window):
    editor = window.create_project(NewProjectParams("Textes", "16:9", "720p", 25))
    editor.add_text("lower_third")
    clip = editor.project.clips[0]
    inspector = editor.inspector
    inspector.text_tabs.show_tab("animation")
    durations = inspector._anim_durations
    assert durations["animation_in"].isHidden()  # aucune animation : pas de durée
    inspector._anims["animation_in"].button("slide_left").click()
    assert clip.text.animation_in == "slide_left" and not durations["animation_in"].isHidden()
    durations["animation_in"].moved.emit(1.2)
    assert clip.text.animation_in_duration == 1.2
    inspector._anims["animation_in"].button("typewriter").click()
    assert not inspector.typing_speed.isHidden() and durations["animation_in"].isHidden()
    inspector.typing_speed.moved.emit(30)
    assert clip.text.typing_speed == 30
    inspector._anims["animation_out"].button("pop").click()
    assert clip.text.animation_out == "pop"
    # bandeau : opacité réglable
    inspector.text_tabs.show_tab("style")
    assert not inspector.background_opacity.isHidden()
    inspector.background_opacity.moved.emit(40)
    assert clip.text.background_opacity == pytest.approx(0.4)


# --- P2-4 : modèles ---------------------------------------------------------------------------


@needs_ffmpeg
def test_templates(window, media_dir, isolated_home):
    from montar.ui.home.templates import builtin_templates

    window.shell.show_page("templates")
    page = window.templates_page
    assert page.grid.count() == 3
    assert all(page.grid.item(i).data(Qt.ItemDataRole.DecorationRole) is not None
               for i in range(3))
    for template in builtin_templates():
        editor = window.use_template(template, f"Projet {template.key}")
        assert editor is not None and len(editor.project.clips) == 2
        tracks = {c.track_id for c in editor.project.clips}
        assert len(tracks) == 2  # deux textes simultanés, chacun sur sa piste
        assert editor.project.aspect == template.aspect
        assert wait_until(lambda e=editor: e.player.length > 0)
        window.show_home()

    # projet de l'utilisateur → modèle (avec ses médias) → nouveau projet
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    assert window.save_template("Mon modèle") is not None
    window.show_home()
    window.refresh_templates()
    assert page.grid.count() == 4
    from montar.ui.thumbgrid import ROLE_PAYLOAD
    mine = page.grid.item(3).data(ROLE_PAYLOAD)
    assert mine.name == "Mon modèle" and not mine.builtin
    editor = window.use_template(mine, "Depuis le modèle")
    media = editor.project.media[0]
    assert Path(media.path).exists() and Path(media.path).is_relative_to(
        editor.project.path.parent)
    window.show_home()
    window.delete_template(mine, confirm=False)
    assert page.grid.count() == 3


@needs_ffmpeg
def test_keyframes_from_inspector(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    inspector = editor.inspector
    x_row = inspector._animated[0]
    assert inspector.key_hint.isVisibleTo(inspector) and \
        not inspector.remove_key_button.isEnabled()

    editor.timeline.set_playhead(0)
    inspector.add_key_button.click()
    editor.timeline.set_playhead(40)
    x_row.moved.emit(50)  # clip animé : la valeur devient une clé à la tête de lecture
    clip = editor.project.clips[0]
    assert keyframes.key_frames(clip) == [0, 40]
    assert clip.transform.x == 0.0
    assert inspector.key_chips.count() == 2 and inspector.remove_key_button.isEnabled()

    editor.timeline.set_playhead(20)
    inspector.refresh_playhead()
    assert abs(x_row.getter(clip) - 25) < 1e-6 and not inspector.remove_key_button.isEnabled()
    rect = editor._selection_rect()
    assert rect is not None and rect.center().x() > editor.project.canvas_size[0] / 2

    seeks = []
    inspector.seekRequested.connect(seeks.append)
    inspector.key_chips.itemAt(1).widget().click()
    assert seeks == [clip.start + 40]

    editor.timeline.set_playhead(40)
    inspector.refresh_playhead()
    inspector.remove_key_button.click()
    assert keyframes.key_frames(editor.project.clips[0]) == [0]
    editor.controller.undo()
    assert keyframes.key_frames(editor.project.clips[0]) == [0, 40]


# --- P2-6 -------------------------------------------------------------------------------------


@needs_ffmpeg
def test_subtitles_panel_and_export(window, media_dir, tmp_path, monkeypatch):
    from PyQt6.QtGui import QImage

    from montar.engine.export import ExportSettings
    from montar.ui.dialogs.export import ExportDialog
    from montar.ui.editor.subtitles_panel import SubtitlesPanel

    editor = imported_editor(window, media_dir, ["redblue.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    editor._notify_export = False
    panel = editor.subtitles_panel
    assert editor.rail_buttons["subtitles"].isEnabled()
    editor.show_side("subtitles")
    assert panel.empty.isVisibleTo(panel) and not panel.editor.isEnabled()

    editor.timeline.set_playhead(10)
    panel.add_button.click()
    sub = editor.project.subtitles[0]
    assert (sub.start, sub.end) == (10, 10 + 3 * editor.project.fps)
    panel.editor.setPlainText("Bonjour")
    panel.editor.setPlainText("Bonjour à tous")
    assert editor.project.subtitles[0].text == "Bonjour à tous"
    assert editor.controller.history.undo_label() == "Texte du sous-titre"
    editor.timeline.set_playhead(40)
    panel.end_button.click()
    assert editor.project.subtitles[0].end == 40
    assert panel.list.count() == 1 and "Bonjour" in panel.list.item(0).text()

    # export SRT puis réimport (ajout)
    path = tmp_path / "s.srt"
    assert panel.export_file(path)
    assert "Bonjour à tous" in path.read_text(encoding="utf-8")
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.No)
    assert panel.import_file(path)
    assert len(editor.project.subtitles) == 2

    # incrustés : le bandeau sombre apparaît en bas de l'image exportée
    def frame(mode):
        s = ExportSettings(str(tmp_path / f"{mode}.png"), "png", "", 320, 180, 25,
                           range_start=20, range_end=21, subtitles=mode)
        assert editor.export_frame(s)
        image = QImage(s.path)
        return image.pixelColor(160, int(180 * 0.88)).name()
    burnt, plain = frame("burn"), frame("none")
    assert burnt != plain

    # dialogue d'export : choix proposé seulement s'il y a des sous-titres
    dialog = ExportDialog(editor.project, 50, None, tmp_path, parent=editor)
    assert dialog.subtitles_box.isVisibleTo(dialog)
    dialog.subtitles.buttons["file"].click()
    assert dialog.settings().subtitles == "file"
    dialog.close()
    video = dataclasses.replace(dialog.settings(), path=str(tmp_path / "v.mp4"))
    editor.start_export(video)
    editor._export_job.cancel()
    editor._export_job.wait(10)
    assert "Bonjour" in (tmp_path / "v.srt").read_text(encoding="utf-8")

    panel.list.setCurrentRow(0)
    panel.delete_button.click()
    assert len(editor.project.subtitles) == 1
    panel.size.moved.emit(60)
    panel.position.changed.emit("top")
    assert editor.project.subtitle_style.size == 60 and editor.project.subtitle_style.y < 0.5
    assert isinstance(panel, SubtitlesPanel)


# --- P2-7 -------------------------------------------------------------------------------------


@needs_ffmpeg
def test_custom_shortcuts(window, media_dir):
    from PyQt6.QtGui import QKeySequence

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    card = window.preferences.shortcuts
    card.edits["split"].setKeySequence(QKeySequence("X"))
    card._edited("split")
    assert window.settings.shortcuts == {"split": "X"}
    keys = {sc.key().toString() for sc in editor._shortcuts}
    assert "X" in keys and "S" not in keys
    card.set_key("marker", "X")
    assert card.conflict.isVisibleTo(card) and "X" in card.conflict.text()
    card.edits["marker"].clear()  # bouton d'effacement : raccourci désactivé
    assert window.settings.shortcuts["marker"] == ""
    assert not card.conflict.isVisibleTo(card)
    card.set_key("play", "P")
    assert "P" in {sc.key().toString() for sc in editor.preview._shortcuts}
    card.reset_all.click()
    assert window.settings.shortcuts == {}
    assert "S" in {sc.key().toString() for sc in editor._shortcuts}
    assert card.edits["split"].keySequence().toString() == "S"


@needs_ffmpeg
def test_proxy_used_by_preview(window, tmp_path):
    import subprocess

    from montar.media.proxies import existing_proxy

    folder = tmp_path / "uhd"
    folder.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=3840x2160:rate=25:duration=0.4", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(folder / "uhd.mp4")],
                   check=True)
    editor = imported_editor(window, folder, ["uhd.mp4"])
    media = editor.project.media[0]
    assert wait_until(lambda: editor.importer.pending_proxies == 0, 60)
    proxy = existing_proxy(editor._cache, media)
    assert proxy is not None
    loaded = []
    editor.player.load = loaded.append
    editor.add_to_timeline(media)
    assert wait_until(lambda: loaded)
    assert loaded[-1].tracks[0].clips[0].path == str(proxy)
    window.preferences.switches["proxies"].setChecked(False)  # désactivés : l'original
    assert wait_until(lambda: loaded[-1].tracks[0].clips[0].path == media.path)


# --- retours 1.2 ------------------------------------------------------------------------------


@needs_ffmpeg
def test_preview_drag_keeps_background_and_defers_render(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "photo.png"])
    red, photo = editor.project.media
    editor.add_to_timeline(red)
    track = editor.controller.edit("piste", lambda t: t.add_track("video")).id
    overlay = editor.controller.edit("image", lambda t: t.add_clip(photo, track, 0, 25))
    editor.controller.edit_clip("échelle", overlay.id, lambda c: setattr(c.transform, "scale", 0.4))
    editor.controller.select(overlay.id)
    frames = []
    editor.player.frameReady.connect(lambda img, f: frames.append(f))
    editor._reload_player()
    editor.player.seek(5)
    assert wait_until(lambda: 5 in frames and editor.preview.canvas.image is not None)
    canvas = editor.preview.canvas
    box = canvas._to_widget(canvas.selection)
    start = box.center().toPoint()
    loads = []
    real_load = editor.player.load
    editor.player.load = lambda spec: (loads.append(spec), real_load(spec))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    drag = canvas._drag
    assert drag is not None and drag.ghost is not None  # tout de suite (image affichée)
    # puis l'image exacte, rendue dans le fil du moteur (l'interface ne se fige pas)
    assert wait_until(lambda: drag.background is not None)
    # le fond est rendu sans l'image déplacée : la vidéo rouge au centre du cadre
    bg = drag.background
    color = bg.pixelColor(bg.width() // 2, bg.height() // 2)
    assert color.red() > 200 and color.green() < 60 and color.blue() < 60
    for dx in (20, 40, 60):
        point = QPointF(start.x() + dx, start.y())
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.Type.MouseMove, point, point, Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier))
    pump(400)
    assert editor.project.clips[1].transform.x > 0  # le projet suit (inspecteur à jour)
    assert not loads  # mais l'aperçu n'est pas reconstruit pendant le glisser
    x_row = editor.inspector._animated[0]
    assert x_row.getter(editor.project.clips[1]) == x_row._value  # curseur à jour
    assert editor.controller._live_pending and editor.controller.live
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(start.x() + 60, start.y()))
    assert not editor.controller.live and not editor.controller._live_pending
    assert wait_until(lambda: loads)
    editor.player.load = real_load


@needs_ffmpeg
def test_timeline_maximize_and_detach(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    panel = editor.timeline
    panel.maximize_button.click()
    assert editor._top.isHidden() and panel.maximize_button.isChecked()
    panel.maximize_button.click()
    assert not editor._top.isHidden()

    panel.maximize_button.click()  # détacher depuis l'état agrandi : l'aperçu revient
    panel.detach_button.click()
    win = editor._timeline_window
    assert win is not None and panel.window() is win and win.isVisible()
    assert not editor._top.isHidden() and editor._detached_hint.isVisibleTo(editor)
    # les raccourcis marchent aussi dans la fenêtre séparée
    hosts = {sc.parent() for sc in editor._shortcuts}
    assert win in hosts and editor in hosts
    split = [sc for sc in editor._shortcuts if sc.parent() is win
             and sc.key().toString() == "S"]
    editor.timeline.set_playhead(20)
    editor.controller.select(editor.project.clips[0].id)
    split[0].activated.emit()
    assert len(editor.project.clips) == 2
    assert any(sc.parent() is win and sc.key().toString() == "Space" for sc in editor._shortcuts)

    win.close()  # fermer la fenêtre remet la timeline en place
    pump(50)
    assert editor._timeline_window is None and panel.window() is window
    assert not panel.detach_button.isChecked() and not editor._detached_hint.isVisibleTo(editor)
    assert all(sc.parent() is editor for sc in editor._shortcuts)

    panel.detach_button.click()
    assert editor.close_project() is not None and editor._timeline_window is None


@needs_ffmpeg
def test_sound_settings_in_inspector(window, media_dir):
    editor = imported_editor(window, media_dir, ["son.wav", "clip.mp4"])
    song, video = editor.project.media
    clip = editor.add_to_timeline(song) or editor.project.clips[-1]
    editor.controller.select(clip.id)
    inspector = editor.inspector
    assert not inspector.advanced_sound.isVisibleTo(inspector)
    inspector.advanced_button.click()
    assert inspector.advanced_sound.isVisibleTo(inspector)
    rows = {r.findChild(QLabel).text(): r for r in inspector._sliders
            if r.findChild(QLabel) is not None}
    rows["Aigus"].moved.emit(6)
    rows["Coupe-haut"].moved.emit(20000)  # tout à droite : aucun filtre
    rows["Réduction de bruit"].moved.emit(50)
    duck = next(b for b, p in inspector._audio_checks if p == "duck")
    duck.click()
    clip = editor.project.clips[-1]
    assert clip.audio.treble == 6 and clip.audio.lowpass == 0 and clip.audio.denoise == 0.5
    assert clip.audio.duck and inspector.duck_row.isEnabled()
    editor.controller.undo()
    assert not editor.project.clips[-1].audio.duck

    # piste de voix : la voix off en crée une, le menu de piste permet d'en marquer une
    track = editor.controller.timeline.track(clip.track_id)
    assert not track.voice
    editor.controller.edit("voix", lambda t: setattr(t.track(track.id), "voice", True))
    assert editor.controller.timeline.track(track.id).voice


@needs_ffmpeg
def test_brand_kit_in_editor(window, media_dir, tmp_path):
    from PyQt6.QtGui import QColor, QImage

    logo = tmp_path / "logo.png"
    image = QImage(200, 100, QImage.Format.Format_ARGB32)
    image.fill(QColor("#FF8800"))
    image.save(str(logo))
    page = window.brand_page
    assert page.add_logo(logo) and page.add_color("#123456")
    assert window.shell is not None and page.logos.count() == 1

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    panel = editor.graphics_panel
    assert panel._brand.isVisibleTo(panel) and len(panel._logo_tiles) == 1
    assert "#123456" in editor.inspector.text_color._buttons
    panel._logo_tiles[0][0].click()
    assert wait_until(lambda: any(m.name.startswith("Logo") for m in editor.project.media))
    clip = editor.project.clips[-1]
    w, _h = editor.project.canvas_size
    assert clip.transform.x > 0.25 and clip.transform.y < -0.25  # en haut à droite
    rect = editor._selection_rect() if editor.controller.selected == clip.id else None
    assert rect is None or abs(rect.width() - 0.18 * w) < 2

    page.remove_color("#123456")  # le kit change : l'éditeur suit
    assert "#123456" not in editor.inspector.text_color._buttons


@needs_ffmpeg
def test_auto_subtitles_tool(window, media_dir, monkeypatch):
    import sys

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    module_id, tool = next((m, t) for m, t in editor.modules.tools_for(clip)
                           if t.id == "transcription.sous_titres")
    package = sys.modules[type(tool).__module__]  # module chargé par montar
    core = package.core

    class Fake(core.Backend):
        name = "faux"

        def available(self):
            return True

        def transcribe(self, wav, model, language, progress, cancelled):
            return [core.Segment(0.1, 0.9, "Bonjour tout le monde")]

    monkeypatch.setattr(core, "BACKENDS", [Fake()])
    monkeypatch.setattr(package, "_ask", lambda parent: ("base", "fr", True))
    editor.subtitles_panel.auto_button.click()  # aucun clip sélectionné : le premier parlant
    assert wait_until(lambda: editor.project.subtitles, 30)
    sub = editor.project.subtitles[0]
    assert sub.text == "Bonjour tout le monde" and sub.start == 2
    assert editor.project.subtitles_shown
    editor.controller.undo()
    assert not editor.project.subtitles


def test_module_catalogue_card(window, monkeypatch, tmp_path):
    from pathlib import Path

    from montar.core import catalog

    root = Path(__file__).resolve().parent.parent / "catalogue"
    calls = []

    def fake_read(url, limit, timeout):
        calls.append(url)
        if url.endswith("index.json"):
            return (root / "index.json").read_bytes()
        return (root / "modules" / url.rsplit("/", 1)[1]).read_bytes()

    monkeypatch.setattr(catalog, "_read", fake_read)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    card = window.preferences.catalog
    assert not window.settings.catalog_enabled and not calls  # rien sans accord
    card.enabled.setChecked(True)
    assert window.settings.catalog_enabled
    assert wait_until(lambda: card.rows())
    row = card.rows()[0]
    assert row.entry.id == "exemple.negatif" and row.action.isEnabled()
    row.action.click()
    assert wait_until(lambda: "exemple.negatif" in window.modules.modules)
    assert wait_until(lambda: not card.rows()[0].action.isEnabled())  # « Installé »
    card.enabled.setChecked(False)
    assert not card.rows()


@needs_ffmpeg
def test_grading_panel_and_scopes(window, media_dir, tmp_path):
    from montar.ui.editor.grading import spline
    from montar.ui.editor.scopes import SCOPES

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    inspector = editor.inspector
    wheel, level = inspector._wheels["gain"]
    for x in (0.2, 0.4, 0.6):  # glisser la roue : une seule étape d'annulation
        wheel.moved.emit(x, 0.0)
    level.setValue(30)
    inspector.curves.changed.emit("master", [[0, 0], [0.5, 0.65], [1, 1]])
    clip = editor.project.clips[0]
    assert clip.grade.gain == [0.6, 0.0] and clip.grade.gain_level == 0.3
    assert clip.grade.curves["master"][1] == [0.5, 0.65]
    cube = tmp_path / "look.cube"
    cube.write_text("LUT_3D_SIZE 2\n" + "0.5 0.5 0.5\n" * 8)
    assert inspector.set_lut(cube)
    clip = editor.project.clips[0]
    assert clip.grade.lut == "medias/look.cube" and inspector.lut_label.text() == "look"
    assert (editor.project.media_dir / "look.cube").exists()
    editor.controller.undo()  # la LUT
    editor.controller.undo()  # la courbe
    assert "master" not in editor.project.clips[0].grade.curves

    curve = spline([[0, 0], [0.5, 0.8], [1, 1]])
    assert curve[0] == (0.0, 0.0) and abs(dict(curve)[0.5] - 0.8) < 1e-6

    frames = []
    editor.player.frameReady.connect(lambda img, f: frames.append(f))
    editor._reload_player()
    editor.player.seek(5)
    assert wait_until(lambda: 5 in frames and editor.preview.canvas.image is not None)
    scopes = editor.open_scopes()
    pytest.importorskip("numpy")
    for key, _t in SCOPES:
        scopes.kind.set_current(key)
        scopes.update_frame(editor.preview.canvas.image)
        assert scopes.view.pixmap() is not None and not scopes.view.pixmap().isNull()
    scopes.close()


@needs_ffmpeg
def test_track_tool_attaches_follower(window, tmp_path, monkeypatch):
    import subprocess
    import sys

    pytest.importorskip("numpy")
    folder = tmp_path / "media"
    folder.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=480x270:rate=25:duration=2", "-f", "lavfi", "-i",
                    "color=c=white:size=40x40", "-filter_complex",
                    "[0][1]overlay=x='40+160*t':y=100:shortest=1", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(folder / "carre.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:size=64x64",
                    "-frames:v", "1", str(folder / "logo.png")], check=True)
    editor = imported_editor(window, folder, ["carre.mp4", "logo.png"])
    video_media, logo_media = editor.project.media
    editor.add_to_timeline(video_media)
    track = editor.controller.edit("piste", lambda t: t.add_track("video")).id
    logo = editor.controller.edit("logo", lambda t: t.add_clip(logo_media, track, 0, 50))
    video = next(c for c in editor.project.clips if c.media_id == video_media.id)
    module_id, tool = next((m, t) for m, t in editor.modules.tools_for(video)
                           if t.id == "suivi.suivre")
    package = sys.modules[type(tool).__module__]

    class FakeDialog:
        DialogCode = type("Code", (), {"Accepted": 1})

        def __init__(self, parent, image, followers):
            assert not image.isNull() and followers[0][0] == logo.id

        def exec(self):
            return 1

        def choice(self):
            return {"rect": (40 / 480, 100 / 270, 40 / 480, 40 / 270), "mode": "follow",
                    "target": logo.id, "block": 16}

    fake = type(sys)("dialog")
    fake.TrackDialog = FakeDialog
    monkeypatch.setitem(sys.modules, f"{package.__name__}.dialog", fake)
    editor.timeline.set_playhead(0)
    editor.modules.run_tool(module_id, tool, video)
    assert wait_until(lambda: editor.project.clips[-1].keyframes.get("x"), 60)
    keys = next(c for c in editor.project.clips if c.id == logo.id).keyframes
    xs = [v for _f, v in keys["x"]]
    assert xs[-1] - xs[0] > 0.2  # le logo part vers la droite avec le carré


@needs_ffmpeg
def test_wheel_scrolls_inspector_instead_of_sliders(window, media_dir):
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QScrollArea

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    editor.controller.select(editor.project.clips[0].id)
    window.resize(1400, 700)  # inspecteur plus haut que l'écran : il défile
    pump(100)
    inspector = editor.inspector
    scroll = inspector.findChild(QScrollArea).verticalScrollBar()
    row = inspector._animated[2]  # échelle
    slider = row.slider
    before = slider.value()

    def wheel(widget):
        pos = QPointF(widget.width() / 2, widget.height() / 2)
        event = QWheelEvent(pos, widget.mapToGlobal(pos), QPoint(0, 0), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(widget, event)

    wheel(slider)
    assert slider.value() == before  # le réglage n'a pas bougé…
    assert scroll.value() > 0  # … le panneau a défilé
    assert editor.project.clips[0].transform.scale == 1.0
    slider.setFocus()  # même après un clic, la molette fait défiler le panneau
    top = scroll.value()
    wheel(slider)
    assert slider.value() == before and scroll.value() > top
    zoom = editor.timeline.zoom_slider  # hors panneau défilant : molette inchangée
    z = zoom.value()
    wheel(zoom)
    assert zoom.value() != z


# --- finition pro ----------------------------------------------------------------

def _finition_editor(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4", "red.mp4", "son.wav"])
    for media in editor.project.media:
        editor.add_to_timeline(media)
    return editor


@needs_ffmpeg
def test_finition_dialog_preview_analysis_and_presets(window, media_dir):
    from montar.ui.editor.finition import FinitionDialog

    editor = _finition_editor(window, media_dir)
    dialog = FinitionDialog(editor.project, editor._finition_spec, editor._engine_factory, 10)
    dialog.show()
    assert wait_until(lambda: dialog.compare.after is not None)
    first = dialog.compare.after.copy()
    dialog.look_buttons["bw"].click()  # noir et blanc
    assert dialog.mastering.video.look == "bw"
    dialog.look_amount.moved.emit(1.0)
    assert wait_until(lambda: dialog.compare.after != first)
    image = dialog.compare.after
    pixel = image.pixelColor(image.width() // 2, image.height() // 2)
    assert abs(pixel.red() - pixel.green()) <= 6 and abs(pixel.green() - pixel.blue()) <= 6
    assert all(view.pixmap() is not None and not view.pixmap().isNull()
               for view in dialog.scopes.values())
    dialog.compare_mode.button("side").click()
    dialog.zebras.click()
    pump(50)

    dialog._start_analysis()
    dialog.wait_analysis()
    a = dialog.analysis
    assert a is not None and a.loudness is not None and len(a.shots) == 2
    assert a.spectrum and dialog.shots.shots and dialog.tile_lufs.value.text() != "—"
    assert set(dialog.mastering.video.matches) == {s.key for s in a.shots}
    other = next(s.key for s in a.shots if s.key != a.reference)
    dialog.shots.picked.emit(other)  # nouvelle référence
    assert dialog.mastering.video.match_reference == other
    assert dialog.mastering.video.matches[other] == [1.0, 1.0, 1.0, 0.0, 0.0, 0.0]

    dialog.tabs.button("sound").click()
    dialog.destinations["tv"].click()
    assert (dialog.mastering.audio.lufs, dialog.mastering.audio.destination) == (-23.0, "tv")
    dialog.lufs.setValue(-18)
    assert dialog.mastering.audio.destination == "custom"
    dialog.eq.changed.emit([3.0, 0.0, 0.0, 0.0, -2.0])
    assert dialog.mastering.audio.tone == "custom"
    dialog.layout_choice.button("surround").click()
    assert dialog.mastering.audio.layout == "surround"
    index = dialog.preset.findData("builtin:podcast")
    dialog.preset.setCurrentIndex(index)
    dialog.preset.activated.emit(index)
    m = dialog.mastering
    assert m.preset == "podcast" and m.audio.lufs == -16.0 and m.video.match_reference == other

    cm.save_user_preset("Ma chaîne", m)  # préréglage de l'utilisateur, relu
    assert cm.user_presets()["Ma chaîne"].audio.lufs == -16.0
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted


@needs_ffmpeg
def test_editor_finition_undo_preview_and_export(window, media_dir, monkeypatch):
    from montar.ui.dialogs.export import ExportDialog
    from montar.ui.dialogs.master_report import MasterReportDialog
    from montar.ui.editor.finition import FinitionDialog

    editor = _finition_editor(window, media_dir)
    project = editor.project

    def accept(self):  # la fenêtre choisit un préréglage et valide
        self.mastering = cm.preset("social", self.mastering)
        self.mastering.preview = True
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(FinitionDialog, "exec", accept)
    editor.finition_button.click()
    assert project.mastering.enabled and project.mastering.preset == "social"
    editor.controller.undo()
    assert not project.mastering.enabled
    editor.controller.redo()
    assert project.mastering.enabled

    # dialogue d'export : bloc Finition pro
    dialog = ExportDialog(project, 50, None, project.path.parent / "exports",
                          set_mastering=editor.set_mastering)
    assert dialog.finition_switch.isChecked()
    assert "Teal" in dialog.finition_video.text() and "LUFS" in dialog.finition_audio.text()
    dialog.finition_switch.click()
    assert not project.mastering.enabled and dialog.summary_finition.text() == "Désactivée"
    dialog.finition_switch.click()
    index = dialog.finition_preset.findData("builtin:tv")
    dialog.finition_preset.setCurrentIndex(index)
    dialog.finition_preset.activated.emit(index)
    assert project.mastering.audio.destination == "tv" and project.mastering.enabled

    # export avec finition : rapport à côté de la vidéo, corrections des plans gardées
    project.mastering.audio.layout = "stems"
    project.mastering.video.match_shots = True
    monkeypatch.setattr(ExportDialog, "exec", lambda self: ExportDialog.DialogCode.Accepted)
    shown = []
    monkeypatch.setattr(MasterReportDialog, "exec", lambda self: shown.append(self) or 0)
    results = []
    editor.exportFinished.connect(results.append)
    editor.open_export()
    assert wait_until(lambda: "—" in editor.busy.title.text(), 20)
    assert wait_until(lambda: results, 180)
    assert results == [""]
    target = project.path.parent / "exports" / "Montage.mp4"
    report = target.with_suffix(".rapport.txt")
    assert target.exists() and report.exists()
    assert "Télévision" in report.read_text(encoding="utf-8")
    assert (target.parent / "Montage - Dialogues.wav").exists()
    assert (target.parent / "Montage - Musique et effets.wav").exists()
    assert shown and shown[0].rows and all(r.ok for r in shown[0].rows), \
        report.read_text(encoding="utf-8")
    assert editor._master_analysis is not None and project.mastering.video.matches


def _rain_module(folder: Path, version: str, extra_param: bool) -> Path:
    """Module « pluie » minimal (effet vidéo) ; la 2e version ajoute un réglage."""
    folder.mkdir(parents=True)
    (folder / "module.json").write_text(json.dumps({
        "id": "test.pluie", "name": "Pluie", "version": version, "api_version": "1.0"}))
    params = 'Param.float("force", "Force", 0, 1, default=0.5)'
    if extra_param:
        params += ', Param.float("vent", "Vent", 0, 1, default=0.2)'
    (folder / "__init__.py").write_text(
        "from montar.api import Param, VideoEffect\n\n\n"
        "class Pluie(VideoEffect):\n"
        "    id = 'test.pluie.effet'\n"
        "    name = 'Pluie'\n"
        f"    params = [{params}]\n\n"
        "    def filters(self, values):\n"
        "        return [('brightness', {'level': 1.0})]\n\n\n"
        "def register(api):\n"
        "    api.add_video_effect(Pluie)\n")
    return folder


def test_reinstall_module_new_version(window, media_dir, tmp_path, monkeypatch):
    """Installer une nouvelle version d'un module déjà installé, alors que son effet est
    appliqué, puis après la fermeture du projet."""

    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    card = window.preferences.extensions
    card.install_folder(str(_rain_module(tmp_path / "v1", "1.0.0", False)))
    assert window.modules.modules["test.pluie"].version == "1.0.0"
    listeners = len(window.modules.listeners)

    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.edit("pluie", lambda t: t.clip(clip.id).modules.update(
        {"test.pluie.effet": {"force": 0.8}}))
    editor.controller.select(clip.id)
    window.shell.show_page("modules")  # page « Modules » de l'accueil
    card.install_folder(str(_rain_module(tmp_path / "v2", "1.1.0", True)))
    assert window.modules.modules["test.pluie"].version == "1.1.0"
    assert not window.modules.modules["test.pluie"].error
    pump(200)

    window.show_home()  # l'éditeur et ses fenêtres disparaissent
    pump(200)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert len(window.modules.listeners) == listeners  # plus de liste détruite abonnée
    card.install_folder(str(_rain_module(tmp_path / "v3", "1.2.0", True)))
    assert window.modules.modules["test.pluie"].version == "1.2.0"
    pump(200)


def test_side_panels_are_resizable(window):
    """Volet de gauche et inspecteur : largeurs réglables, retenues pour le projet suivant."""
    editor = window.create_project(NewProjectParams("Volets", "16:9", "720p", 25))
    window.resize(1500, 900)
    pump(100)
    assert editor.side.minimumWidth() < 320 and editor.inspector.minimumWidth() <= 300
    editor.panes.setSizes([420, 600, 480])
    editor.panesResized.emit(*editor.panes.sizes()[::2])
    assert window.settings.side_width == editor.panes.sizes()[0] >= 400
    assert window.settings.inspector_width == editor.panes.sizes()[2]
    other = window.create_project(NewProjectParams("Volets 2", "16:9", "720p", 25))
    pump(100)
    assert abs(other.panes.sizes()[0] - window.settings.side_width) <= 2


def test_inspector_slider_gesture_does_not_rebuild(window, media_dir, monkeypatch):
    """Glisser un curseur (rotation) : l'aperçu suit, l'inspecteur n'est pas reconstruit à
    chaque mouvement (saccades) ; une seule mise à jour complète au lâcher."""
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    inspector = editor.inspector
    rotation = next(r for r in inspector._animated if "Rotation" in r.findChild(QLabel).text())
    rebuilt, reloads = [], []
    monkeypatch.setattr(inspector, "show_clip", lambda *a, **k: rebuilt.append(1))
    original = editor.player.load
    monkeypatch.setattr(editor.player, "load", lambda spec: (reloads.append(1), original(spec)))
    rotation.pressed.emit()
    for _step in range(10):
        rotation.slider.setValue(rotation.slider.value() + 40)
        pump(40)
    assert not rebuilt and reloads  # l'aperçu suit le geste
    assert editor.project.clips[0].transform.rotation != 0
    rotation.released.emit()
    pump(50)
    assert len(rebuilt) == 1
    assert editor.controller.history.undo_label()


def test_slider_value_can_be_typed(app):
    from montar.ui.editor.controls import SliderRow, number_in

    assert number_in("100 %") == 100 and number_in("−12,5") == -12.5 and number_in("×1.5") == 1.5
    row = SliderRow("Échelle", 10, 400, lambda v: f"{v:.0f} %")
    got = []
    row.moved.connect(got.append)
    row.set_value(100)
    row.value_label.setText("137,5")
    row.value_label.editingFinished.emit()
    assert got == [137.5] and row.value() == 137.5 and row.value_label.text() == "138 %"
    row.value_label.setText("9999")  # borné
    row.value_label.editingFinished.emit()
    assert got[-1] == 400
    row.value_label.setText("abc")  # ignoré
    row.value_label.editingFinished.emit()
    assert len(got) == 2 and row.value_label.text() == "400 %"
    # affichage converti : 0,25 affiché « 25 % »
    pct = SliderRow("Opacité", 0, 1, lambda v: f"{v * 100:.0f} %")
    pct.value_label.setText("25")
    pct.value_label.editingFinished.emit()
    assert abs(pct.value() - 0.25) < 1e-9


def test_rotate_buttons(window, media_dir):
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip_id = editor.project.clips[0].id
    editor.controller.select(clip_id)
    buttons = {b.toolTip(): b for b in editor.inspector.findChildren(QPushButton)}
    buttons["Pivoter de 90° vers la gauche"].click()
    pump(50)
    assert editor.controller.timeline.clip(clip_id).transform.rotation == -90
    buttons["Pivoter de 90° vers la droite"].click()
    buttons["Pivoter de 90° vers la droite"].click()
    pump(50)
    assert editor.controller.timeline.clip(clip_id).transform.rotation == 90
    buttons["Réinitialiser la transformation"].click()
    assert editor.controller.timeline.clip(clip_id).transform.rotation == 0


def test_modules_managed_from_home(window):
    """Les modules se gèrent depuis la page « Modules » de l'accueil, plus depuis l'éditeur."""
    window.shell.show_page("modules")
    assert window.shell.pages.currentWidget() is window.preferences.modules_page
    assert window.preferences.extensions.isVisibleTo(window.preferences.modules_page)
    editor = window.create_project(NewProjectParams("Sans modules", "16:9", "720p", 25))
    assert "modules" not in editor.rail_buttons


def test_occitan_interface(app, isolated_home, monkeypatch):
    """Occitan : catalogue en cours ; ce qui n'est pas traduit reste en français."""
    from montar import i18n
    from montar.ui.main_window import MainWindow

    for name in ("warning", "information"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))
    assert i18n.LANGUAGES["oc"] == "Occitan"
    i18n.set_language("oc")
    try:
        w = MainWindow(Settings(language="oc", tour_done=True),
                       isolated_home / ".config/montar/settings.json")
        w.show()
        editor = w.create_project(NewProjectParams("Filme", "16:9", "720p", 25))
        assert editor.export_button.text() == "Exportar"
        assert i18n._("Cette phrase n'existe pas") == "Cette phrase n'existe pas"
        w.show_home()
        w.close()
        w.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    finally:
        i18n.set_language("fr")


def test_text_presets_render_inside_canvas(app):
    from montar.ui.text_render import PRESETS, _layout, preset_style, render, text_bounds

    assert len(PRESETS) >= 28
    for key in PRESETS:
        style = preset_style(key)
        bounds = text_bounds(style, 1920, 1080)
        assert 0 <= bounds.left() and bounds.right() <= 1920, key
        assert 0 <= bounds.top() and bounds.bottom() <= 1080, key
        assert not render(style, 320, 180).isNull()
    # nom puis fonction : la seconde ligne, plus petite, est sous la première
    lines, _block, _box, _h = _layout(preset_style("lower_third_2"), 1920, 1080)
    first, second = lines
    assert second.top >= first.top + first.metrics.height() * 0.95
    assert second.metrics.height() < first.metrics.height()



@needs_ffmpeg
def test_elements_panel_accordion_and_animated_effect(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    panel = editor.elements_panel
    editor.show_side("elements")
    assert editor.side.currentWidget() is panel
    # replié : deux exemples par catégorie ; « Tout voir » déplie (une seule à la fois)
    animated = panel._sections["animated"]
    assert sum(not t.isHidden() for t, _w in animated.tiles) == 2
    animated.more.click()
    assert all(not t.isHidden() for t, _w in animated.tiles)
    panel._sections["filters"].more.click()
    assert sum(not t.isHidden() for t, _w in animated.tiles) == 2
    assert not panel.amount.isHidden()  # réglage d'intensité des filtres déplié
    # l'ancien accès aux filtres ouvre Éléments, catégorie Filtres dépliée
    editor.show_side("filters")
    assert panel.expanded == "filters" and editor.side.currentWidget() is panel

    # effet animé : vidéo transparente placée au-dessus du clip rouge
    path = editor.insert_animated("pinceau")
    assert wait_until(lambda: len(editor.project.clips) == 2, 60)
    assert path.exists() and path.suffix == ".mov"
    effect = editor.project.clips[-1]
    assert effect.start == 0 and effect.duration == round(2.5 * 25)
    editor.timeline.set_playhead(30)
    from PyQt6.QtGui import QImage

    from montar.engine import get_engine

    source = get_engine().build(editor._still_spec(editor.project))
    data = source.render(30, 320, 180)
    source.close()
    image = QImage(data, 320, 180, 320 * 4, QImage.Format.Format_RGBA8888)
    corner = image.pixelColor(image.width() // 20, image.height() // 20)
    middle = image.pixelColor(image.width() // 2, image.height() // 2)
    assert corner.red() > 200 and corner.green() < 60  # le rouge se voit autour
    assert middle.green() > 150  # coup de pinceau jaune au milieu
    # même effet une seconde fois : le fichier déjà préparé est réutilisé
    editor.insert_animated("pinceau")
    assert len([m for m in editor.project.media if m.path == str(path)]) == 1


@needs_ffmpeg
def test_recorder_dialog_and_processed_webcam(window, media_dir, monkeypatch, tmp_path):
    pytest.importorskip("numpy")
    import shutil as _shutil

    import montar.ui.dialogs.recorder as dialog_module
    from montar.media import recorder as recorder_module

    monkeypatch.setattr(dialog_module, "webcams", lambda: ["/dev/video0"])
    monkeypatch.setattr(dialog_module, "microphones", lambda: [("usb", "Micro USB")])
    dialog = dialog_module.RecorderDialog()
    assert dialog.webcam_box.isHidden()  # pas de webcam : pas de réglages
    dialog.webcam.setCurrentIndex(1)
    dialog.mic_device.setCurrentIndex(1)
    dialog.place.setCurrentIndex(dialog.place.findData("split_left"))
    dialog.cam_size.setValue(40)
    dialog.background.set_current("remove")
    dialog._webcam_changed()
    assert not dialog.webcam_box.isHidden() and dialog.shape.isHidden()  # partagé : pas rond
    options = dialog.options()
    assert (options.microphone_device, options.webcam_position, options.webcam_size,
            options.webcam_background) == ("usb", "split_left", 0.4, "remove")
    assert options.processed and dialog.preview.options.webcam_position == "split_left"
    dialog.test_button.setChecked(True)  # test du micro (sans micro ici : pas de plantage)
    pump(300)
    dialog.done(QDialog.DialogCode.Accepted)
    assert dialog._meter is None and dialog_module.RecorderDialog.last == options
    again = dialog_module.RecorderDialog()  # réglages repris au prochain enregistrement
    assert again.place.currentData() == "split_left" and again.cam_size.value() == 40
    dialog_module.RecorderDialog.last = None

    # enregistrement « fond effacé » : écran et webcam à part, puis assemblage
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    target = editor.project.media_dir / "Enregistrement webcam.mp4"

    def fake_command(self):
        # vraies chaînes de montar (horloge commune, détourage en direct), sources simulées
        wall = recorder_module.WALLCLOCK
        cmd = [_shutil.which("ffmpeg"), "-v", "error", "-y", "-copyts",
               *wall, "-f", "lavfi", "-i", "testsrc=s=320x180:r=25,realtime",
               *wall, "-f", "lavfi", "-i", "sine=r=48000,arealtime"]
        return recorder_module._encode(cmd, self.options, [1], str(self.target), "", self.t0)

    def fake_camera(self, live_masks=False):
        return recorder_module.camera_command(
            self.options, str(self.target), self.origin, live_masks,
            source=["-f", "lavfi", "-i", "testsrc2=s=320x240:r=25,realtime"])

    monkeypatch.setattr(recorder_module.Recorder, "_command", fake_command)
    monkeypatch.setattr(recorder_module.Recorder, "_camera_command", fake_camera)
    results = []
    editor.recordingFinished.connect(results.append)
    editor.start_recording(dataclasses.replace(options, fps=25), target, countdown=1)
    recorder = editor._recorder
    assert wait_until(lambda: recorder.started, 15)  # webcam prête, enregistrement lancé
    pump(1500)
    assert editor._recorder is recorder, recorder.error  # ffmpeg ne s'est pas arrêté seul
    editor.stop_recording()
    assert recorder.masks_ready, recorder.mask_problem  # détourage fait en enregistrant
    assert recorder.webcam["layout"]["position"] == "split_left"
    assert editor._recording_job and editor.busy.isVisible()
    assert wait_until(lambda: results, 120)
    assert results == [str(target)] and target.exists()
    assert wait_until(lambda: any(m.path == str(target) for m in editor.project.media))
    # deux médias liés : l'écran (dans le panneau Médias) et sa webcam transparente
    screen = next(m for m in editor.project.media if m.path == str(target))
    camera = editor.project.webcam_of(screen)
    assert camera is not None and camera.role == "webcam"
    assert camera not in editor.project.visible_media()
    # la webcam dure autant que l'écran (elle garde en plus le compte à rebours, que son
    # début utile saute)
    assert camera.duration - screen.webcam["webcam_in"] == pytest.approx(
        screen.duration - screen.webcam["screen_in"], abs=0.5)
    assert not list(target.parent.glob("*.webcam-brut.mkv"))
    assert not list(target.parent.glob("*.masques.mkv"))
    # dans la timeline : écran et webcam côte à côte, liés ; la webcam se retire sur une
    # partie et la sélection d'un clip prend l'autre avec lui
    editor.add_to_timeline(screen)
    assert wait_until(lambda: any(c.media_id == camera.id for c in editor.project.clips))
    clips = [c for c in editor.project.clips if c.media_id in (screen.id, camera.id)]
    assert len(clips) == 2 and clips[0].group == clips[1].group
    editor.controller.select(clips[0].id)
    assert set(editor.controller.selection) == {c.id for c in clips}
    end = min(c.end for c in clips)
    editor.controller.edit("webcam", lambda t: t.remove_webcam(clips[0].id, 0, end // 2))
    assert [c for c in editor.project.clips if c.media_id == camera.id][0].start == end // 2
    editor.timeline.view.viewport().repaint()


@needs_ffmpeg
def test_pattern_transition_is_drawn_in_timeline(window, media_dir):
    """Les transitions à motif n'avaient pas d'icône : la timeline plantait en les
    dessinant (balayages, stores…)."""
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    for media in editor.project.media:
        editor.add_to_timeline(media)
    first = editor.project.clips[0]
    editor.controller.select(first.id)
    editor.add_transition("wipe_right")
    assert editor.project.transitions[0].kind == "wipe_right"
    editor.timeline.view.viewport().repaint()
    editor.inspector.show_transition(editor.project.transitions[0])
    editor.player.seek(45)
    assert wait_until(lambda: editor.player.position == 45)



def test_capture_highlight_during_countdown(window, monkeypatch):
    from PyQt6.QtCore import QRect

    from montar.media import recorder as recorder_module

    editor = window.create_project(NewProjectParams("Cadre", "16:9", "720p", 25))
    launched, started = [], []
    # ffmpeg est lancé dès le début du compte à rebours, l'enregistrement commence à la fin
    monkeypatch.setattr(recorder_module.Recorder, "start",
                        lambda self, delay=0.0: launched.append(delay))
    monkeypatch.setattr(recorder_module.Recorder, "begin",
                        lambda self: started.append(editor._highlight))
    monkeypatch.setattr(recorder_module.Recorder, "running", property(lambda self: True))
    target = editor.project.media_dir / "cadre.mp4"
    editor.start_recording(recorder_module.RecordOptions(microphone=False), target,
                           countdown=1, area=QRect(10, 20, 300, 200))
    assert launched == [1]
    highlight = editor._highlight
    assert highlight is not None and highlight.isVisible()
    assert highlight.geometry() == QRect(4, 14, 312, 212)  # autour de la zone filmée
    assert wait_until(lambda: started, 5)
    from PyQt6 import sip

    # fermé (et détruit) avant de filmer
    assert started == [None] and (sip.isdeleted(highlight) or not highlight.isVisible())
    editor._recorder = None
    editor.stop_recording()


def test_microphone_test_can_be_replayed(window, monkeypatch):
    import montar.ui.dialogs.recorder as dialog_module

    class FakeMeter:
        level, error, seconds = 0.5, "", 1.0

        def __init__(self, device):
            pass

        def stop(self):
            pass

        def save_wav(self, path):
            path.write_bytes(b"RIFF")
            return True

    monkeypatch.setattr(dialog_module, "LevelMeter", FakeMeter)
    dialog = dialog_module.RecorderDialog()
    assert not dialog.replay_button.isEnabled()
    dialog.test_button.setChecked(True)
    pump(200)
    assert dialog.level.value() > 0
    dialog.test_button.setChecked(False)
    assert dialog.replay_button.isEnabled() and dialog._sample[1] == 1.0
    dialog.done(QDialog.DialogCode.Rejected)


def test_new_project_with_custom_size(app, window):
    d = NewProjectDialog()
    d._format_cards["custom"].setChecked(True)
    d.custom_width.setValue(1365)
    d.custom_height.setValue(768)
    d._update_info()
    p = d.params()
    assert (p.aspect, p.width, p.height) == ("custom", 1365, 768)
    assert not d._size_row.isHidden() and "1364 × 768" in d.info.text()
    editor = window.create_project(p)
    assert editor.project.canvas_size == (1364, 768)
    assert editor.preview.canvas.canvas_size == (1364, 768)


@needs_ffmpeg
def test_fit_canvas_to_media_and_first_media_banner(window, media_dir, monkeypatch):
    editor = imported_editor(window, media_dir, ["vertical.mp4", "clip.mp4"])
    vertical = next(m for m in editor.project.media if m.name == "vertical.mp4")
    # premier média d'un projet vide qui n'a pas le format : bandeau
    editor.add_to_timeline(vertical)
    assert wait_until(lambda: not editor.fit_banner.isHidden())
    assert "360 × 640" in editor.fit_banner.text.text()
    editor.fit_banner.accept_button.click()
    assert editor.project.canvas_size == (360, 640) and editor.fit_banner.isHidden()
    assert editor.preview.canvas.canvas_size == (360, 640)
    editor.controller.undo()
    assert editor.project.canvas_size == (1280, 720)
    assert editor.preview.canvas.canvas_size == (1280, 720)
    editor.controller.redo()
    # menu Médias « Ajuster le cadre à ce média », avec sa fréquence d'images (30 i/s)
    from PyQt6.QtWidgets import QMessageBox

    def answer(box):
        box.checkBox().setChecked(True)
        return box.buttons()[0].click()

    monkeypatch.setattr(QMessageBox, "exec", answer)
    clip = next(m for m in editor.project.media if m.name == "clip.mp4")
    editor.confirm_fit_canvas(vertical)
    assert editor.project.canvas_size == (360, 640) and editor.project.fps == 30
    editor.fit_canvas(clip.id)
    assert editor.project.canvas_size == (640, 360) and editor.project.aspect == "custom"
    # format changé depuis l'inspecteur du projet
    from montar.ui.dialogs.new_project import FormatDialog

    monkeypatch.setattr(FormatDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(FormatDialog, "values", lambda self: ("9:16", "720p", (0, 0), 30))
    editor.change_format()
    assert editor.project.canvas_size == (720, 1280)


@needs_ffmpeg
def test_plain_webcam_recording_moves_and_lasts(window, media_dir, monkeypatch):
    """La webcam restait figée et plus courte que l'écran sous Windows (ffmpeg 7 retenait
    la webcam, ouverte avant l'écran, dans le même ffmpeg) : elle a maintenant le sien."""
    import shutil as _shutil

    from montar.engine import get_engine
    from montar.engine.base import Canvas, ClipSpec, TimelineSpec, TrackSpec
    from montar.media import recorder as recorder_module

    def fake_command(self):
        wall = recorder_module.WALLCLOCK
        cmd = [_shutil.which("ffmpeg"), "-v", "error", "-y", "-copyts",
               *wall, "-f", "lavfi", "-i", "testsrc=s=320x180:r=25,realtime",
               *wall, "-f", "lavfi", "-i", "sine=r=48000,arealtime"]
        return recorder_module._encode(cmd, self.options, [1], str(self.target), "", self.t0)

    def fake_camera(self, live_masks=False):
        return recorder_module.camera_command(
            self.options, str(self.target), self.origin, live_masks,
            source=["-f", "lavfi", "-i", "testsrc2=s=320x240:r=25,realtime"])

    monkeypatch.setattr(recorder_module.Recorder, "_command", fake_command)
    monkeypatch.setattr(recorder_module.Recorder, "_camera_command", fake_camera)
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    target = editor.project.media_dir / "Enregistrement simple.mp4"
    options = recorder_module.RecordOptions(webcam="cam", fps=25, microphone=False)
    editor.start_recording(options, target, countdown=1)
    recorder = editor._recorder
    assert wait_until(lambda: recorder.started, 15)
    pump(2000)
    editor.stop_recording()
    assert wait_until(lambda: any(m.path == str(target) for m in editor.project.media))
    screen = next(m for m in editor.project.media if m.path == str(target))
    camera = editor.project.webcam_of(screen)
    assert camera is not None
    assert camera.duration - screen.webcam["webcam_in"] == pytest.approx(
        screen.duration - screen.webcam["screen_in"], abs=0.5)
    length = round(camera.duration * 25)
    source = get_engine().build(TimelineSpec(Canvas(64, 48, 25), (TrackSpec(
        "video", False, False, (ClipSpec(camera.path, "video", 0, length,
                                         media_size=(camera.width, camera.height)),)),)))
    assert source.render(2, 64, 48) != source.render(length - 3, 64, 48)  # elle bouge


def test_crash_report_dialog(app, tmp_path):
    from PyQt6.QtGui import QGuiApplication

    from montar.ui.dialogs.crash_report import CrashReportDialog

    dialog = CrashReportDialog("trace du plantage", tmp_path)
    dialog.copy()
    assert QGuiApplication.clipboard().text() == "trace du plantage"
    assert dialog.view.toPlainText() == "trace du plantage"


def test_export_dialog_offers_project_size_for_free_format(window, tmp_path):
    from montar.ui.dialogs.export import ExportDialog

    editor = window.create_project(NewProjectParams("Libre", "custom", "1080p", 25,
                                                    width=1366, height=768))
    dialog = ExportDialog(editor.project, 50, None, tmp_path, parent=editor)
    assert dialog.resolutions.current() == "project"
    settings = dialog.settings()
    assert (settings.width, settings.height) == (1366, 768)


@needs_ffmpeg
def test_copy_paste_and_alt_drag(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    view = editor.timeline.view
    view.snap = False
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    clip.color.brightness = 0.25
    QTest.keyClick(window, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    view.set_playhead(clip.end + 10)
    QTest.keyClick(window, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    assert len(editor.project.clips) == 2
    pasted = editor.controller.selected_clip()
    assert pasted.start == clip.end + 10 and pasted.id != clip.id
    # coller les réglages sur un clip neutre
    pasted.color.brightness = 0.0
    QTest.keyClick(window, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier
                   | Qt.KeyboardModifier.ShiftModifier)
    assert pasted.color.brightness == 0.25
    # Alt + glisser : une copie, l'original ne bouge pas
    rect = view.clip_rect(clip)
    start = QPoint(int(rect.center().x()), int(rect.center().y()))
    target = start + QPoint(int((editor.project.clips[1].end + 5 - clip.start) * view.ppf), 0)
    drag(view.viewport(), start, target, Qt.KeyboardModifier.AltModifier)
    assert len(editor.project.clips) == 3 and clip.start == 0
    # Ctrl+X : retiré, puis recollé
    QTest.keyClick(window, Qt.Key.Key_X, Qt.KeyboardModifier.ControlModifier)
    assert len(editor.project.clips) == 2


@needs_ffmpeg
def test_timeline_bar_labels_follow_width_and_clip_tooltip(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    panel = editor.timeline
    # (la page impose sa largeur au panneau : on donne la largeur directement)
    panel.fit_labels(1900)
    assert panel.split_button.text() == "Couper"
    panel.fit_labels(700)
    assert panel.split_button.text() == "" and panel.split_button.toolTip()
    panel.fit_labels(1900)
    assert panel.add_track_button.text() == "Piste"
    tip = panel.view.clip_tooltip(editor.project.clips[0])
    assert "red.mp4" in tip and "V1" in tip


def test_guided_tour_shortcuts_sheet_undo_toast_and_save_pill(app, isolated_home,
                                                               monkeypatch):
    from montar.ui.editor.guidance import ShortcutsSheet
    from montar.ui.main_window import MainWindow

    settings_file = isolated_home / ".config/montar/settings.json"
    w = MainWindow(Settings(), settings_file)
    w.show()
    try:
        editor = w.create_project(NewProjectParams("Visite", "16:9", "720p", 25))
        assert wait_until(lambda: editor._tour is not None)
        tour = editor._tour
        assert tour.bubble.isVisible() and tour.bubble.next.text() == "Suivant"
        tour.advance()
        tour.advance()
        assert tour.bubble.next.text() == "C'est parti"
        tour.advance()
        assert editor._tour is None and w.settings.tour_done
        assert Settings.load(settings_file).tour_done
        # fiche des raccourcis : touches personnalisées reprises
        sheet = ShortcutsSheet({"split": "X"}, editor)
        assert sheet.rows["split"].text() == "X" and sheet.rows["paste"].text() == "Ctrl+V"
        assert sheet.rows["ripple_delete"].text() == "Maj+Suppr"
        sheet.deleteLater()
        # « ← Projets », pastille et toast d'annulation
        assert editor.home_button.text() == "Projets"
        assert editor.save_pill.property("state") == "saved"
        editor.controller.edit("Ajouter une piste", lambda t: t.add_track("video"))
        assert editor.save_pill.property("state") in ("saving", "saved")
        editor.controller.undo()
        assert editor.toast.isVisible() and editor.toast.text() == "Annulé : Ajouter une piste"
    finally:
        w.close()
        w.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_vu_meter_rises_falls_and_folds(app):
    from montar.ui.editor.vumeter import FOLDED, WIDE, VuMeter

    meter = VuMeter()
    meter.set_levels(0.95, 0.5)
    meter._step()
    assert meter.levels == [0.95, 0.5] and meter.peaks[0] == 0.95
    meter.set_levels(0.0, 0.0)
    for _ in range(200):
        meter._step()
    assert meter.levels == [0.0, 0.0] and not meter._timer.isActive()
    QTest.mouseClick(meter, Qt.MouseButton.LeftButton)
    assert not meter.expanded and meter.width() == FOLDED
    QTest.mouseClick(meter, Qt.MouseButton.LeftButton)
    assert meter.expanded and meter.width() == WIDE


@needs_ffmpeg
def test_drop_inserts_between_clips_and_gaps_close(window, media_dir, monkeypatch):
    from PyQt6.QtCore import QMimeData
    from PyQt6.QtGui import QDropEvent

    from montar.ui.editor.media_panel import MEDIA_MIME

    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    red, blue = editor.project.media
    view = editor.timeline.view
    view.snap = False
    editor.add_to_timeline(red)
    editor.add_to_timeline(blue)
    first, second = sorted(editor.project.clips, key=lambda c: c.start)
    d = first.duration
    QApplication.processEvents()
    # deux médias glissés ensemble, lâchés sur la 2e moitié du premier clip : insérés
    mime = QMimeData()
    mime.setData(MEDIA_MIME, f"{blue.id}\n{red.id}".encode())
    rect = view.clip_rect(first)
    at = QPointF(rect.right() - 3, rect.center().y())
    for kind in (QEvent.Type.DragMove, QEvent.Type.Drop):
        event = QDropEvent(at, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, kind)
        (view.dragMoveEvent if kind == QEvent.Type.DragMove else view.dropEvent)(event)
    clips = sorted(editor.project.clips, key=lambda c: c.start)
    assert [c.media_id for c in clips] == [red.id, blue.id, red.id, blue.id]
    assert [c.start for c in clips] == [0, d, 2 * d, 3 * d] and second.start == 3 * d
    # un vide : clic pour le choisir, Suppr pour le refermer
    editor.controller.edit("vide", lambda t: t.move_clip(second.id, second.track_id,
                                                         4 * d + 20))
    x = view.frame_to_x(4 * d + 10)
    point = QPoint(int(x), int(view.clip_rect(second).center().y()))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     point)
    assert view.selected_gap == (second.track_id, 3 * d, 4 * d + 20)
    editor.timeline.delete()
    assert second.start == 3 * d and view.selected_gap is None


@needs_ffmpeg
def test_media_panel_multi_selection(window, media_dir, monkeypatch):
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4", "son.wav"])
    grid = editor.media_panel.grid
    grid.selectAll()
    assert len(grid.selected_medias()) == 3
    editor.add_many_to_timeline(grid.selected_medias())
    kinds = sorted(editor.controller.timeline.track(c.track_id).kind
                   for c in editor.project.clips)
    assert kinds == ["audio", "video", "video"]
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    grid.selectAll()  # (choisir un clip dans la timeline vide la sélection des médias)
    grid.setFocus()
    QTest.keyClick(grid, Qt.Key.Key_Delete)
    assert wait_until(lambda: editor.project.media == [], 5)
    assert editor.project.clips == []
    editor.controller.undo()  # une seule étape d'annulation
    assert len(editor.project.media) == 3 and len(editor.project.clips) == 3


@needs_ffmpeg
def test_media_panel_groups_and_partial_selection(window, media_dir, monkeypatch):
    from montar.core.project import MediaItem

    editor = imported_editor(window, media_dir, ["red.mp4", "photo.png", "son.wav"])
    panel = editor.media_panel
    red, photo, son = editor.project.media
    assert son.group == "sound"
    # un son long ou rangé dans un dossier « musique » : Musique
    assert MediaItem("/x/Musique/a.mp3", "audio", duration=10).group == "music"
    assert MediaItem("/x/a.mp3", "audio", duration=90).group == "music"
    editor.set_media_category(son, "music")
    assert son.group == "music"
    heads = [h for h, it in panel._headers.items() if not it.isHidden()]
    assert heads == ["video", "image", "music"]
    editor.controller.undo()  # (l'annulation recrée les médias du projet)
    red, photo, son = editor.project.media
    assert wait_until(lambda: "sound" in panel._headers, 5) and son.group == "sound"
    # filtre « Non utilisés » : compteurs « n / total », rubrique vide masquée
    editor.add_to_timeline(red)
    panel.usage.set_current("unused")
    panel._apply_filters()
    assert panel._headers["video"].isHidden()
    assert panel._headers["image"].text().endswith("1 / 1")
    panel.usage.set_current("all")
    panel._apply_filters()
    # sélection partielle : cases à cocher, barre d'actions
    panel.set_checking(True)
    assert panel.grid.checking and panel.action_bar.isVisible()
    panel.select_unused()
    assert {m.id for m in panel.grid.selected_medias()} == {photo.id, son.id}
    panel.invert_selection()
    assert [m.id for m in panel.grid.selected_medias()] == [red.id]
    panel.select_all()
    assert len(panel.grid.selected_medias()) == 3
    assert panel.selection_label.text() == "3 sélectionnés"
    QTest.keyClick(panel.grid, Qt.Key.Key_Escape)
    assert not panel.grid.checking and not panel.grid.selectedItems()


@needs_ffmpeg
def test_effect_presets_and_text_param(window, media_dir):
    from PyQt6.QtWidgets import QLineEdit

    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    clip = editor.project.clips[0]
    editor.controller.select(clip.id)
    editor.controller.edit_clip("VHS", clip.id, lambda c: c.modules.update(
        {"effets.vhs": {}}))
    panel = editor.effects_panel
    panel.refresh()
    presets = [b for b in panel.findChildren(QPushButton) if b.property("preset")]
    assert [b.property("preset") for b in presets] == ["leger", "cassette", "vieille"]
    next(b for b in presets if b.property("preset") == "vieille").click()
    values = editor.project.clips[0].modules["effets.vhs"]
    assert values["couleur"] == 0.9 and values["defauts"] == 0.8
    assert editor.controller.history.undo_label() == "VHS : Vieille cassette"
    date = next(e for e in panel.findChildren(QLineEdit) if "1994" in e.placeholderText())
    date.setText("24 dec 1994")
    date.editingFinished.emit()
    assert editor.project.clips[0].modules["effets.vhs"]["date"] == "24 dec 1994"


@needs_ffmpeg
def test_inspector_drawer_opens_on_demand_and_pins(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    pump(100)
    # fermé par défaut : la colonne de droite est rendue à l'aperçu
    assert not editor.inspector_pinned and not editor.drawer.isVisible()
    assert not editor.inspector_column.isVisible() and editor.settings_button.isVisible()
    # double-clic sur un clip : ses réglages s'ouvrent par-dessus l'aperçu
    view = editor.timeline.view
    clip = editor.project.clips[0]
    rect = view.clip_rect(clip)
    QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton,
                      Qt.KeyboardModifier.NoModifier,
                      QPoint(int(rect.center().x()), int(rect.center().y())))
    assert editor.drawer.isVisible() and editor.inspector.parent() is editor.drawer
    assert editor.controller.selected == clip.id
    # Tab ferme et rouvre
    view.setFocus()
    QTest.keyClick(window, Qt.Key.Key_Tab)
    assert not editor.drawer.isVisible()
    QTest.keyClick(window, Qt.Key.Key_Tab)
    assert editor.drawer.isVisible()
    # épingler : colonne fixe, choix mémorisé dans les préférences
    editor.pin_button.click()
    assert editor.inspector_pinned and editor.inspector_column.isVisible()
    assert not editor.drawer.isVisible() and window.settings.inspector_pinned
    editor.unpin_button.click()
    assert not editor.inspector_pinned and not window.settings.inspector_pinned


@needs_ffmpeg
def test_export_dialog_fits_the_screen(window, media_dir):
    """Sur un écran 1080p avec un tableau de bord (Linux Mint), la fenêtre d'export
    (1035 px au minimum) s'ouvrait hors de vue : montar paraissait figé."""
    from PyQt6.QtGui import QGuiApplication

    from montar.ui.dialogs.export import ExportDialog
    from montar.ui.widgets import DialogGuard

    editor = imported_editor(window, media_dir, ["red.mp4"])
    editor.add_to_timeline(editor.project.media[0])
    area = QGuiApplication.primaryScreen().availableGeometry()
    dialog = ExportDialog(editor.project, 50, None, editor.project.path.parent, parent=editor)
    dialog.show()
    pump(50)
    assert area.contains(dialog.frameGeometry())
    assert dialog.export_button.isVisible()  # boutons hors de la zone qui défile
    dialog.reject()
    # garde générale : une autre fenêtre trop haute est ramenée dans l'écran
    guard = DialogGuard()
    QApplication.instance().installEventFilter(guard)
    try:
        tall = QDialog(editor)
        tall.resize(400, area.height() + 400)
        tall.move(area.left(), area.bottom() + 50)  # hors de vue
        tall.show()
        pump(50)
        assert area.contains(tall.frameGeometry().topLeft())
        tall.reject()
    finally:
        QApplication.instance().removeEventFilter(guard)


@needs_ffmpeg
def test_drag_clip_onto_another_inserts_it(window, media_dir):
    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    red, blue = editor.project.media
    view = editor.timeline.view
    view.snap = False
    editor.add_to_timeline(red)
    editor.add_to_timeline(blue)
    editor.add_to_timeline(red)
    first, second, third = sorted(editor.project.clips, key=lambda c: c.start)
    d = first.duration
    pump(50)
    # le 3e clip glissé sur la 1re moitié du 2e : inséré avant lui, le 2e se décale
    src = view.clip_rect(third)
    target = view.clip_rect(second)
    drag(view.viewport(), QPoint(int(src.center().x()), int(src.center().y())),
         QPoint(int(target.left() + target.width() * 0.25), int(target.center().y())))
    assert (third.start, second.start) == (d, 2 * d)
    assert editor.controller.history.undo_label() == "Insérer le clip"


@needs_ffmpeg
def test_saved_effect_settings_reused_on_another_clip(window, media_dir, monkeypatch):
    from PyQt6.QtWidgets import QComboBox, QInputDialog

    from montar.core import effect_presets

    editor = imported_editor(window, media_dir, ["red.mp4", "blue.mp4"])
    for m in editor.project.media:
        editor.add_to_timeline(m)
    first, second = sorted(editor.project.clips, key=lambda c: c.start)
    for clip in (first, second):
        editor.controller.edit_clip("VHS", clip.id, lambda c: c.modules.update(
            {"effets.vhs": {}}))
    editor.controller.edit_clip("réglage", first.id, lambda c: c.modules["effets.vhs"].update(
        {"couleur": 0.8, "grain": 0.05, "son": 0.7}))
    panel = editor.effects_panel
    editor.controller.select(first.id)
    panel.refresh()
    monkeypatch.setattr(QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Mon VHS", True)))
    next(b for b in panel.findChildren(QPushButton)
         if b.property("save_preset") == "effets.vhs").click()
    assert effect_presets.names("effets.vhs")["Mon VHS"]["couleur"] == 0.8
    # sur l'autre clip : choisi dans « Mes réglages… », une étape d'annulation
    editor.controller.select(second.id)
    panel.refresh()
    combo = next(c for c in panel.findChildren(QComboBox)
                 if c.property("saved_presets") == "effets.vhs" and c.isVisibleTo(panel))
    combo.activated.emit(combo.findData("Mon VHS"))
    values = editor.project.clips[1].modules["effets.vhs"]
    assert (values["couleur"], values["grain"], values["son"]) == (0.8, 0.05, 0.7)
    assert editor.controller.history.undo_label() == "VHS : Mon VHS"


# --- mises à jour (Préférences → Mises à jour) ------------------------------------------

def test_updates_card_and_startup_notification(app, monkeypatch, tmp_path):
    from PyQt6.QtGui import QDesktopServices

    from montar.core.settings import Settings
    from montar.ui.main_window import MainWindow

    calls = []

    def fake_latest(timeout=15):
        calls.append(1)
        return updates.parse_release(release_json(assets=[
            asset("montar-99.0.0-ubuntu-24.04.deb")]))

    monkeypatch.setattr(updates, "latest", fake_latest)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    window = MainWindow(Settings(), tmp_path / "settings.json")
    card = window.preferences.updates
    try:
        assert not window.settings.update_check and not calls  # rien sans accord
        assert card.install_button.isHidden()
        card.check_button.click()
        assert wait_until(lambda: card.release is not None)
        assert "99.0.0" in card.status.text() and "Timeline" in card.notes.text()
        assert not card.install_button.isHidden()
        notes = window.notifications.items
        assert notes and "99.0.0" in notes[0].title and notes[0].action == "updates"
        assert window.settings.update_notified == "99.0.0" and window.settings.update_last
        card.check()  # même version : une seule notification
        assert wait_until(lambda: len(calls) == 2)
        assert wait_until(lambda: card.check_button.isEnabled())
        assert len(window.notifications.items) == 1
        card.kind = "manual"  # sources ou version portable : page de téléchargement
        card._show_actions()
        card.install_button.click()
        assert opened == [card.release.page]
        window.notifications.handlers["updates"]()  # clic sur la notification
        assert window.shell.pages.currentWidget() is window.preferences
        card.show_release(updates.parse_release(release_json(__version__)))
        assert card.release is None and __version__ in card.status.text()
    finally:
        window.close()
        window.deleteLater()


def test_startup_check_only_when_accepted_and_due(app, monkeypatch, tmp_path):
    import time

    from montar.core.settings import Settings
    from montar.ui.main_window import MainWindow

    calls = []
    monkeypatch.setattr(updates, "latest", lambda timeout=15: calls.append(1) or
                        updates.parse_release(release_json(__version__)))
    for settings, expected in ((Settings(update_check=True, update_last=time.time()), 0),
                               (Settings(update_check=True), 1)):
        window = MainWindow(settings, tmp_path / "settings.json")
        try:
            pump(3600)
            assert len(calls) == expected
            calls.clear()
        finally:
            window.close()
            window.deleteLater()


@pytest.mark.skipif(sys.platform == "win32", reason="Linux seulement")
def test_deb_update_is_installed_with_pkexec(app, monkeypatch, tmp_path):
    """Paquet téléchargé puis installé par `pkexec apt-get install` (mot de passe demandé
    par le système) ; mot de passe refusé : installation annulée."""
    import shutil

    from montar.core.settings import Settings
    from montar.ui.home.updates_card import UpdatesCard

    log = tmp_path / "args.txt"
    fake = _write(tmp_path / "pkexec", f'#!/bin/sh\necho "$@" > {log}\nexit "${{CODE:-0}}"\n')
    fake.chmod(0o755)
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(fake) if name == "pkexec"
                        else "/usr/bin/apt-get" if name == "apt-get" else real_which(name))
    data = b"paquet"
    source = tmp_path / "source.deb"
    source.write_bytes(data)
    card = UpdatesCard(Settings())
    card.kind, card.flavor = "deb", "debian-12"
    card.show_release(updates.Release("99.0.0", updates.RELEASES_PAGE, "", (updates.Asset(
        "montar-99.0.0-debian-12.deb", source.as_uri(), len(data),
        hashlib.sha256(data).hexdigest()),)))
    card._show_actions()
    assert card.install_button.text() == "Télécharger et installer"
    assert "mot de passe" in card.status.text()
    card.install_button.click()
    assert wait_until(lambda: "rouvrez montar" in card.status.text())
    args = log.read_text().split()
    assert args[:3] == ["/usr/bin/apt-get", "install", "-y"]
    assert args[-1].endswith("montar-99.0.0-debian-12.deb") and card.release is None
    monkeypatch.setenv("CODE", "126")
    card.open_installer(source)
    assert wait_until(lambda: card.status.text() == "Installation annulée.")
    card.deleteLater()


@needs_ffmpeg
def test_closing_during_an_export_asks_first(window, media_dir, tmp_path, monkeypatch):
    """Fermer montar annulait l'export en cours sans rien demander."""
    editor = imported_editor(window, media_dir, ["clip.mp4"])
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    asked = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *a, **k: (asked.append(a[2]), answers.pop(0))[1]))

    class Job:
        finished, progress, cancelled = False, 0.42, False

        def cancel(self):
            self.cancelled = True

        def wait(self, _timeout=None):
            return True

    job = editor._export_job = Job()
    window.close()
    assert window.editor is editor and not job.cancelled and "42" in asked[0]
    # un autre projet ne remplace pas celui dont l'export continue
    answers.insert(0, QMessageBox.StandardButton.No)
    assert window.open_project(editor.project.path) is None and window.editor is editor
    window.close()
    assert window.editor is None and job.cancelled


def test_windows_installer_starts_only_once_closed(window, monkeypatch, tmp_path):
    from montar.ui import main_window

    started = []
    monkeypatch.setattr(main_window.QProcess, "startDetached",
                        staticmethod(lambda path, args: started.append(path) or True))
    monkeypatch.setattr(window, "close", lambda: False)
    window._quit_for_update(tmp_path / "setup.exe")
    assert not started  # fermeture annulée : rien ne se lance
    monkeypatch.setattr(window, "close", lambda: True)
    window._quit_for_update(tmp_path / "setup.exe")
    assert started == [str(tmp_path / "setup.exe")]
