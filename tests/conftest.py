# SPDX-License-Identifier: GPL-3.0-or-later
import os
import shutil
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")  # son joué sur un périphérique fictif

# Diagnostic des plantages : PyQt arrête le processus quand une exception Python s'échappe
# d'une méthode appelée par Qt, et la sortie capturée par pytest est alors perdue. Avec
# MONTAR_TEST_LOG, ces exceptions et les messages de Qt sont aussi écrits dans ce fichier.
_LOG = os.environ.get("MONTAR_TEST_LOG")
if _LOG:
    import faulthandler
    import sys
    import traceback

    _log_file = open(_LOG, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    faulthandler.enable(_log_file, all_threads=True)
    _previous_hook = sys.excepthook

    def _log_exception(kind, value, tb):
        _log_file.write("".join(traceback.format_exception(kind, value, tb)))
        _previous_hook(kind, value, tb)

    sys.excepthook = _log_exception
    try:
        from PyQt6.QtCore import qInstallMessageHandler

        def _log_qt(mode, context, message):
            _log_file.write(f"Qt {mode.name}: {message}\n")

        qInstallMessageHandler(_log_qt)
    except ImportError:
        pass

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe absents",
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Chaque test utilise des dossiers de configuration, données et cache vierges."""
    home = tmp_path / "home"
    for var, sub in (("HOME", ""), ("XDG_CONFIG_HOME", ".config"),
                     ("XDG_DATA_HOME", ".local/share"), ("XDG_CACHE_HOME", ".cache"),
                     ("XDG_VIDEOS_DIR", "Vidéos"),
                     # Windows : dossier personnel, %APPDATA% et %LOCALAPPDATA%
                     ("USERPROFILE", ""), ("APPDATA", "AppData/Roaming"),
                     ("LOCALAPPDATA", "AppData/Local")):
        path = home / sub if sub else home
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(var, str(path))
    return home


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, timeout=60)


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory) -> Path:
    """Petits médias de test générés par ffmpeg (vidéo avec son, vidéo verticale, image, son)."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg absent")
    d = tmp_path_factory.mktemp("media")
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "clip.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(d / "vertical.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240", "-frames:v", "1", "-update", "1",
            str(d / "photo.png"))
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=220:duration=3", str(d / "son.wav"))
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:size=64x36:rate=25:duration=1",
            "-f", "lavfi", "-i", "color=c=blue:size=64x36:rate=25:duration=1",
            "-filter_complex", "[0][1]concat=n=2:v=1:a=0", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", str(d / "redblue.mp4"))
    _ffmpeg("-f", "lavfi", "-i",
            "color=c=white:size=64x36:rate=25:duration=1,"
            "drawbox=x=0:y=0:w=32:h=36:color=red:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(d / "half.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "color=c=black@0.0:size=64x36,format=rgba",
            "-f", "lavfi", "-i", "color=c=yellow:size=16x12,format=rgba",
            "-filter_complex", "[0][1]overlay=24:12:format=auto,format=rgba",
            "-frames:v", "1", "-update", "1", str(d / "text.png"))
    for color in ("red", "blue"):
        _ffmpeg("-f", "lavfi", "-i", f"color=c={color}:size=64x36:rate=25:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(d / f"{color}.mp4"))
    return d


@pytest.fixture(scope="session")
def app():
    """Application Qt, une seule pour tous les fichiers de tests : détruite puis recréée,
    elle emportait le thème (« ThemeManager has been deleted ») et le processus plantait."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from montar.ui import gc_guard
    from montar.ui.theme import theme
    from montar.ui.theme.manager import load_fonts

    instance = QApplication.instance() or QApplication(["montar-tests"])
    gc_guard.install(instance)  # comme l'application : jamais dans un autre fil
    load_fonts()
    theme().apply("light")
    yield instance
    # widgets encore retenus par un cycle : détruits avant l'application, pas après elle
    import gc

    from PyQt6.QtCore import QEvent

    gc.collect()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


@pytest.fixture
def window(app, isolated_home, monkeypatch):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from montar.core.settings import Settings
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
