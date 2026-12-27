# SPDX-License-Identifier: GPL-3.0-or-later
import pytest

from montar.media.probe import ProbeError, is_supported, parse_probe, probe
from montar.media.thumbnails import make_thumbnail, thumbnail_path

from .conftest import needs_ffmpeg

pytestmark = needs_ffmpeg


def test_probe_video(media_dir):
    m = probe(media_dir / "clip.mp4")
    assert m.kind == "video"
    assert (m.width, m.height) == (640, 360)
    assert m.fps == pytest.approx(25)
    assert m.duration == pytest.approx(2, abs=0.1)
    assert m.has_audio and m.video_codec == "h264" and m.audio_codec == "aac"


def test_probe_image_and_audio(media_dir):
    img = probe(media_dir / "photo.png")
    assert (img.kind, img.width, img.height, img.duration) == ("image", 320, 240, 0.0)
    snd = probe(media_dir / "son.wav")
    assert snd.kind == "audio" and snd.duration == pytest.approx(3, abs=0.1)


@needs_ffmpeg
@pytest.mark.parametrize("name", ["tard.mkv", "tard.mp4"])
def test_probe_ignores_the_gap_before_the_first_image(tmp_path, name):
    """Webcam ouverte après le début de l'enregistrement : seules ses images comptent."""
    import shutil
    import subprocess

    target = tmp_path / name
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=s=64x36:r=25:d=2", "-output_ts_offset", "1", str(target)],
                   check=True)
    assert probe(target).duration == pytest.approx(2.0, abs=0.05)


@pytest.mark.parametrize("counted,start,expected", [
    ("3.0", "1.0", 2.0),  # ancien ffmpeg : blanc compté
    ("2.0", "1.0", 2.0),  # ffmpeg récent
    ("2.0", "0.0", 2.0),
])
def test_mp4_duration_whatever_the_ffmpeg(tmp_path, counted, start, expected):
    data = {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "start_time": start,
                       "duration": counted},
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 64,
                         "height": 36, "nb_frames": "50", "avg_frame_rate": "25/1"}]}
    assert parse_probe(tmp_path / "a.mp4", data).duration == expected


def test_probe_rejects_non_media(tmp_path):
    f = tmp_path / "notes.mp4"
    f.write_text("ceci n'est pas une vidéo")
    with pytest.raises(ProbeError):
        probe(f)


def test_is_supported():
    assert is_supported("a.MP4") and is_supported("b.flac") and is_supported("c.jpeg")
    assert not is_supported("d.txt") and not is_supported("e")


def test_thumbnails(media_dir, tmp_path):
    for name in ("clip.mp4", "photo.png"):
        item = probe(media_dir / name)
        thumb = make_thumbnail(tmp_path, item)
        assert thumb is not None and thumb.stat().st_size > 0
        assert thumb == thumbnail_path(tmp_path, item.path)
    assert make_thumbnail(tmp_path, probe(media_dir / "son.wav")) is None


# --- copie dans le projet ---------------------------------------------------------------


def test_copy_media(tmp_path):
    from montar.media.store import CopyCancelled, copy_media

    src = tmp_path / "source" / "film.mp4"
    src.parent.mkdir()
    src.write_bytes(b"x" * 10_000_000)
    folder = tmp_path / "projet" / "medias"
    progress = []
    copy = copy_media(src, folder, progress.append)
    assert copy == folder / "film.mp4" and copy.read_bytes() == src.read_bytes()
    assert progress[-1] == 1.0 and len(progress) >= 3
    assert copy_media(src, folder) == copy  # copie identique réutilisée
    assert copy_media(copy, folder) == copy  # déjà dans le projet
    other = tmp_path / "autre" / "film.mp4"
    other.parent.mkdir()
    other.write_bytes(b"y" * 100)
    assert copy_media(other, folder).name == "film (2).mp4"  # même nom, autre fichier
    third = tmp_path / "trois.mp4"
    third.write_bytes(b"z" * 10_000_000)
    with pytest.raises(CopyCancelled):
        copy_media(third, folder, cancelled=lambda: True)
    assert sorted(p.name for p in folder.iterdir()) == ["film (2).mp4", "film.mp4"]
