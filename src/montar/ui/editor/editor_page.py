# SPDX-License-Identifier: GPL-3.0-or-later
"""Écran de montage (maquette 02)."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from montar.core import shortcuts
from montar.core.project import (
    MediaItem,
    Project,
    ProjectError,
)
from montar.core.project_files import backup
from montar.core.timecode import frames_to_timecode
from montar.engine.base import Engine, lut_path, timeline_spec
from montar.engine.export import ExportSettings
from montar.engine.looks import has_look, without_look
from montar.engine.mastering import apply_master
from montar.i18n import _
from montar.media import recorder as recorder_module
from montar.media.recorder import Recorder
from montar.plugins import ModuleManager, default_manager
from montar.ui.dialogs.apply_effect import ApplyEffectDialog
from montar.ui.dialogs.recorder import (
    RecordingBar,
)
from montar.ui.editor.apply import ApplyAction, actions_for, apply_change
from montar.ui.editor.audio_panel import AudioPanel
from montar.ui.editor.busy import BusyOverlay, remaining_text
from montar.ui.editor.controller import EditorController
from montar.ui.editor.editor_canvas import CanvasActions
from montar.ui.editor.editor_export import ExportActions
from montar.ui.editor.editor_inserts import InsertActions
from montar.ui.editor.editor_media import MediaActions
from montar.ui.editor.editor_recording import RecordingActions
from montar.ui.editor.editor_steps import StepActions, StepBar
from montar.ui.editor.finish_panel import FinishPanel
from montar.ui.editor.graphics_panel import ElementsPanel
from montar.ui.editor.guidance import TOUR_STEPS, ShortcutsSheet, Toast, Tour
from montar.ui.editor.importer import MediaImporter
from montar.ui.editor.inspector import INSPECTOR_MIN_WIDTH, INSPECTOR_WIDTH, Inspector
from montar.ui.editor.media_panel import MediaPanel
from montar.ui.editor.modules import CANCELLED, EditorModules
from montar.ui.editor.panels import (
    SIDE_MIN_WIDTH,
    SIDE_WIDTH,
    EffectsPanel,
    TextPanel,
    TransitionsPanel,
)
from montar.ui.editor.player import Player
from montar.ui.editor.preview import PreviewPanel
from montar.ui.editor.scopes import ScopesWindow
from montar.ui.editor.subtitles_panel import SubtitlesPanel
from montar.ui.text_render import image_path as text_image_path
from montar.ui.text_render import preset_style, typing_sequence
from montar.ui.timeline.panel import TimelinePanel
from montar.ui.timeline.window import TimelineWindow
from montar.ui.widgets import button, label, set_icon

log = logging.getLogger(__name__)


class FitBanner(QFrame):
    """Bandeau au-dessus de l'aperçu : « Adapter le projet à ce média ? » (une fois par
    projet ouvert)."""

    accepted = pyqtSignal(str)  # identifiant du média

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("FitBanner")
        self.offered = False
        self._media_id = ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 10, 8)
        layout.setSpacing(10)
        self.text = label("", "small")
        self.text.setWordWrap(True)
        self.accept_button = button(_("Adapter le projet"), "primary")
        self.accept_button.clicked.connect(lambda: self.accepted.emit(self._media_id))
        close = button(_("Non merci"), "ghost")
        close.clicked.connect(self.dismiss)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.accept_button)
        layout.addWidget(close)
        self.hide()

    def offer(self, media_id: str, name: str, size: str) -> None:
        self.offered = True
        self._media_id = media_id
        self.text.setText(_("« {name} » n'a pas le format du projet. Adapter le projet à ce "
                            "média ({size}) ?").format(name=name, size=size))
        self.show()

    def dismiss(self) -> None:
        self.offered = True
        self.hide()


_RAIL = (
    ("media", "Médias", "image"),
    ("audio", "Audio", "music"),
    ("text", "Texte", "type"),
    ("elements", "Éléments", "shapes"),
    ("transitions", "Transitions", "columns-2"),
    ("effects", "Effets", "sparkles"),
    ("subtitles", "Sous-titres", "captions"),
    ("record", "Enregistrer", "circle-dot"),
)


class Rail(QFrame):
    """Panneaux de l'éditeur ; quand la hauteur manque, les icônes restent sans leur nom."""

    buttons: dict[str, QToolButton] = {}

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(80, 300)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        full = sum(max(46, b.fontMetrics().height() + 34) + 3 for b in self.buttons.values())
        style = Qt.ToolButtonStyle.ToolButtonTextUnderIcon if self.height() >= full + 16 \
            else Qt.ToolButtonStyle.ToolButtonIconOnly
        for b in self.buttons.values():
            b.setToolButtonStyle(style)
            if not b.toolTip():
                b.setToolTip(b.text())


