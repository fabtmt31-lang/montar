# SPDX-License-Identifier: GPL-3.0-or-later
"""Pannes : rendu bloqué, fichiers abîmés, écritures interrompues, réseau capricieux."""
import http.client
import json
import os
import tempfile
from pathlib import Path

import pytest

from montar.core import safe_files, updates
from montar.core.project import Project, ProjectError
from montar.core.settings import Settings


def test_settings_file_damaged_falls_back_to_the_last_good_copy(tmp_path):
    file = tmp_path / "settings.json"
    Settings(theme="dark").save(file)
    assert Settings.load(file).recovered == ""  # premier démarrage réussi : copie gardée
    file.write_bytes(b'{"theme": "\xff')
    again = Settings.load(file)
    assert (again.theme, again.recovered) == ("dark", "copie")
    assert (tmp_path / "settings.json.abime").exists()
    again.save(file)
    assert "recovered" not in json.loads(file.read_text())
    file.write_text('{"theme": "da')
    (tmp_path / "settings.json.bak").write_text("")
    last = Settings.load(file)
    assert (last.theme, last.recovered) == ("light", "défaut")
    assert Settings.load(tmp_path / "absent.json").recovered == ""


def test_interrupted_write_keeps_the_previous_file(tmp_path, monkeypatch):
    file = tmp_path / "liste.json"
    safe_files.write_text(file, "avant")

    def fail(*_args):
        raise OSError("disque plein")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        safe_files.write_text(file, "après")
    assert file.read_text() == "avant" and not list(tmp_path.glob(".*.tmp"))


def test_unreadable_project_is_a_clear_error(tmp_path):
    file = tmp_path / "p.montar"
    file.write_bytes(b'{"name": "\xff"}')
    with pytest.raises(ProjectError, match="impossible de lire"):
        Project.load(file)


def test_update_errors(monkeypatch, tmp_path):
    def broken(*_args):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(updates, "_open", broken)
    with pytest.raises(updates.UpdateError, match="connexion impossible"):
        updates.latest()
    with pytest.raises(updates.NoRelease):
        updates.parse_release(b'{"message": "Not Found"}')
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    old = updates.temp_folder()
    (old / "montar.deb").write_text("x")
    new = updates.temp_folder()
    assert new.is_dir() and not old.exists()


def _wav_job(tmp_path):
    pytest.importorskip("mlt7")
    from montar.engine import get_engine
    from montar.engine.base import Canvas, ClipSpec, TimelineSpec, TrackSpec
    from montar.engine.export import ExportSettings
    from tests.conftest import _ffmpeg

    source = tmp_path / "s.wav"
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", str(source))
    spec = TimelineSpec(Canvas(64, 36, 25), (
        TrackSpec("audio", False, False, (ClipSpec(str(source), "audio", 0, 25),)),))
    target = tmp_path / "sortie.wav"
    return get_engine().export(spec, ExportSettings(str(target), "wav", "", 0, 0, 25)), target


@pytest.mark.parametrize("failures", [1, 99])
def test_stalled_export_is_restarted_then_reported(tmp_path, monkeypatch, failures):
    """MLT referme parfois le fichier vide dès le départ sans se déclarer arrêté."""
    job, target = _wav_job(tmp_path)
    from montar.engine import mlt_engine

    real, count = mlt_engine.mlt.Consumer, []

    class Consumer(real):
        def __init__(self, profile, name, output):
            super().__init__(profile, name, output)
            self.output, self.dead = output, len(count) < failures
            count.append(output)

        def start(self):
            if not self.dead:
                return super().start()
            Path(self.output).touch()
            return 0

        def is_stopped(self):
            return False if self.dead else super().is_stopped()

    monkeypatch.setattr(mlt_engine.mlt, "Consumer", Consumer)
    monkeypatch.setattr(mlt_engine.MltExport, "STALL_START", 3)  # Windows : sans /proc
    monkeypatch.setattr(mlt_engine.MltExport, "FALSE_STARTS", 3)
    job.start()
    assert job.wait(60)
    if failures == 1:
        assert job.error == "" and target.stat().st_size > 10_000 and len(count) == 2
    else:
        assert "bloqué" in job.error and len(count) == job.ATTEMPTS and not target.exists()


def test_false_start_is_never_taken_for_a_finished_export(tmp_path, monkeypatch):
    """Machine chargée : MLT s'arrête avant la première image et se dit terminé."""
    job, target = _wav_job(tmp_path)
    from montar.engine import mlt_engine

    real, count = mlt_engine.mlt.Consumer, []

    class Consumer(real):
        def __init__(self, profile, name, output):
            super().__init__(profile, name, output)
            self.output, self.dead = output, len(count) < 4  # plus d'essais qu'un blocage
            count.append(output)

        def start(self):
            if not self.dead:
                return super().start()
            Path(self.output).write_bytes(b"RIFF")  # en-tête seul : fichier illisible
            return 0

    monkeypatch.setattr(mlt_engine.mlt, "Consumer", Consumer)
    job.start()
    assert job.wait(60)
    assert job.error == "" and len(count) == 5 and target.stat().st_size > 10_000
