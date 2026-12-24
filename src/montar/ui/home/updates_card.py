# SPDX-License-Identifier: GPL-3.0-or-later
"""Préférences → « Mises à jour » : recherche de la dernière version publiée sur GitHub,
téléchargement vérifié puis installation (paquet .deb sous Linux, installateur sous
Windows ; sinon la page de téléchargement). Aucune connexion sans action ou accord de
l'utilisateur."""
from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QProcess, QRunnable, QThreadPool, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QMessageBox, QProgressBar, QVBoxLayout

from montar import __version__
from montar.core import updates
from montar.core.settings import Settings
from montar.i18n import _
from montar.ui.widgets import Switch, button, label

log = logging.getLogger(__name__)
NO_RELEASE = "-"  # réponse reçue, mais rien n'est encore publié


class _Signals(QObject):
    checked = pyqtSignal(object, str)  # Release ou None, erreur (ou NO_RELEASE)
    progress = pyqtSignal(float)
    downloaded = pyqtSignal(object, str)  # chemin ou None, erreur


class _Check(QRunnable):
    def __init__(self, signals: _Signals) -> None:
        super().__init__()
        self.signals = signals

    def run(self) -> None:
        try:
            release, error = updates.latest(), ""
        except updates.NoRelease:
            release, error = None, NO_RELEASE
        except Exception as exc:  # une erreur dans un fil fermerait montar
            if not isinstance(exc, updates.UpdateError):
                log.exception("recherche des mises à jour")
            release, error = None, str(exc) or type(exc).__name__
        self.signals.checked.emit(release, error)


class _Download(QRunnable):
    def __init__(self, asset: updates.Asset, folder: Path, signals: _Signals, card) -> None:
        super().__init__()
        self.asset, self.folder, self.signals, self.card = asset, folder, signals, card

    def run(self) -> None:
        try:
            path, error = updates.download(self.asset, self.folder, self.signals.progress.emit,
                                           lambda: self.card.cancelled), ""
        except Exception as exc:
            if not isinstance(exc, updates.UpdateError):
                log.exception("téléchargement de la mise à jour")
            path, error = None, str(exc) or type(exc).__name__
            shutil.rmtree(self.folder, ignore_errors=True)
        self.signals.downloaded.emit(path, error)


class UpdateChecker(QObject):
    """Recherche en tâche de fond, partagée par la carte et la vérification au démarrage."""

    found = pyqtSignal(object, str)  # Release ou None, erreur

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.checked.connect(self._done)
        self.busy = False

    def start(self) -> None:
        if not self.busy:
            self.busy = True
            self._pool.start(_Check(self._signals))

    def _done(self, release, error: str) -> None:
        self.busy = False
        self.found.emit(release, error)


