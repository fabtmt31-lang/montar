# SPDX-License-Identifier: GPL-3.0-or-later
"""Mises à jour publiées sur GitHub."""
import hashlib
import json
from pathlib import Path

import pytest

from montar.core import updates


def release_json(version="99.0.0", assets=(), **extra) -> bytes:
    return json.dumps({"tag_name": f"v{version}", "html_url":
                       "https://github.com/fabtmt31-lang/montar/releases/tag/v" + version,
                       "body": "## Nouveautés\n- **Timeline** : mieux\n- Son\n",
                       "assets": list(assets), **extra}).encode()


def asset(name, url="https://example.org/f", size=0, digest=None) -> dict:
    return {"name": name, "browser_download_url": url, "size": size, "digest": digest}


def test_parse_release_and_versions():
    sha = "a" * 64
    release = updates.parse_release(release_json(assets=[
        asset("montar-99.0.0-ubuntu-24.04.deb", size=10, digest=f"sha256:{sha}"),
        asset("ailleurs.deb", url="http://pas-https/"),
    ]))
    assert release.version == "99.0.0" and release.newer_than("1.17.0")
    assert not release.newer_than("99.0.0") and not release.newer_than("100.0")
    assert [a.name for a in release.assets] == ["montar-99.0.0-ubuntu-24.04.deb"]
    assert release.assets[0].sha256 == sha and release.assets[0].size == 10
    assert updates.short_notes(release.notes) == "Nouveautés\n• Timeline : mieux\n• Son"
    for bad in (b"pas du json", json.dumps({"x": 1}).encode(),
                release_json(prerelease=True), release_json("abc")):
        with pytest.raises(updates.UpdateError):
            updates.parse_release(bad)


def test_install_kind_and_asset(tmp_path):
    info = lambda text: updates.os_release(_write(tmp_path / "os", text))  # noqa: E731
    assert updates.linux_flavor(info('ID=linuxmint\nID_LIKE="ubuntu debian"\n')) == \
        "ubuntu-24.04"
    assert updates.linux_flavor(info("ID=debian\nVERSION_ID=12\n")) == "debian-12"
    assert updates.linux_flavor(info("ID=linuxmint\nID_LIKE=debian\n")) == "debian-12"  # LMDE
    assert updates.linux_flavor(info("ID=fedora\n")) == ""
    assert updates.linux_flavor(updates.os_release(tmp_path / "absent")) == ""
    install = tmp_path / "montar"
    (install / "bin").mkdir(parents=True)
    exe = str(install / "bin" / "python.exe")
    assert updates.install_kind("win32", exe) == "manual"  # portable
    (install / "unins000.exe").write_bytes(b"")
    assert updates.install_kind("win32", exe) == "windows"
    assert updates.install_kind("linux", package_dir=tmp_path / "rien") == "manual"  # sources
    release = updates.parse_release(release_json(assets=[
        asset("montar-99.0.0-debian-12.deb"), asset("montar-99.0.0-ubuntu-24.04.deb"),
        asset("montar-99.0.0-windows-x64-portable.zip"),
        asset("montar-99.0.0-windows-x64.exe")]))
    assert updates.pick_asset(release, "deb", "debian-12").name.endswith("debian-12.deb")
    assert updates.pick_asset(release, "deb", "ubuntu-24.04").name.endswith("04.deb")
    assert updates.pick_asset(release, "windows").name.endswith("x64.exe")
    assert updates.pick_asset(release, "deb", "") is None
    assert updates.pick_asset(release, "manual") is None


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_download_checks_the_fingerprint(tmp_path):
    source = _write(tmp_path / "source.deb", "paquet" * 1000)
    data = source.read_bytes()
    good = updates.Asset("montar-99.0.0-debian-12.deb", source.as_uri(), len(data),
                         hashlib.sha256(data).hexdigest())
    seen = []
    path = updates.download(good, tmp_path / "dl", seen.append)
    assert path.read_bytes() == data and seen[-1] == 1.0
    bad = updates.Asset(good.name, good.url, good.size, "0" * 64)
    with pytest.raises(updates.UpdateError, match="empreinte"):
        updates.download(bad, tmp_path / "dl2")
    assert not list((tmp_path / "dl2").iterdir())  # rien de gardé
    with pytest.raises(updates.UpdateError, match="annulé"):
        updates.download(good, tmp_path / "dl3", cancelled=lambda: True)
    with pytest.raises(updates.UpdateError, match="refusé"):
        updates.download(updates.Asset("../x", good.url), tmp_path / "dl4")