class EditorPage(MediaActions, RecordingActions, InsertActions, ExportActions, CanvasActions,
                 StepActions, QWidget):
    backRequested = pyqtSignal()
    tourFinished = pyqtSignal()  # visite guidée terminée ou passée
    inspectorPinned = pyqtSignal(bool)  # inspecteur épinglé (colonne) ou escamotable
    panesResized = pyqtSignal(int, int)  # largeurs du volet de gauche et de l'inspecteur
    saved = pyqtSignal(object)  # Path
    exportFinished = pyqtSignal(str)  # erreur (vide si réussite)
    recordingFinished = pyqtSignal(str)  # fichier enregistré (vide si échec)
    saveAsRequested = pyqtSignal(str)  # nom de la copie du projet
    disabledModulesChanged = pyqtSignal(list)  # « Gérer les modules… »
    saveTemplateRequested = pyqtSignal(str)  # nom du modèle

    def __init__(self, project: Project, engine_factory: Callable[[], Engine], cache: Path,
                 preview_quality: str = "medium", modules: ModuleManager | None = None) -> None:
        super().__init__()
        self.setObjectName("Page")
        self.setAcceptDrops(True)
        self.project = project
        self.controller = EditorController(project, self)
        self.module_manager = modules if modules is not None else default_manager()
        self.modules = EditorModules(self.module_manager, self.controller, cache, self,
                                     lambda: self.timeline.view.playhead,
                                     lambda: self.timeline.view.selection_range)
        self._cache = cache
        # Les analyses se terminent dans le désordre : les médias sont ajoutés dans
        # l'ordre de la demande d'import.
        self._import_queue: list[str] = []
        self._import_results: dict[str, tuple[MediaItem | None, str | None, str]] = {}
        self.thumbnails: dict[str, str] = {}
        self.waveforms: dict[str, bytes] = {}

        self.step = "edit"  # étape de montage affichée
        self._heights: dict[str, float] = {}  # part de l'aperçu réglée à la souris
        self._side_width = SIDE_WIDTH
        self._auto_folded = False  # volet replié pour faire place aux réglages
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_header())

        top = QWidget()
        body = QHBoxLayout(top)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self.media_panel = MediaPanel()
        self.media_panel.grid.cache = cache
        self.text_panel = TextPanel()
        self.transitions_panel = TransitionsPanel(self.controller)
        self.effects_panel = EffectsPanel(self.controller)
        # Éléments : kit de marque, effets animés, filtres et graphismes des modules
        self.elements_panel = ElementsPanel(self.controller)
        self.graphics_panel = self.filters_panel = self.elements_panel
        self.subtitles_panel = SubtitlesPanel(self.controller)
        self.subtitles_panel.playhead = self._playhead
        self.audio_panel = AudioPanel(self.controller)
        self.audio_panel.peaks_for = self.waveforms.get
        self.finish_panel = FinishPanel(self.controller)
        self.finish_panel.exportRequested.connect(lambda: self.open_export())
        self.finish_panel.finitionRequested.connect(lambda: self.open_finition())
        self.finish_panel.formatRequested.connect(lambda: self.change_format())
        self.finish_panel.relinkRequested.connect(lambda: self.relink_first_missing())
        self.finish_panel.cutTailRequested.connect(
            lambda: self.timeline.view.cut_sound_tail())
        self.finish_panel.seekRequested.connect(lambda frame: self.player.seek(frame))
        self.side = QStackedWidget()
        self._side_index = {}
        for key, panel in (("media", self.media_panel), ("audio", self.audio_panel),
                           ("text", self.text_panel),
                           ("elements", self.elements_panel),
                           ("transitions", self.transitions_panel),
                           ("effects", self.effects_panel),
                           ("subtitles", self.subtitles_panel),
                           ("finish", self.finish_panel)):
            self._side_index[key] = self.side.addWidget(panel)
        body.addWidget(self._build_rail())
        # volet, aperçu et inspecteur : largeurs réglables en faisant glisser les séparations
        self.panes = QSplitter(Qt.Orientation.Horizontal)
        self.panes.setChildrenCollapsible(False)
        self.panes.setHandleWidth(6)
        self.panes.addWidget(self.side)
        body.addWidget(self.panes, 1)
        self._engine_factory = engine_factory
        self.player = Player(engine_factory, self)
        self.preview = PreviewPanel(self.player, preview_quality)
        self.preview.compare_button.toggled.connect(lambda _on: self._schedule_reload())
        center = QWidget()
        column = QVBoxLayout(center)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.fit_banner = FitBanner()
        self.fit_banner.accepted.connect(lambda media_id: self.fit_canvas(media_id))
        column.addWidget(self.fit_banner)
        column.addWidget(self.preview, 1)
        self.panes.addWidget(center)
        self._center = center
        center.installEventFilter(self)
        self.inspector = Inspector(self.controller, self.modules)
        self.inspector.freezeRequested.connect(self.freeze_frame)
        self.inspector.playhead = self._playhead
        self.inspector.seekRequested.connect(self.player.seek)
        self.inspector.scopesRequested.connect(self.open_scopes)
        self.inspector.formatRequested.connect(self.change_format)
        self.scopes: ScopesWindow | None = None
        self._scope_timer = QTimer(self)
        self._scope_timer.setSingleShot(True)
        self._scope_timer.setInterval(150)  # scopes recalculés au plus ~7 fois par seconde
        self._scope_timer.timeout.connect(self._update_scopes)
        self.subtitles_panel.seekRequested.connect(self.player.seek)
        self.subtitles_panel.autoRequested.connect(self.auto_subtitles)
        # colonne de l'inspecteur épinglé (en-tête « Réglages » + bouton pour le détacher)
        self.inspector_column = QWidget()
        cl = QVBoxLayout(self.inspector_column)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        self._column_layout = cl
        cl.addWidget(self.inspector, 1)
        self.panes.addWidget(self.inspector_column)
        self.panes.setStretchFactor(0, 0)
        self.panes.setStretchFactor(1, 1)
        self.panes.setStretchFactor(2, 0)
        self.panes.setSizes([SIDE_WIDTH, 800, INSPECTOR_WIDTH])
        self.panes.splitterMoved.connect(self._panes_moved)
        # inspecteur escamotable : un volet ouvert à la demande, l'aperçu se resserre à côté ;
        # épinglé, il garde sa colonne à droite
        self.inspector_pinned = True
        self.inspector_width = INSPECTOR_WIDTH
        self.drawer = QFrame(top)
        self.drawer.setObjectName("InspectorDrawer")
        dl = QVBoxLayout(self.drawer)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(0)
        self._drawer_layout = dl
        self.drawer.hide()
        self.inspector.thumbnail_for = self.thumbnails.get
        self.pin_button = self.inspector.pin_button
        self.unpin_button = self.inspector.unpin_button
        self.pin_button.clicked.connect(lambda: self.set_inspector_pinned(True))
        self.unpin_button.clicked.connect(lambda: self.set_inspector_pinned(False))
        self.inspector.close_button.clicked.connect(lambda: self.show_inspector(False))
        top.installEventFilter(self)
        self.effects_panel.set_modules(self.modules)
        self.effects_panel.addRequested.connect(self.open_apply)
        self.graphics_panel.set_graphics(self.module_manager.graphics())
        self.graphics_panel.graphicRequested.connect(self.insert_graphic)
        self.graphics_panel.logoRequested.connect(self.insert_logo)
        self.elements_panel.animatedRequested.connect(self.insert_animated)
        self.brand = None
        self.transitions_panel.set_module_transitions(self.module_manager.transitions())

        self.timeline = TimelinePanel(self.controller, self.thumbnails.get, self.waveforms.get)
        self.timeline.view.badge_provider = self.modules.badges
        self.timeline.view.applyRequested.connect(self.open_apply)
        self.timeline.view.clipActivated.connect(lambda _id: self.show_inspector(True))
        self.timeline.view.filesDropped.connect(self.drop_on_timeline)
        self.timeline.view.empty.importRequested.connect(self.choose_files_for_timeline)
        self.timeline.view.empty.recordRequested.connect(self.open_recorder)
        self.timeline.voiceOverRequested.connect(self._voice_over_clicked)
        self.timeline.importRequested.connect(self.choose_files_for_timeline)
        self.timeline.titleRequested.connect(lambda: self.show_side("text"))
        self.timeline.effectsRequested.connect(lambda: self.show_side("effects"))
        self.timeline.settingsRequested.connect(self.show_settings)
        self.settings_button = self.timeline.settings_button
        self.settings_button.clicked.connect(lambda on: self.show_inspector(on))
        self.timeline.mergeRequested.connect(self.merge_selected)
        self.timeline.maximizeToggled.connect(self.set_timeline_maximized)
        self.timeline.detachToggled.connect(self.set_timeline_detached)
        self._top = top
        self._timeline_window: TimelineWindow | None = None
        self._timeline_sizes: list[int] | None = None
        self._detached_hint = QFrame()
        hint_layout = QHBoxLayout(self._detached_hint)
        hint_layout.setContentsMargins(16, 8, 16, 8)
        hint_layout.addWidget(label(_("La timeline est ouverte dans une fenêtre séparée."),
                                    "muted"))
        hint_layout.addStretch()
        back = button(_("Remettre ici"), "secondary", "panel-bottom")
        back.clicked.connect(lambda: self.timeline.set_detached(False))
        hint_layout.addWidget(back)
        self._detached_hint.setVisible(False)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self._splitter = splitter
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(1)
        splitter.addWidget(top)
        splitter.addWidget(self.timeline)
        splitter.addWidget(self._detached_hint)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([565, 275])
        splitter.splitterMoved.connect(self._splitter_moved)
        root.addWidget(splitter, 1)

        self.importer = MediaImporter(cache, self)
        self.importer.finished.connect(self._on_imported)
        self.importer.thumbnailReady.connect(self._on_thumbnail)
        self.importer.waveformReady.connect(self._on_waveform)
        self.importer.proxyReady.connect(self._on_proxy)
        self.importer.copyProgress.connect(self._on_copy_progress)
        self.importer.gathered.connect(self._on_gathered)
        self._copies: dict[str, float] = {}  # fichier d'origine → avancement de la copie
        self._gathering: dict[str, tuple[str, bool]] = {}  # média → (source, reliaison)
        self.media_panel.importRequested.connect(self.choose_files)
        self.audio_panel.importRequested.connect(self.choose_sounds)
        self.audio_panel.voiceOverRequested.connect(self._voice_over_clicked)
        self.audio_panel.addRequested.connect(self.add_to_timeline)
        self.audio_panel.cutTailRequested.connect(self.timeline.view.cut_sound_tail)
        self.media_panel.mediaSelected.connect(self._on_media_selected)
        self.media_panel.removeRequested.connect(self.remove_media)
        self.media_panel.removeManyRequested.connect(self.remove_medias)
        self.media_panel.addToTimelineRequested.connect(self.add_to_timeline)
        self.media_panel.addManyRequested.connect(self.add_many_to_timeline)
        self.media_panel.categoryRequested.connect(self.set_media_category)
        self.media_panel.editRequested.connect(self.edit_media)
        self.media_panel.fitCanvasRequested.connect(self.confirm_fit_canvas)
        QApplication.instance().applicationStateChanged.connect(self._app_state_changed)
        self.media_panel.relinkRequested.connect(self.relink)
        self.media_panel.relinkAllRequested.connect(self.relink_first_missing)
        self.media_panel.libraryRequested.connect(self.open_library)
        self.media_panel.generateRequested.connect(self.open_generator)
        self.library_provider = lambda: []  # fourni par la fenêtre principale
        self.thumbnail_provider = lambda path: None
        self._media_edits: dict[str, tuple[str, str, Path]] = {}  # clé → (média, mode, fichier)

        self.text_panel.addRequested.connect(self.add_text)
        self.transitions_panel.applyRequested.connect(self.add_transition)
        self.controller.changed.connect(self._on_project_changed)
        self.controller.liveChanged.connect(self._on_live_change)
        self.controller.selectionChanged.connect(self._on_clip_selected)
        self.controller.transitionSelected.connect(self._on_transition_selected)
        self.preview.canvas.boxChanged.connect(self._on_preview_box)
        self.preview.canvas.dragFinished.connect(self._on_drag_finished)
        self.preview.canvas.drag_images = self._drag_images
        self._drag_origin: tuple | None = None
        self.controller.historyChanged.connect(self._update_history_buttons)
        self.toast = Toast(self)
        self._tour: Tour | None = None
        self.controller.undone.connect(
            lambda name: self.toast.show_message(_("Annulé : {action}").format(action=name)))
        self.controller.redone.connect(
            lambda name: self.toast.show_message(_("Rétabli : {action}").format(action=name)))
        self.controller.error.connect(
            lambda msg: QMessageBox.information(self, _("Action impossible"), _(msg)))
        self.timeline.view.seekRequested.connect(self.player.seek)
        self.player.frameReady.connect(self._on_frame)
        # Limite les mises à jour de l'aperçu pendant un réglage (sans attendre la fin du
        # geste : l'aperçu suit le curseur ou la souris).
        self._load_timer = QTimer(self)
        self._load_timer.setSingleShot(True)
        self._load_timer.setInterval(30)
        self._load_timer.timeout.connect(self._reload_player)

        self._export_job = None
        self._master_analysis = None  # dernière analyse de la finition pro
        self._export_settings: ExportSettings | None = None
        self._export_started = 0.0
        self._notify_export = True  # message de fin (désactivé par les tests)
        self._hardware = False  # accélération matérielle proposée par défaut
        self.use_proxies = True  # proxys des vidéos 4K pour l'aperçu (F-MED-05)
        self._recorder: Recorder | None = None
        self._record_bar: RecordingBar | None = None
        # périphériques et méthode de capture découverts en tâche de fond : l'enregistreur
        # s'ouvre et démarre ensuite sans attendre
        recorder_module.warm_up()
        self._record_timer = QTimer(self)
        self._record_timer.setInterval(250)
        self._record_timer.timeout.connect(self._poll_recording)
        self._export_timer = QTimer(self)
        self._export_timer.setInterval(250)
        self._export_timer.timeout.connect(self._poll_export)

        self.autosave = True  # sinon : enregistrement par Ctrl+S, question à la fermeture
        self.backup_every = 120.0  # secondes entre deux copies de sauvegarde
        self._dirty = False
        self.notifications = None  # montar.core.notifications.Notifications
        self._voice_pending: dict[str, tuple[int, int]] = {}  # fichier → (début, rognage)
        # fichier → (début, sous la vidéo, logo du kit de marque)
        self._overlay_pending: dict[str, tuple[int, bool, bool]] = {}
        self._timeline_pending: list[str] = []  # fichiers déposés sur la timeline
        self._freeze_pending: dict[str, tuple[str, int]] = {}  # fichier → (clip, image)
        # enregistrement avec webcam : fichier de la webcam → (écran, informations) ; l'écran
        # importé attend sa webcam
        self._recording_pending: dict[str, tuple[str, dict]] = {}
        self._recording_screens: dict[str, tuple | None] = {}
        self._merge_pending: dict[str, list[str]] = {}  # rendu → clips qu'il remplace
        self._merge_job: list[str] | None = None  # clips en cours d'unification
        self._animated_job: tuple[str, int] | None = None  # effet animé : (fichier, début)
        self._recording_job = False  # fond de la webcam en cours de traitement
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(800)
        self._save_timer.timeout.connect(self.save)

        self.modules.jobs.changed.connect(self._update_jobs)
        self.modules.jobs.finished.connect(self._on_job_finished)
        self._modules_listener = self._on_modules_changed
        self.module_manager.listeners.append(self._modules_listener)

        self._install_shortcuts()
        self.busy = BusyOverlay(self)
        self.busy.cancelRequested.connect(self._cancel_jobs)
        self._load_project_media()
        self._gather_media()
        self._refresh_header()
        self._update_history_buttons()
        self.preview.set_canvas(*project.canvas_size)
        # projet déjà commencé : pas de proposition d'adapter le format
        self.fit_banner.offered = any(not c.is_text for c in project.clips)
        self.inspector.show_project(project)
        self._reload_player()

    # --- construction -------------------------------------------------------

    def _build_header(self) -> QWidget:
        """En-tête : projet à gauche, étapes de montage au milieu, sortie à droite."""
        header = QFrame()
        header.setObjectName("EditorHeader")
        header.setFixedHeight(56)
        outer = QGridLayout(header)
        outer.setContentsMargins(8, 0, 14, 0)
        outer.setHorizontalSpacing(8)
        outer.setColumnStretch(0, 1)
        outer.setColumnStretch(2, 1)
        self._header_left, self._header_right = QWidget(), QWidget()
        layout = QHBoxLayout(self._header_left)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        home = button("", "ghost", "arrow-left", tooltip=_("Retour aux projets"))
        home.setAccessibleName(_("Projets"))
        home.setMinimumHeight(36)
        home.clicked.connect(self.backRequested)
        self.home_button = home
        layout.addWidget(home)

        self.title_edit = QLineEdit()
        self.title_edit.setProperty("variant", "title")
        # jamais pris par défaut : les raccourcis d'une lettre iraient dans le nom du projet
        self.title_edit.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.title_edit.textChanged.connect(self._fit_title)
        self.title_edit.editingFinished.connect(self._rename)
        layout.addWidget(self.title_edit)
        self.save_pill = label("", "small")
        self.save_pill.setToolTip(_("Le projet s'enregistre à chaque modification"))
        layout.addWidget(self.save_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self.jobs_box = QWidget()
        jl = QHBoxLayout(self.jobs_box)
        jl.setContentsMargins(12, 0, 0, 0)
        jl.setSpacing(6)
        self.jobs_label = label("", "small")
        self.jobs_bar = QProgressBar()
        self.jobs_bar.setRange(0, 100)
        self.jobs_bar.setFixedWidth(110)
        self.jobs_bar.setTextVisible(False)
        self.jobs_bar.setFixedHeight(6)
        jl.addWidget(self.jobs_label)
        jl.addWidget(self.jobs_bar)
        self.jobs_box.setVisible(False)
        layout.addWidget(self.jobs_box)
        self.failed_box = QWidget()
        fl = QHBoxLayout(self.failed_box)
        fl.setContentsMargins(12, 0, 0, 0)
        fl.setSpacing(6)
        self.failed_label = label("", "small")
        self.failed_label.setStyleSheet("color: #B4452F;")
        self.retry_button = button(_("Relancer"), "secondary", "rotate-cw")
        self.retry_button.clicked.connect(self._retry_jobs)
        fl.addWidget(self.failed_label)
        fl.addWidget(self.retry_button)
        self.failed_box.setVisible(False)
        layout.addWidget(self.failed_box)
        outer.addWidget(self._header_left, 0, 0, Qt.AlignmentFlag.AlignLeft)
        self.step_bar = StepBar()
        self.step_bar.changed.connect(self.set_step)
        outer.addWidget(self.step_bar, 0, 1, Qt.AlignmentFlag.AlignCenter)
        layout = QHBoxLayout(self._header_right)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.undo_button = button("", "ghost", "undo-2")
        self.redo_button = button("", "ghost", "redo-2")
        self.undo_button.clicked.connect(self.controller.undo)
        self.redo_button.clicked.connect(self.controller.redo)
        layout.addWidget(self.undo_button)
        layout.addWidget(self.redo_button)
        self.project_button = button("", "ghost", "ellipsis", tooltip=_("Projet"))
        menu = QMenu(self.project_button)
        menu.addAction(_("Enregistrer (Ctrl+S)"), self.save)
        menu.addAction(_("Enregistrer sous…"), self.save_as)
        menu.addAction(_("Enregistrer comme modèle…"), self.save_as_template)
        menu.addAction(_("Ouvrir le dossier du projet"), self._open_project_folder)
        menu.addSeparator()
        menu.addAction(_("Raccourcis clavier (?)"), self.show_shortcuts)
        menu.addAction(_("Revoir la visite guidée"), self.start_tour)
        self.project_button.setMenu(menu)
        layout.addWidget(self.project_button)
        layout.addSpacing(6)
        self.finition_button = button(_("Finition"), "secondary", "sparkles",
                                      tooltip=_("Étalonnage et mastering de tout le projet"))
        self.finition_button.setMinimumHeight(38)
        self.finition_button.clicked.connect(self.open_finition)
        layout.addWidget(self.finition_button)
        self.export_button = button(_("Exporter"), "primary", "download",
                                    tooltip=_("Exporter la vidéo (Ctrl+E)"))
        self.export_button.setMinimumHeight(38)
        self.export_button.clicked.connect(self.open_export)
        layout.addWidget(self.export_button)
        outer.addWidget(self._header_right, 0, 2, Qt.AlignmentFlag.AlignRight)
        return header

    def _fit_title(self, text: str) -> None:
        """Le champ du nom a la largeur du nom : l'état d'enregistrement le suit."""
        self.title_edit.ensurePolished()  # police du thème, pas celle par défaut
        width = self.title_edit.fontMetrics().horizontalAdvance(text) + 30
        self.title_edit.setFixedWidth(max(60, min(width, 220)))
        self._fit_header()

    def _build_rail(self) -> QWidget:
        rail = Rail()
        rail.setObjectName("Rail")
        rail.setFixedWidth(80)
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(4, 8, 4, 8)
        layout.setSpacing(3)
        self.rail_buttons: dict[str, QToolButton] = {}
        for key, text, icon in _RAIL:
            b = QToolButton()
            b.setText(_(text))
            b.setProperty("variant", "rail")
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            set_icon(b, icon, "ink", 20)
            if key == "record":
                b.setCheckable(False)
                b.setToolTip(_("Enregistrer l'écran"))
                b.clicked.connect(self.open_recorder)
            else:
                b.clicked.connect(lambda _=False, k=key: self._rail_clicked(k))
            b.setChecked(key == "media")
            layout.addWidget(b)
            self.rail_buttons[key] = b
        layout.addStretch()
        rail.buttons = self.rail_buttons
        return rail

    def _install_shortcuts(self) -> None:
        self._shortcuts: list[QShortcut] = []
        self.apply_shortcuts({})

    def _shortcut_actions(self) -> dict:
        tl = self.timeline
        return {
            "split": tl.split,
            "delete": lambda: tl.delete(ripple=False),
            "ripple_delete": lambda: tl.delete(ripple=True),
            "duplicate": tl.duplicate,
            "copy": tl.copy,
            "cut": tl.cut,
            "paste": tl.paste,
            "paste_settings": tl.paste_settings,
            "select_all": tl.view.select_all,
            "merge": tl.merge,
            "export": self.open_export,
            "save": self.save,
            "undo": self.controller.undo,
            "redo": self.controller.redo,
            "zoom_in": lambda: tl.view.set_zoom(tl.view.pps * 1.5),
            "zoom_out": lambda: tl.view.set_zoom(tl.view.pps / 1.5),
            "zoom_fit": tl.view.zoom_to_fit,
            "mark_in": tl.view.mark_in,
            "mark_out": tl.view.mark_out,
            "clear_range": tl.view.clear_range,
            "marker": tl.toggle_marker,
            "previous_marker": lambda: tl.go_to_marker(-1),
            "next_marker": lambda: tl.go_to_marker(1),
            "shortcuts_help": self.show_shortcuts,
            "inspector": self.toggle_inspector,
        }

    def apply_shortcuts(self, overrides: dict[str, str]) -> None:
        """Raccourcis clavier, avec les touches personnalisées des préférences (F-UX-07) ;
        ils marchent aussi dans la fenêtre séparée de la timeline."""
        self._shortcut_overrides = dict(overrides)
        for sc in self._shortcuts:
            sc.setEnabled(False)
            sc.setParent(None)
            sc.deleteLater()
        self._shortcuts = []
        actions = self._shortcut_actions()
        hosts: list[QWidget] = [self]
        if getattr(self, "_timeline_window", None) is not None:
            hosts.append(self._timeline_window)
            actions = {**actions, **self.preview.transport_actions()}
        for host in hosts:
            for action, slot in actions.items():
                if host is self and action in self.preview.transport_actions():
                    continue  # l'aperçu porte déjà ses touches de lecture
                for key in shortcuts.keys_for(overrides, action):
                    sc = QShortcut(QKeySequence(key), host)
                    sc.setContext(Qt.ShortcutContext.WindowShortcut)
                    sc.activated.connect(slot)
                    self._shortcuts.append(sc)
        self.preview.apply_shortcuts(overrides)

    # --- médias manquants ------------------------------------------------------------

    def _refresh_header(self) -> None:
        w, h = self.project.canvas_size
        self.title_edit.setText(self.project.name)
        self.title_edit.setToolTip(_("{w}×{h} · {fps} i/s").format(
            w=w, h=h, fps=self.project.fps))
        self._set_pill("saved")

    def _set_pill(self, state: str) -> None:
        """État du projet, à côté de son nom : discret quand tout est enregistré."""
        self.save_pill.setText({"saved": _("Enregistré"), "saving": _("Enregistrement…"),
                                "dirty": _("Modifié — Ctrl+S")}[state])
        self.save_pill.setStyleSheet(
            "" if state == "saved" else "QLabel { color: #C46F17; font-weight: 600; }")
        self.save_pill.setProperty("state", state)

    # --- inspecteur escamotable -------------------------------------------------------

    def _panes_moved(self, *_args) -> None:
        sizes = self.panes.sizes()
        if self.inspector_pinned and sizes[2]:
            self.inspector_width = sizes[2]
        self._place_drawer()
        if sizes[0]:  # (volet replié : sa largeur est gardée pour la prochaine fois)
            self._side_width = sizes[0]
        self.panesResized.emit(self._side_width, self.inspector_width)

    def set_inspector_pinned(self, pinned: bool, notify: bool = True) -> None:
        """Épinglé : colonne fixe à droite (comme avant la 1.15). Sinon : volet ouvert à
        la demande à côté de l'aperçu, qui reprend toute la place une fois le volet fermé."""
        was_open = self.drawer.isVisible()
        self.inspector_pinned = pinned
        if pinned:
            self._drawer_layout.removeWidget(self.inspector)
            self._column_layout.addWidget(self.inspector, 1)
            self.drawer.hide()
            self.inspector_column.show()
            sizes = self.panes.sizes()
            total = sum(sizes)
            self.panes.setSizes([sizes[0], max(200, total - sizes[0] - self.inspector_width),
                                 self.inspector_width])
            self.inspector.show()
        else:
            self._column_layout.removeWidget(self.inspector)
            self._drawer_layout.addWidget(self.inspector, 1)
            self.inspector_column.hide()
            self.drawer.setVisible(was_open)
        self._place_drawer()
        self.timeline.set_has_drawer(not pinned)
        self.settings_button.setChecked(not pinned and self.drawer.isVisible())
        self.inspector.set_pinned(pinned)
        if notify:
            self.inspectorPinned.emit(pinned)

    def show_inspector(self, on: bool = True) -> None:
        if self.inspector_pinned:
            return
        self._make_room(on)
        self.drawer.setVisible(on)
        self.settings_button.setChecked(on)
        self._place_drawer()
        self._update_compare()
        if on:
            self.drawer.raise_()

    def _make_room(self, on: bool) -> None:
        """Fenêtre étroite : le volet de gauche se replie le temps des réglages."""
        if on and self.drawer.isHidden() and not self.side.isHidden() and \
                self._center.width() - self.preview.minimumSizeHint().width() \
                < INSPECTOR_MIN_WIDTH:
            self.fold_side(True)
            self._auto_folded = True
        elif not on and self._auto_folded:
            self.fold_side(False)
            self.show_side(next(k for k, i in self._side_index.items()
                                if i == self.side.currentIndex()))

    def toggle_inspector(self) -> None:
        """Touche Tab : ouvre ou ferme les réglages ; dans un champ de saisie, Tab garde
        son rôle (passer au champ suivant)."""
        from PyQt6.QtWidgets import QAbstractSpinBox, QApplication, QLineEdit, QTextEdit

        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QAbstractSpinBox, QTextEdit)):
            focus.focusNextChild() if hasattr(focus, "focusNextChild") else None
            return
        if self.inspector_pinned:
            return
        self.show_inspector(not self.drawer.isVisible())

    def _update_compare(self) -> None:
        """« Avant / après » : seulement si le clip choisi a des réglages de couleur."""
        self.preview.set_comparable(has_look(self.controller.selected_clip()))

    def _place_drawer(self) -> None:
        """Volet des réglages à droite ; l'aperçu lui laisse la place (image entière, volume
        et plein écran restent visibles), sans descendre sous sa largeur minimale."""
        layout = self._center.layout()
        if self.drawer.isHidden():
            layout.setContentsMargins(0, 0, 0, 0)
            return
        top = self._top if hasattr(self, "_top") else self.drawer.parentWidget()
        width = min(max(INSPECTOR_MIN_WIDTH, self.inspector_width), max(260, top.width() // 2))
        room = self._center.width() - self.preview.minimumSizeHint().width()
        if room >= INSPECTOR_MIN_WIDTH:
            width = min(width, room)
        layout.setContentsMargins(0, 0, max(0, min(width, room)), 0)
        self.drawer.setGeometry(top.width() - width, 0, width, top.height())

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Resize and hasattr(self, "_top") \
                and obj in (self._top, self._center) and self.drawer.isVisible():
            self._place_drawer()
        return super().eventFilter(obj, event)

    def show_shortcuts(self) -> None:
        ShortcutsSheet(getattr(self, "_shortcut_overrides", {}), self).exec()

    def start_tour(self) -> Tour:
        """Visite guidée : importer, glisser sur la timeline, exporter."""
        if self._tour is not None:
            self._tour.close_tour()
        targets = (lambda: self.media_panel.import_button,
                   lambda: self.timeline.view,
                   lambda: self.export_button)
        steps = [(t, title, text)
                 for t, (title, text) in zip(targets, TOUR_STEPS, strict=True)]
        self.show_side("media")
        self._tour = Tour(self, steps)
        self._tour.finished.connect(self._tour_finished)
        self._tour.start()
        return self._tour

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.timeline.view.setFocus()

    def _tour_finished(self) -> None:
        self._tour = None
        self.tourFinished.emit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_header()
        self._share_height()
        if self._tour is not None:
            self._tour.reposition()

    def _update_history_buttons(self) -> None:
        history = self.controller.history
        self.undo_button.setEnabled(history.can_undo)
        self.redo_button.setEnabled(history.can_redo)
        undo, redo = history.undo_label(), history.redo_label()
        self.undo_button.setToolTip(_("Annuler : {action} (Ctrl+Z)").format(action=undo)
                                    if undo else _("Annuler (Ctrl+Z)"))
        self.redo_button.setToolTip(_("Rétablir : {action} (Ctrl+Maj+Z)").format(action=redo)
                                    if redo else _("Rétablir (Ctrl+Maj+Z)"))

    def _rename(self) -> None:
        name = self.title_edit.text().strip()
        if name and name != self.project.name:
            self.project.name = name
            self.mark_dirty()
        elif not name:
            self.title_edit.setText(self.project.name)

    def mark_dirty(self) -> None:
        self._dirty = True
        if self.autosave:
            self._save_timer.start()
        self._set_pill("saving" if self.autosave else "dirty")

    def save_as(self) -> None:
        name, ok = QInputDialog.getText(self, _("Enregistrer sous"),
                                        _("Nom de la copie du projet :"),
                                        text=_("{name} (copie)").format(name=self.project.name))
        if ok and name.strip() and self.save():
            self.saveAsRequested.emit(name.strip())

    def save_as_template(self) -> None:
        name, ok = QInputDialog.getText(self, _("Enregistrer comme modèle"),
                                        _("Nom du modèle :"), text=self.project.name)
        if ok and name.strip() and self.save():
            self.saveTemplateRequested.emit(name.strip())

    def _open_project_folder(self) -> None:
        if self.project.path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.project.path.parent)))

    def save(self) -> bool:
        self._save_timer.stop()
        try:
            path = self.project.save()
            backup(self.project, every=self.backup_every)
        except (OSError, ProjectError) as exc:
            QMessageBox.warning(self, _("Enregistrement impossible"), str(exc))
            return False
        self._dirty = False
        self._refresh_header()
        self.saved.emit(path)
        return True

    @property
    def dirty(self) -> bool:
        return self._dirty

    def confirm_close(self) -> bool:
        """Prévient si un export est en cours et, sans sauvegarde automatique, propose
        d'enregistrer les modifications ; False si l'utilisateur annule la fermeture."""
        job = self._export_job
        if job is not None and not job.finished:
            answer = QMessageBox.question(
                self, _("Export en cours"),
                _("Un export ou un calcul est en cours ({percent} %). Le fermer maintenant "
                  "l'annule et aucun fichier ne sera produit.\n\nFermer quand même ?").format(
                      percent=round(job.progress * 100)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return False
        if self.autosave or not self._dirty:
            return True
        answer = QMessageBox.question(
            self, _("Modifications non enregistrées"),
            _("Enregistrer les modifications de « {name} » ?").format(name=self.project.name),
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        if answer == QMessageBox.StandardButton.Discard:
            self._save_timer.stop()
            self._dirty = False
            return True
        return False

    # --- timeline agrandie ou détachée ------------------------------------------------------

    def set_timeline_maximized(self, on: bool) -> None:
        """La timeline occupe tout l'écran de montage (aperçu et panneaux masqués)."""
        if on == self._top.isHidden() or self._timeline_window is not None:
            return
        if on:
            self._timeline_sizes = self._splitter.sizes()
        self._top.setVisible(not on)
        if not on and self._timeline_sizes:
            self._splitter.setSizes(self._timeline_sizes)
        self.timeline.set_maximized(on)

    def set_timeline_detached(self, on: bool) -> None:
        """Timeline dans sa propre fenêtre (travail sur deux écrans) ou de retour ici."""
        if on == (self._timeline_window is not None):
            return
        if on:
            self.set_timeline_maximized(False)
            self._timeline_sizes = self._splitter.sizes()
            window = TimelineWindow(self, self.project.name)
            window.closed.connect(self._timeline_window_closed)
            window.hold(self.timeline)
            self._timeline_window = window
            self._detached_hint.setVisible(True)
            self.apply_shortcuts(self._shortcut_overrides)
            window.show()
        else:
            window, self._timeline_window = self._timeline_window, None
            self._splitter.insertWidget(1, self.timeline)
            self.timeline.show()
            self._detached_hint.setVisible(False)
            if self._timeline_sizes:
                self._splitter.setSizes(self._timeline_sizes)
            self.apply_shortcuts(self._shortcut_overrides)
            window.closed.disconnect(self._timeline_window_closed)
            window.close()
            window.deleteLater()
        self.timeline.set_detached(on)

    def _timeline_window_closed(self) -> None:
        if self._timeline_window is not None:
            self.timeline.set_detached(False)

    def close_project(self) -> bool:
        """Enregistre si nécessaire et arrête la lecture ; False si l'enregistrement a échoué."""
        if self._timeline_window is not None:
            self.set_timeline_detached(False)
        ok = self.save() if self._save_timer.isActive() else True
        if self._modules_listener in self.module_manager.listeners:
            self.module_manager.listeners.remove(self._modules_listener)
        self.modules.jobs.cancel_all()
        if self._recorder is not None:
            self.stop_recording()
        if self._export_job is not None:
            self._export_job.cancel()
            self._export_job.wait(10)
            self._export_job = None
        self.player.shutdown()
        self.importer.wait(5000)
        return ok

    def show_side(self, key: str) -> None:
        """Affiche un panneau du rail ; « filters » et « graphics » (anciens panneaux)
        ouvrent le panneau Éléments."""
        if key in ("filters", "graphics"):
            if key == "filters":
                self.elements_panel.expand("filters")
            key = "elements"
        for name, b in self.rail_buttons.items():
            b.setChecked(name == key)
        self.side.setCurrentIndex(self._side_index[key])
        self.fold_side(False)

    def _rail_clicked(self, key: str) -> None:
        """Un second clic sur le panneau ouvert le replie : l'aperçu prend la place."""
        if self.side.currentIndex() == self._side_index[key] and not self.side.isHidden():
            self.fold_side(True)
        else:
            self.show_side(key)

    def fold_side(self, on: bool) -> None:
        self._auto_folded = False
        if on == self.side.isHidden():
            return
        sizes = self.panes.sizes()
        if on:
            self._side_width = sizes[0]
            self.side.hide()
            for b in self.rail_buttons.values():
                b.setChecked(False)
        else:
            self.side.show()
            self.panes.setSizes([self._side_width, max(200, sizes[0] + sizes[1]
                                                       - self._side_width), sizes[2]])
        self._place_drawer()

    def _text_image(self, clip, width: int, height: int) -> str:
        return text_image_path(self._cache, clip, width, height)

    def _text_sequence(self, clip, width: int, height: int) -> list[tuple[str, int]]:
        return typing_sequence(self._cache, clip, width, height, self.project.fps)

    def _reload_player(self) -> None:
        self._load_timer.stop()
        spec = timeline_spec(self.project, self._text_image, self.modules.hook,
                             transition_hook=self.modules.transition_hook,
                             text_sequence=self._text_sequence, proxy=self._proxy_for)
        clip = self.controller.selected_clip()
        if self.preview.compare_button.isChecked() and clip is not None:
            spec = without_look(spec, clip.id)
        m = self.project.mastering
        if m.enabled and m.preview:  # finition vue et écoutée dans l'aperçu
            gain = self._master_analysis.gain_db if self._master_analysis else 0.0
            spec = apply_master(spec, m, gain_db=gain, lut=lut_path(self.project, m.video.lut))
        self.player.load(spec)

    # --- modules -------------------------------------------------------------------------

    def _is_visual(self, clip) -> bool:
        media = self.project.find_media(clip.media_id) if clip.media_id else None
        return (media is not None and media.kind in ("video", "image")
                and self.controller.timeline.track(clip.track_id).kind == "video")

    def _has_sound(self, clip) -> bool:
        media = self.project.find_media(clip.media_id) if clip.media_id else None
        return media is not None and media.kind in ("video", "audio") and media.has_audio

    def open_apply(self, clip_id: str) -> None:
        """« Appliquer un effet ou un module… » sur le clip (ou sa plage sélectionnée)."""
        clip = self.controller.timeline.clip(clip_id)
        actions = actions_for(clip, self._is_visual(clip), self.modules, self._has_sound(clip))
        view = self.timeline.view
        found = view.valid_range()
        on_range = found is not None and found[0].id == clip_id
        name = (clip.text.content.split("\n")[0] if clip.is_text else
                self.project.find_media(clip.media_id).name)
        fps = self.project.fps
        if on_range:
            target = _("Sur la plage {a} → {b} de « {name} »").format(
                a=frames_to_timecode(found[1], fps), b=frames_to_timecode(found[2], fps),
                name=name)
        else:
            target = _("Sur le clip « {name} »").format(name=name)
        if not actions:
            QMessageBox.information(self, _("Appliquer un effet ou un module"),
                                    _("Aucun effet ni module ne s'applique à ce clip."))
            return
        dialog = ApplyEffectDialog(actions, target, self)
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.chosen is None:
            return
        self.apply_action(dialog.chosen, clip_id)

    def apply_action(self, action: ApplyAction, clip_id: str) -> None:
        clip = self.controller.timeline.clip(clip_id)
        if action.kind == "tool":
            self.modules.run_tool(action.module_id, action.tool, clip)  # gère la plage
            return
        view = self.timeline.view
        found = view.valid_range()
        if found is not None and found[0].id == clip_id and \
                (found[1], found[2]) != (clip.start, clip.end):
            view.isolate_range()  # l'effet ne porte que sur la plage
            clip = self.controller.selected_clip() or clip
        defaults = None
        if action.kind in ("module_effect", "audio_effect"):
            effects = self.module_manager.effects() + self.module_manager.audio_effects()
            found_effect = next((e for _m, e in effects if e.id == action.key), None)
            defaults = found_effect.defaults() if found_effect else {}
        self.controller.edit_clip(action.title, clip.id, apply_change(action, defaults))
        self.controller.select(clip.id)
        self.show_side("filters" if action.kind == "preset" else "effects")

    def _update_jobs(self) -> None:
        """Calculs longs (module, export) : fenêtre d'avancement qui bloque le projet ;
        copies de médias : petit indicateur dans l'en-tête."""
        modules = self.modules.jobs.summary()
        job = getattr(self, "_export_job", None)
        busy = None
        if job is not None:
            name = Path(self._export_settings.path).name if self._export_settings else ""
            title = _("Export de {name}").format(name=name)
            phase = getattr(job, "phase", "")
            if self._merge_job is not None:
                title = _("Unification des clips")
            elif self._animated_job is not None:
                title = _("Préparation de l'effet animé")
            elif self._recording_job:
                title = _("Détourage de la webcam") if phase == "masks" else \
                    _("Préparation de la webcam")
                phase = ""
            if phase:  # export avec la finition : étape en cours
                title += " — " + {"analyse": _("1. Analyse du projet"),
                                   "render": _("2. Rendu avec finition"),
                                   "check": _("3. Vérification du fichier")}.get(phase, "")
            busy = (title, job.progress,
                    remaining_text(time.monotonic() - self._export_started, job.progress))
        elif modules is not None:
            title, ratio = modules
            busy = (_("{title} : calcul en cours").format(title=title), ratio,
                    remaining_text(self.modules.jobs.elapsed(), ratio))
        overlay = getattr(self, "busy", None)
        if overlay is not None:
            if busy is not None:
                overlay.show_progress(*busy)
            elif overlay.isVisible():
                overlay.hide()
            self._set_shortcuts_enabled(busy is None)
        copying = getattr(self, "_copies", None)
        importer = getattr(self, "importer", None)
        proxies = importer.pending_proxies if importer is not None else 0
        self.jobs_box.setVisible(bool(copying) or bool(proxies))
        if not copying and proxies:  # durée inconnue : barre animée
            self.jobs_label.setText(_("Préparation des proxys 4K ({n})").format(n=proxies))
            self.jobs_bar.setRange(0, 0)
        if copying:
            self.jobs_bar.setRange(0, 100)
            ratio = sum(copying.values()) / len(copying)
            title = (_("Copie des médias ({n})").format(n=len(copying)) if len(copying) > 1
                     else _("Copie des médias"))
            self.jobs_label.setText(_("{title} : {p} %").format(title=title,
                                                                p=round(ratio * 100)))
            self.jobs_bar.setValue(round(ratio * 100))
        failure = self.modules.jobs.failure_summary() if busy is None else None
        self.failed_box.setVisible(failure is not None)
        if failure is not None:
            title, cancelled = failure
            text = _("{title} annulé") if cancelled else _("{title} : échec")
            self.failed_label.setText(text.format(title=title))

    def _set_shortcuts_enabled(self, enabled: bool) -> None:
        for shortcut in self.findChildren(QShortcut):
            shortcut.setEnabled(enabled)

    def _cancel_jobs(self) -> None:
        if self._export_job is not None:
            self._export_job.cancel()
        else:
            self.modules.jobs.cancel()

    # --- notifications ----------------------------------------------------------------------

    def set_notifications(self, notifications) -> None:
        """Cloche dans l'en-tête ; les fins d'export et les échecs y sont signalés."""
        from montar.ui.notifications import NotificationButton

        self.notifications = notifications
        self.bell = NotificationButton(notifications)
        layout = self.export_button.parentWidget().layout()
        layout.insertWidget(layout.indexOf(self.export_button), self.bell)

    def notify(self, title: str, text: str = "", kind: str = "info", path: str = "") -> None:
        if self.notifications is not None:
            self.notifications.add(title, text, kind, path)

    # --- calculs en arrière-plan ----------------------------------------------------------

    def _retry_jobs(self) -> None:
        self.modules.jobs.retry()
        self._reload_player()  # les sources des modules relancent leur calcul

    def _on_job_finished(self, key: str, error: str) -> None:
        if key in self._media_edits:
            self._media_edit_done(key, error)
            return
        if error and error != CANCELLED:
            self.notify(_("Calcul en arrière-plan échoué"), error, "error")
            self.modules.error(_("Un calcul en arrière-plan a échoué :\n{e}").format(e=error))
        self._reload_player()  # le fichier pré-calculé remplace l'aperçu provisoire
        self.timeline.view.viewport().update()

    def _on_modules_changed(self) -> None:
        self._reload_player()
        self.timeline.view.viewport().update()
        self.effects_panel.rebuild_modules()
        self.transitions_panel.set_module_transitions(self.module_manager.transitions())
        self.graphics_panel.set_graphics(self.module_manager.graphics())
        self._on_clip_selected(self.controller.selected)

    # --- lecture et modifications ----------------------------------------------------------

    def _on_frame(self, _image, frame: int) -> None:
        if self.scopes is not None and self.scopes.isVisible() and \
                not self._scope_timer.isActive():
            self._scope_timer.start()
        self.timeline.set_playhead(frame, follow=self.player.playing)
        self._update_preview_selection()
        self.inspector.refresh_playhead()
        self.audio_panel.show_levels(frame, self.player.playing)

    def _playhead(self) -> int:
        return self.timeline.view.playhead

    def add_text(self, preset: str) -> None:
        style = preset_style(preset)
        playhead = self.timeline.view.playhead
        clip = self.controller.edit(_("Ajouter un texte"), lambda t: t.add_text(style, playhead))
        if clip is not None:
            self.controller.select(clip.id)

    def add_transition(self, kind: str) -> None:
        pair = self.transitions_panel.target()
        if pair is None:
            return
        left, right = pair[0].id, pair[1].id
        transition = self.controller.edit(_("Ajouter une transition"),
                                          lambda t: t.add_transition(left, right, kind))
        if transition is not None:
            self.controller.select_transition(transition.id)

    def _on_transition_selected(self, transition_id: str | None) -> None:
        transition = self.controller.selected_transition_obj()
        if transition is not None:
            self.media_panel.grid.clearSelection()
            self.inspector.show_transition(transition)
        elif self.controller.selected is None:
            self.inspector.show_project(self.project)
        self.timeline.view.viewport().update()

    def _schedule_reload(self) -> None:
        if self.preview.canvas.dragging:  # l'aperçu suit le glisser ; rendu au lâcher
            self._reload_after_drag = True
            return
        if not self._load_timer.isActive():
            self._load_timer.start()

    def _on_project_changed(self) -> None:
        self.preview.compare_button.setChecked(False)  # un réglage montre son effet
        self.mark_dirty()
        if tuple(self.preview.canvas.canvas_size) != self.project.canvas_size:
            self.preview.set_canvas(*self.project.canvas_size)  # format changé
            self.timeline.view.clear_caches()
            if self.controller.selected is None:
                self.inspector.show_project(self.project)
        self._offer_fit_canvas()
        # annuler recrée les médias : le panneau doit montrer les nouveaux objets
        media_ids = [(m.id, id(m)) for m in self.project.media]
        if media_ids != self._shown_media:
            self._shown_media = media_ids
            self.media_panel.set_media(self.project.visible_media(), self.thumbnails)
        self._update_used_media()
        self._schedule_reload()
        if self.controller.selected_transition:
            self._on_transition_selected(self.controller.selected_transition)
        else:
            self._on_clip_selected(self.controller.selected)
        self._update_preview_selection()

    # --- sélection ------------------------------------------------------------------

    def _on_media_selected(self, media: MediaItem | None) -> None:
        if media is not None:
            self.controller.select(None)
            self.inspector.show_media(media)
        elif self.controller.selected is None:
            self.inspector.show_project(self.project)

    def _on_clip_selected(self, clip_id: str | None) -> None:
        self._update_compare()
        self._update_preview_selection()
        clip = self.controller.selected_clip()
        if clip is None:
            if (clip_id is None and not self.media_panel.grid.selectedItems()
                    and self.controller.selected_transition is None):
                self.inspector.show_project(self.project)
            return
        media = self.project.find_media(clip.media_id)
        if media is None and not clip.is_text:
            return
        self.media_panel.grid.clearSelection()
        label_ = self.controller.timeline.track_labels().get(clip.track_id, "")
        self.inspector.show_clip(clip, media, label_, self.project.fps)

    def set_preview_quality(self, quality: str) -> None:
        self.preview.set_quality(quality)

    def apply_preferences(self, settings, opening: bool = False) -> None:
        """Préférences de l'utilisateur ; le magnétisme n'est réglé qu'à l'ouverture (il se
        change ensuite dans la barre de la timeline)."""
        self._hardware = settings.hardware_export
        if settings.proxies != self.use_proxies:
            self.use_proxies = settings.proxies
            for m in self.project.media:
                self._ensure_derived(m)
            self._schedule_reload()
        self.autosave = settings.autosave
        self.backup_every = settings.backup_minutes * 60.0
        if self.autosave and self._dirty:
            self._save_timer.start()
        self.apply_shortcuts(settings.shortcuts)
        view = self.timeline.view
        view.video_waveforms = settings.video_waveforms
        view.viewport().update()
        if opening:
            sizes = self.panes.sizes()
            total = sum(sizes) or 1500
            side = max(SIDE_MIN_WIDTH, settings.side_width)
            inspector = max(INSPECTOR_MIN_WIDTH, settings.inspector_width)
            self.inspector_width = inspector
            self.panes.setSizes([side, max(200, total - side - inspector), inspector])
            self.set_inspector_pinned(settings.inspector_pinned, notify=False)
            self.timeline.magnet.setChecked(settings.snap)
            self.preview.set_volume(settings.preview_volume)
            self.preview.set_safe_zone(settings.safe_zone)

    # --- glisser-déposer de fichiers -----------------------------------------------

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        files = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if files:
            self.import_files(files)
            event.acceptProposedAction()