class UpdatesCard(QFrame):
    changed = pyqtSignal()  # réglages modifiés (à enregistrer)
    # installateur Windows : montar se ferme d'abord, puis le lance (il remplace ses fichiers)
    quitRequested = pyqtSignal(object)

    def __init__(self, settings: Settings, checker: UpdateChecker | None = None) -> None:
        super().__init__()
        self.settings = settings
        self.release: updates.Release | None = None
        self.kind = updates.install_kind()
        self.flavor = updates.linux_flavor(updates.os_release()) if self.kind == "deb" else ""
        self.cancelled = False
        self._downloading = False
        self._process: QProcess | None = None
        self.checker = checker or UpdateChecker(self)
        self.checker.found.connect(self._on_checked)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.progress.connect(lambda f: self.bar.setValue(int(f * 100)))
        self._signals.downloaded.connect(self._on_downloaded)
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(label(_("Mises à jour"), "h3"))
        head.addStretch()
        head.addWidget(label(_("Version installée : {v}").format(v=__version__), "small"))
        layout.addLayout(head)
        auto = QHBoxLayout()
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addWidget(label(_("Vérifier au démarrage")))
        hint = label(_("Une fois par jour au plus. montar lit seulement le numéro de la "
                       "dernière version publiée sur GitHub ; rien n'est envoyé."), "small")
        hint.setWordWrap(True)
        texts.addWidget(hint)
        auto.addLayout(texts, 1)
        self.auto = Switch(settings.update_check)
        self.auto.toggled.connect(self._set_auto)
        auto.addWidget(self.auto)
        layout.addLayout(auto)
        row = QHBoxLayout()
        self.check_button = button(_("Rechercher maintenant"), "secondary", "rotate-ccw")
        self.check_button.clicked.connect(self.check)
        row.addWidget(self.check_button)
        row.addStretch()
        layout.addLayout(row)
        self.status = label("", "small")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.notes = label("", "small")
        self.notes.setWordWrap(True)
        self.notes.hide()
        layout.addWidget(self.notes)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.hide()
        layout.addWidget(self.bar)
        actions = QHBoxLayout()
        self.install_button = button(_("Télécharger et installer"), "primary", "download")
        self.install_button.clicked.connect(self.install)
        actions.addWidget(self.install_button)
        self.page_button = button(_("Voir les nouveautés"), "secondary")
        self.page_button.clicked.connect(self.open_page)
        actions.addWidget(self.page_button)
        self.cancel_button = button(_("Annuler"), "secondary")
        self.cancel_button.clicked.connect(self.cancel)
        actions.addWidget(self.cancel_button)
        actions.addStretch()
        layout.addLayout(actions)
        self._show_actions()

    # --- recherche ----------------------------------------------------------------------

    def _set_auto(self, on: bool) -> None:
        self.settings.update_check = on
        self.changed.emit()

    def check(self) -> None:
        self.status.setText(_("Recherche de la dernière version…"))
        self.check_button.setEnabled(False)
        self.checker.start()

    def _on_checked(self, release, error: str) -> None:
        self.check_button.setEnabled(True)
        self.settings.update_last = time.time()
        self.changed.emit()
        if error == NO_RELEASE:
            self.release = None
            self.status.setText(_("Aucune version n'est encore publiée ; vous utilisez la "
                                  "version {v}.").format(v=__version__))
        elif error:
            self.release = None
            self.status.setText(_("Vérification impossible : {error}").format(error=error))
        else:
            self.show_release(release)
        self._show_actions()

    def show_release(self, release: updates.Release) -> None:
        if not release.newer_than(__version__):
            self.release = None
            self.status.setText(_("montar est à jour (version {v}).").format(v=__version__))
            self.notes.hide()
            return
        self.release = release
        how = {"deb": _("Le paquet sera téléchargé puis installé (mot de passe demandé)."),
               "windows": _("L'installateur sera téléchargé puis lancé ; montar se fermera.")}
        text = _("montar {v} est disponible.").format(v=release.version)
        if self.asset() is not None:
            text += " " + how[self.kind]
        else:
            text += " " + _("Téléchargez-la depuis la page des versions.")
        self.status.setText(text)
        notes = updates.short_notes(release.notes)
        self.notes.setText(notes)
        self.notes.setVisible(bool(notes))

    def asset(self) -> updates.Asset | None:
        if self.release is None:
            return None
        return updates.pick_asset(self.release, self.kind, self.flavor)

    def _show_actions(self) -> None:
        found = self.release is not None
        self.install_button.setText(_("Télécharger et installer") if self.asset() is not None
                                    else _("Ouvrir la page de téléchargement"))
        self.install_button.setVisible(found and not self._downloading)
        self.page_button.setVisible(found and not self._downloading
                                    and self.asset() is not None)
        self.status.setStyleSheet("font-weight: 700;" if found and not self._downloading
                                  else "")
        self.cancel_button.setVisible(self._downloading)
        self.bar.setVisible(self._downloading)
        self.check_button.setEnabled(not self._downloading and not self.checker.busy)

    # --- installation ----------------------------------------------------------------------

    def open_page(self) -> None:
        page = self.release.page if self.release is not None else updates.RELEASES_PAGE
        QDesktopServices.openUrl(QUrl(page))

    def install(self) -> None:
        asset = self.asset()
        if asset is None:
            self.open_page()
            return
        self.cancelled, self._downloading = False, True
        self.bar.setValue(0)
        self.status.setText(_("Téléchargement de {name}…").format(name=asset.name))
        folder = updates.temp_folder()
        self._pool.start(_Download(asset, folder, self._signals, self))
        self._show_actions()

    def cancel(self) -> None:
        self.cancelled = True

    def _on_downloaded(self, path, error: str) -> None:
        self._downloading = False
        self._show_actions()
        if error:
            self.status.setText(_("Mise à jour impossible : {error}").format(error=error))
            return
        self.open_installer(Path(path))

    def open_installer(self, path: Path) -> None:
        if self.kind == "windows":
            answer = QMessageBox.question(
                self, _("Installer la mise à jour"),
                _("montar va se fermer pour laisser l'installateur le mettre à jour. "
                  "Pensez à enregistrer votre travail. Continuer ?"))
            if answer != QMessageBox.StandardButton.Yes:
                self.status.setText(_("Installateur téléchargé : {path}").format(path=path))
                return
            self.status.setText(_("Installateur téléchargé : {path}").format(path=path))
            self.quitRequested.emit(path)
            return
        pkexec, apt = shutil.which("pkexec"), shutil.which("apt-get")
        if not (pkexec and apt):  # pas d'élévation possible : l'installateur de paquets
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            self.status.setText(_("Paquet ouvert dans l'installateur de paquets."))
            return
        self.status.setText(_("Installation de montar {v}…").format(
            v=self.release.version if self.release else ""))
        self._process = QProcess(self)
        self._process.finished.connect(lambda code, _status, p=path: self._installed(code, p))
        self._process.start(pkexec, [apt, "install", "-y", "--allow-downgrades", str(path)])

    def _installed(self, code: int, path: Path) -> None:
        if code == 0:
            self.release = None
            self.status.setText(_("Mise à jour installée. Fermez puis rouvrez montar pour "
                                  "utiliser la nouvelle version."))
            self.notes.hide()
            shutil.rmtree(path.parent, ignore_errors=True)
        elif code in (126, 127):  # mot de passe refusé ou fenêtre fermée
            self.status.setText(_("Installation annulée."))
        else:
            out = bytes(self._process.readAllStandardError()).decode(errors="replace") \
                if self._process is not None else ""
            last = out.strip().splitlines()[-1] if out.strip() else str(code)
            self.status.setText(_("Installation impossible : {error}").format(error=last))
        self._show_actions()
