# SPDX-License-Identifier: GPL-3.0-or-later
"""Mises à jour de montar : dernière version publiée sur GitHub (« releases » du dépôt).

montar lit seulement la fiche publique de la dernière version (aucun compte, aucune donnée
envoyée), la compare à la sienne et choisit le fichier qui convient à l'ordinateur :
paquet .deb (Debian 12 / LMDE ou Ubuntu 24.04 / Mint 22) ou installateur Windows. Le
fichier téléchargé est vérifié (empreinte SHA-256 publiée par GitHub) avant d'être ouvert."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from montar import __version__
from montar.core.catalog import version_key

REPOSITORY = "fabtmt31-lang/montar"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPOSITORY}/releases"
CHECK_EVERY = 20 * 3600  # vérification automatique : une fois par jour au plus
MAX_INFO_BYTES = 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024 * 1024
_SHA = re.compile(r"^sha256:([0-9a-f]{64})$")


class UpdateError(RuntimeError):
    pass


class NoRelease(UpdateError):
    """GitHub a répondu, mais aucune version n'est encore publiée : pas une panne."""


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int = 0
    sha256: str = ""  # vide : GitHub n'a pas publié d'empreinte


@dataclass(frozen=True)
class Release:
    version: str
    page: str
    notes: str = ""
    assets: tuple[Asset, ...] = field(default_factory=tuple)

    def newer_than(self, version: str = __version__) -> bool:
        return version_key(self.version) > version_key(version)


def parse_release(data: bytes) -> Release:
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"réponse illisible : {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("tag_name"), str):
        raise NoRelease("aucune version publiée")
    if raw.get("draft") or raw.get("prerelease"):
        raise NoRelease("aucune version publiée")
    version = raw["tag_name"].strip().lstrip("vV")
    if not re.match(r"^\d+(\.\d+)*$", version):
        raise UpdateError(f"numéro de version inconnu : {raw['tag_name']}")
    assets = []
    for item in raw.get("assets") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("browser_download_url", ""))
        if not url.startswith("https://"):
            continue
        digest = _SHA.match(str(item.get("digest") or ""))
        assets.append(Asset(str(item.get("name", "")), url, int(item.get("size") or 0),
                            digest.group(1) if digest else ""))
    page = str(raw.get("html_url") or "")
    return Release(version, page if page.startswith("https://") else RELEASES_PAGE,
                   str(raw.get("body") or "").strip(), tuple(assets))


def _open(url: str, timeout: float):
    request = urllib.request.Request(url, headers={
        "User-Agent": f"montar/{__version__}", "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(request, timeout=timeout)


def latest(timeout: float = 15) -> Release:
    """Dernière version publiée (ni brouillon ni préversion)."""
    try:
        with _open(LATEST_URL, timeout) as response:
            data = response.read(MAX_INFO_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NoRelease("aucune version publiée") from exc
        raise UpdateError(f"GitHub a répondu {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        raise UpdateError(f"connexion impossible : {exc}") from exc
    if len(data) > MAX_INFO_BYTES:
        raise UpdateError("réponse trop volumineuse")
    return parse_release(data)


# --- installation en place ---------------------------------------------------------------

def os_release(path: Path = Path("/etc/os-release")) -> dict[str, str]:
    values = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip().strip('"')
    except OSError:
        pass
    return values


def linux_flavor(info: dict[str, str]) -> str:
    """« debian-12 » (Debian, LMDE) ou « ubuntu-24.04 » (Ubuntu, Mint), d'après os-release."""
    ids = {info.get("ID", "").lower(), *info.get("ID_LIKE", "").lower().split()}
    if "ubuntu" in ids or info.get("UBUNTU_CODENAME"):
        return "ubuntu-24.04"
    return "debian-12" if "debian" in ids else ""


def install_kind(platform: str = sys.platform, executable: str = sys.executable,
                 package_dir: Path = Path("/usr/share/montar")) -> str:
    """« windows » (installé avec l'installateur), « deb » (paquet Debian/Ubuntu/Mint), sinon
    « manual » (version portable, sources) : la page de téléchargement est proposée."""
    if platform == "win32":
        return "windows" if (Path(executable).parent.parent / "unins000.exe").exists() \
            else "manual"
    if platform.startswith("linux") and (package_dir / "montar").is_dir() and \
            Path(__file__).resolve().is_relative_to(package_dir.resolve()):
        return "deb"
    return "manual"


def pick_asset(release: Release, kind: str, flavor: str = "") -> Asset | None:
    """Fichier de `release` à installer sur cet ordinateur (None : page de téléchargement)."""
    for asset in release.assets:
        name = asset.name.lower()
        if kind == "windows" and name.endswith("-windows-x64.exe"):
            return asset
        if kind == "deb" and flavor and name.endswith(f"-{flavor}.deb"):
            return asset
    return None


def download(asset: Asset, folder: Path, progress: Callable[[float], None] | None = None,
             cancelled: Callable[[], bool] | None = None, timeout: float = 30) -> Path:
    """Télécharge `asset` dans `folder` et vérifie son empreinte ; renvoie son chemin."""
    if "/" in asset.name or "\\" in asset.name or asset.name in ("", ".", ".."):
        raise UpdateError(f"nom de fichier refusé : {asset.name}")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / asset.name
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    received = 0
    try:
        with _open(asset.url, timeout) as response, open(partial, "wb") as out:
            total = asset.size or int(response.headers.get("Content-Length") or 0)
            while chunk := response.read(256 * 1024):
                if cancelled is not None and cancelled():
                    raise UpdateError("téléchargement annulé")
                received += len(chunk)
                if received > MAX_FILE_BYTES:
                    raise UpdateError("fichier trop volumineux")
                digest.update(chunk)
                out.write(chunk)
                if progress is not None and total:
                    progress(min(1.0, received / total))
    except UpdateError:
        partial.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError(f"téléchargement impossible : {exc}") from exc
    if asset.size and received != asset.size:
        partial.unlink(missing_ok=True)
        raise UpdateError("téléchargement incomplet")
    if asset.sha256 and digest.hexdigest() != asset.sha256:
        partial.unlink(missing_ok=True)
        raise UpdateError("empreinte incorrecte : fichier refusé")
    partial.replace(target)
    return target


TEMP_PREFIX = "montar-maj-"


def temp_folder() -> Path:
    """Dossier de téléchargement neuf ; ceux des mises à jour précédentes sont effacés."""
    for old in Path(tempfile.gettempdir()).glob(f"{TEMP_PREFIX}*"):
        if old.is_dir() and not old.is_symlink():
            shutil.rmtree(old, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))


def short_notes(notes: str, lines: int = 8) -> str:
    """Les premières lignes des nouveautés, sans la mise en forme Markdown."""
    kept = []
    for line in notes.splitlines():
        line = re.sub(r"^\s*[-*]\s+", "• ", line.strip())
        line = re.sub(r"^#+\s*", "", line).replace("**", "")
        if line:
            kept.append(line)
    return "\n".join(kept[:lines]) + ("\n…" if len(kept) > lines else "")
