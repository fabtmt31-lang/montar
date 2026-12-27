# SPDX-License-Identifier: GPL-3.0-or-later
"""Fenêtre principale : accueil ↔ montage."""
from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path

from PyQt6.QtCore import QProcess, QSize, Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
)

from montar import __version__
from montar.core import updates
from montar.core.brand import BrandKit
from montar.core.library import library
from montar.core.notifications import Notifications
from montar.core.project import (
    PROJECT_SUFFIX,
    Project,
    ProjectError,
    unique_project_folder,
)
from montar.core.project_files import Session
from montar.core.project_files import duplicate as duplicate_project
from montar.core.recent import RecentProjects
from montar.core.settings import Settings
from montar.core.trash import Trash
from montar.engine import get_engine
from montar.i18n import _
from montar.media.thumbnails import thumbnail_path
from montar.platform import paths
from montar.plugins import default_manager
from montar.ui.dialogs.new_project import NewProjectDialog, NewProjectParams
from montar.ui.editor.editor_media import media_file_filter
from montar.ui.editor.editor_page import EditorPage
from montar.ui.home.brand import BrandPage
from montar.ui.home.home_page import HomePage, HomeShell
from montar.ui.home.library import LibraryPage, TrashPage
from montar.ui.home.preferences_page import PreferencesPage
from montar.ui.home.templates import (
    TemplatesPage,
    ask_name,
    builtin_templates,
    confirm_delete,
    create_from_template,
    delete_template,
    save_as_template,
    user_templates,
)
from montar.ui.theme import theme
from montar.ui.widgets import install_wheel_guard

log = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    def __init__(self, settings: Settings, settings_file: Path) -> None:
        super().__init__()
        self.settings, self._settings_file = settings, settings_file
        self._panes_timer = QTimer(self)
        self._panes_timer.setSingleShot(True)
        self._panes_timer.setInterval(600)
        self._panes_timer.timeout.connect(self._save_quietly)
        install_wheel_guard(QApplication.instance())  # la molette fait défiler les panneaux
        self.recent = RecentProjects(paths.data_dir() / "recent.json")
        self.session = Session(paths.data_dir() / "session.json")
        self.cache = paths.cache_dir()
        self.setWindowTitle("montar")
        self.setMinimumSize(QSize(1100, 680))
        self.resize(1440, 900)

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.home = HomePage()
        self.projects = HomePage(compact=True)
        self.modules = default_manager(settings.disabled_modules)
        self.notifications = Notifications(paths.data_dir() / "notifications.json")
        self.modules.failure_listeners.append(self._module_failed)
        self.preferences = PreferencesPage(settings, self.modules, self.cache,
                                           self.recent.paths)
        self.trash = Trash(paths.data_dir() / "corbeille")
        self.trash.purge(settings.trash_days)
        self.library_page = LibraryPage(self._thumbnail_for)
        self.trash_page = TrashPage(self.trash, settings.trash_days)
        self.trash_page.restored.connect(self._restored)
        self.templates_dir = paths.data_dir() / "modeles"
        self.templates_page = TemplatesPage()
        self.templates_page.useRequested.connect(self.use_template)
        self.templates_page.deleteRequested.connect(self.delete_template)
        self.brand = BrandKit.load(paths.data_dir() / "marque")
        self.brand_page = BrandPage(self.brand)
        self.brand_page.changed.connect(self._brand_changed)
        self.shell = HomeShell(self.home, self.projects, self.preferences, [
            ("templates", _("Modèles"), "layout-grid", self.templates_page),
            ("library", _("Médiathèque"), "library", self.library_page),
            ("brand", _("Kit de marque"), "palette", self.brand_page),
            *([("modules", _("Modules"), "puzzle", self.preferences.modules_page)]
              if self.preferences.modules_page is not None else []),
            ("trash", _("Corbeille"), "trash-2", self.trash_page),
        ])
        self.shell.pageShown.connect(self._page_shown)
        self.stack.addWidget(self.shell)
        for page in (self.home, self.projects):
            page.newProjectRequested.connect(self.new_project)
            page.importRequested.connect(self.import_into_new_project)
            page.openRequested.connect(self.open_project)
            page.projects.set_thumbnail_provider(self._thumbnail_for)
            page.projects.duplicateRequested.connect(self.duplicate)
            page.projects.deleteRequested.connect(self.move_to_trash)
        self.home.exportRequested.connect(self.export_project)
        self.home.showAllRequested.connect(lambda: self.shell.show_page("projects"))
        self.preferences.themeChanged.connect(theme().apply)
        self.preferences.accentChanged.connect(self._accent_changed)
        self.preferences.settingsChanged.connect(self._save_settings)
        self.preferences.cacheCleared.connect(self.refresh_recent)
        self.editor: EditorPage | None = None
        for page in (self.home, self.projects):
            page.set_notifications(self.notifications)
        self.refresh_recent()
        # mises à jour : recherche au démarrage (si acceptée), notification une seule fois
        self.notifications.handlers["updates"] = self.show_updates
        self.preferences.updates.checker.found.connect(self._update_found)
        self.preferences.updates.quitRequested.connect(self._quit_for_update)
        if settings.update_check and \
                time.time() - settings.update_last > updates.CHECK_EVERY:
            QTimer.singleShot(3000, self.preferences.updates.check)

        if settings.recovered:
            self.notifications.add(
                _("Préférences"),
                _("Le fichier des préférences était abîmé : les réglages du démarrage précédent "
                  "ont été repris.") if settings.recovered == "copie" else
                _("Le fichier des préférences était abîmé : les réglages d'origine ont été "
                  "remis."), "error")
            settings.recovered = ""

    # --- mises à jour ----------------------------------------------------------

    def _quit_for_update(self, installer: Path) -> None:
        """Ferme montar, puis lance l'installateur ; rien n'est lancé si la fermeture est
        annulée (export en cours, modifications non enregistrées)."""
        if not self.close():
            return
        if not QProcess.startDetached(str(installer), []):
            QMessageBox.warning(None, _("Installer la mise à jour"),
                                _("L'installateur ne s'est pas lancé : {path}")
                                .format(path=installer))

    def show_updates(self) -> None:
        if self.editor is not None and self.stack.currentWidget() is self.editor:
            QMessageBox.information(  # pas d'installation en plein montage
                self, _("Mise à jour disponible"),
                _("Pour l'installer, fermez le projet puis ouvrez Préférences → Mises à "
                  "jour."))
            return
        self.shell.show_page("preferences")
        self.preferences.show_updates()

    def _update_found(self, release, error: str) -> None:
        if error or release is None or not release.newer_than() or \
                release.version == self.settings.update_notified:
            return
        self.settings.update_notified = release.version
        self._save_quietly()
        self.notifications.add(_("montar {v} est disponible").format(v=release.version),
                               _("Préférences → Mises à jour"), "info", action="updates")

    # --- accueil -------------------------------------------------------------

    def _thumbnail_for(self, media_path: str) -> str | None:
        thumb = thumbnail_path(self.cache, media_path)
        return str(thumb) if thumb.exists() else None

    def refresh_recent(self) -> None:
        entries = self.recent.entries()
        if entries:  # la carte « Reprendre » montre l'image où l'on s'était arrêté
            still = self._still_path(entries[0].path)
            entries[0].still = str(still) if still.exists() else ""
        self.home.set_entries(entries)
        self.projects.set_entries(entries)

    def _safe_zone_changed(self, on: bool) -> None:
        self.settings.safe_zone = on
        try:
            self.settings.save(self._settings_file)
        except OSError as exc:
            log.warning("préférences non enregistrées : %s", exc)

    def _inspector_pinned(self, pinned: bool) -> None:
        self.settings.inspector_pinned = pinned
        self._save_quietly()

    def _panes_resized(self, side: int, inspector: int) -> None:
        self.settings.side_width, self.settings.inspector_width = side, inspector
        self._panes_timer.start()  # enregistré une fois le glisser terminé

    def _save_quietly(self) -> None:
        try:
            self.settings.save(self._settings_file)
        except OSError as exc:
            log.warning("préférences non enregistrées : %s", exc)

    def _volume_changed(self, volume: float) -> None:
        self.settings.preview_volume = round(volume, 2)
        try:
            self.settings.save(self._settings_file)
        except OSError as exc:
            log.warning("préférences non enregistrées : %s", exc)

    def _module_failed(self, name: str, error: str) -> None:
        self.notifications.add(_("Module « {m} » désactivé").format(m=_(name)), error, "error")

    def _brand_changed(self) -> None:
        if self.editor is not None:
            self.editor.set_brand(self.brand)

    def _accent_changed(self, color: str) -> None:
        theme().apply(accent=color)

    def _save_settings(self) -> None:
        try:
            self.settings.save(self._settings_file)
        except OSError as exc:
            QMessageBox.warning(self, _("Préférences"), str(exc))
        self.trash_page.days = self.settings.trash_days
        if self.editor is not None:
            self.editor.set_preview_quality(self.settings.preview_quality)
            self.editor.apply_preferences(self.settings)

    # --- projets ---------------------------------------------------------------

    def new_project(self, aspect: str | None = None) -> EditorPage | None:
        dialog = NewProjectDialog(self, aspect=aspect or "16:9")
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return self.create_project(dialog.params())

    def create_project(self, params: NewProjectParams) -> EditorPage | None:
        project = Project(name=params.name, aspect=params.aspect,
                          resolution=params.resolution, fps=params.fps,
                          width=params.width, height=params.height)
        target = unique_project_folder(self.settings.projects_path, params.name)
        try:
            project.save(target)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Création impossible"),
                                _("Le projet n'a pas pu être enregistré dans {dir} : {error}")
                                .format(dir=target.parent, error=exc))
            return None
        self.recent.add(target)
        return self._show_editor(project)

    def import_into_new_project(self) -> None:
        """« Ouvrir un fichier » : un projet montar, ou des médias pour un nouveau projet."""
        medias = media_file_filter().split(";;")
        every = medias[0][:-1] + f" *{PROJECT_SUFFIX})"
        files, _f = QFileDialog.getOpenFileNames(
            self, _("Ouvrir un fichier"), str(Path.home()),
            ";;".join([every, _("Projets montar") + f" (*{PROJECT_SUFFIX})", *medias]))
        projects = [f for f in files if f.endswith(PROJECT_SUFFIX)]
        if projects:
            self.open_project(Path(projects[0]))
            return
        if not files:
            return
        editor = self.new_project()
        if editor is not None:
            editor.import_files(files)

    def open_project(self, path: Path) -> EditorPage | None:
        try:
            project = Project.load(path)
        except ProjectError as exc:
            QMessageBox.warning(self, _("Ouverture impossible"), str(exc))
            self.recent.remove(Path(path))
            self.refresh_recent()
            return None
        project = self._move_into_own_folder(project)
        self.recent.add(project.path)
        return self._show_editor(project)

    def export_project(self, path: Path) -> None:
        """Accueil : ouvre le projet puis la fenêtre d'export."""
        editor = self.open_project(path)
        if editor is not None:
            QTimer.singleShot(500, lambda: self.editor is editor and editor.open_export())

    def _still_path(self, path: Path) -> Path:
        key = hashlib.sha1(str(path.resolve()).encode()).hexdigest()  # noqa: S324
        return self.cache / "reprise" / f"{key}.jpg"

    def _remember_position(self, editor: EditorPage) -> None:
        """Position et image où l'on s'arrête, pour « Reprendre » sur l'accueil."""
        path = editor.project.path
        if path is None or not path.exists():
            return
        try:
            self.recent.set_position(path, editor.timeline.view.playhead)
            still = self._still_path(path)
            image = editor.preview.canvas.image
            if image is None or image.isNull() or not editor.project.clips:
                still.unlink(missing_ok=True)
                return
            still.parent.mkdir(parents=True, exist_ok=True)
            image.scaledToWidth(min(960, image.width()),
                                Qt.TransformationMode.SmoothTransformation).save(str(still))
        except OSError as exc:
            log.warning("position non enregistrée : %s", exc)

    def _move_into_own_folder(self, project: Project) -> Project:
        """Projets enregistrés directement dans le dossier des projets (avant la 0.5) :
        le fichier est rangé dans un dossier à son nom, où ses médias seront copiés."""
        path = project.path
        root = self.settings.projects_path
        try:
            if path is None or path.parent.resolve() != root.resolve():
                return project
            target = unique_project_folder(root, path.stem)
            target.parent.mkdir(parents=True)
            project.save(target)  # chemins des médias réécrits pour le nouvel emplacement
            path.unlink()
        except OSError as exc:
            log.warning("projet laissé à son emplacement (%s) : %s", path, exc)
            return project
        self.recent.remove(path)
        return project

    def _show_editor(self, project: Project) -> EditorPage | None:
        if not self._close_editor():  # le projet ouvert le reste : fermeture refusée
            return None
        editor = EditorPage(project, get_engine, self.cache, self.settings.preview_quality,
                            self.modules)
        editor.apply_preferences(self.settings, opening=True)
        editor.set_brand(self.brand)
        editor.set_notifications(self.notifications)
        editor.backRequested.connect(self.show_home)
        editor.saved.connect(lambda _p: None)
        editor.saveAsRequested.connect(self.save_project_as)
        editor.saveTemplateRequested.connect(self.save_template)
        editor.disabledModulesChanged.connect(self.preferences.set_disabled_modules)
        editor.preview.volumeChanged.connect(self._volume_changed)
        editor.preview.safeZoneChanged.connect(self._safe_zone_changed)
        editor.panesResized.connect(self._panes_resized)
        editor.inspectorPinned.connect(self._inspector_pinned)
        editor.library_provider = lambda: self.library_items(project.path)
        editor.thumbnail_provider = self._thumbnail_for
        self.editor = editor
        if project.path is not None:
            self.session.open(project.path)
        self.stack.addWidget(editor)
        self.stack.setCurrentWidget(editor)
        self.setWindowTitle(f"{project.name} — montar")
        if project.path is not None:  # là où l'on s'était arrêté
            frame = min(self.recent.position(project.path),
                        max(0, editor.controller.timeline.length() - 1))
            if frame > 0:
                editor.player.seek(frame)
                editor.timeline.set_playhead(frame, follow=True)
        editor.tourFinished.connect(self._tour_done)
        if not self.settings.tour_done:  # première ouverture de l'écran de montage
            QTimer.singleShot(500, lambda: self.editor is editor and editor.start_tour())
        return editor

    def _tour_done(self) -> None:
        if not self.settings.tour_done:
            self.settings.tour_done = True
            try:
                self.settings.save(self._settings_file)
            except OSError as exc:
                log.warning("préférences non enregistrées : %s", exc)

    def save_project_as(self, name: str) -> EditorPage | None:
        """Copie complète du projet ouvert sous un autre nom, puis ouverture de la copie."""
        if self.editor is None or self.editor.project.path is None or not self.editor.save():
            return None
        try:
            copy = duplicate_project(self.editor.project.path, name, self.settings.projects_path)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Enregistrer sous"), str(exc))
            return None
        return self.open_project(copy)

    # --- modèles ---------------------------------------------------------------

    def refresh_templates(self) -> None:
        self.templates_page.set_templates(builtin_templates()
                                          + user_templates(self.templates_dir))

    def use_template(self, template, name: str | None = None) -> EditorPage | None:
        name = name or ask_name(self, _("Nouveau projet"), template.name)
        if not name:
            return None
        try:
            path = create_from_template(template, name, self.settings.projects_path)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Création impossible"), str(exc))
            return None
        return self.open_project(path)

    def save_template(self, name: str) -> Path | None:
        """Projet ouvert → modèle (copie avec ses médias)."""
        if self.editor is None or self.editor.project.path is None or not self.editor.save():
            return None
        try:
            path = save_as_template(self.editor.project.path, name, self.templates_dir)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Enregistrer comme modèle"), str(exc))
            return None
        self.notifications.add(_("Modèle enregistré"), name, "success")
        return path

    def delete_template(self, template, confirm: bool = True) -> None:
        if confirm and not confirm_delete(self, template):
            return
        delete_template(template)
        self.refresh_templates()

    def duplicate(self, path: Path) -> None:
        """Accueil : copie d'un projet, ajoutée aux projets récents."""
        try:
            name = Project.load(path).name
            copy = duplicate_project(path, _("{name} (copie)").format(name=name),
                                     self.settings.projects_path)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Dupliquer"), str(exc))
            return
        self.recent.add(copy)
        self.refresh_recent()

    def move_to_trash(self, path: Path) -> None:
        if self.editor is not None and self.editor.project.path == path:
            return
        try:
            self.trash.put(path)
        except OSError as exc:
            QMessageBox.warning(self, _("Corbeille"), str(exc))
            return
        self.recent.remove(path)
        self.refresh_recent()
        self.trash_page.refresh()

    def _restored(self, path: Path) -> None:
        self.recent.add(path)
        self.refresh_recent()

    def library_items(self, exclude: Path | None = None):
        paths = [p for p in self.recent.paths() if p != exclude]
        return library(paths)

    def _page_shown(self, key: str) -> None:
        if key == "library":
            self.library_page.set_items(self.library_items())
        elif key == "trash":
            self.trash_page.refresh()
        elif key == "templates":
            self.refresh_templates()
        elif key == "preferences":
            self.preferences.refresh_storage()

    def check_interrupted(self) -> None:
        """Au démarrage : montar s'est-il arrêté brutalement la fois précédente ?"""
        project = self.session.interrupted()
        self.session.close()
        if project is None:
            return
        answer = QMessageBox.question(
            self, _("Récupération"),
            _("montar ne s'est pas fermé normalement la dernière fois. Rouvrir le projet "
              "« {name} » ?\n\nLe projet est enregistré automatiquement à chaque "
              "modification ; des versions plus anciennes se trouvent dans son dossier "
              "« sauvegardes ».").format(name=project.stem))
        if answer == QMessageBox.StandardButton.Yes:
            self.open_project(project)

    def _close_editor(self) -> bool:
        """Ferme le projet ouvert ; False si l'utilisateur a annulé (modifications non
        enregistrées)."""
        if self.editor is not None:
            if not self.editor.confirm_close():
                return False
            self.session.close()
            self._remember_position(self.editor)
            self.editor.close_project()
            self.stack.removeWidget(self.editor)
            self.editor.deleteLater()
            self.editor = None
        return True

    def show_home(self) -> None:
        if not self._close_editor():
            return
        self.refresh_recent()
        self.stack.setCurrentWidget(self.shell)
        self.setWindowTitle("montar")

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._close_editor():
            event.ignore()
            return
        super().closeEvent(event)


def about_text() -> str:
    return f"montar {__version__}"
