"""Native Qt shell following FastVideoCropper's widget and appearance patterns."""

import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict
from datetime import date
from fractions import Fraction
from functools import partial
from pathlib import Path
from string import Template
from time import monotonic

import pyqtgraph as pg
import qt_themes
from platformdirs import user_config_path
from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QObject,
    QProcess,
    QProcessEnvironment,
    QSettings,
    Qt,
    QTimer,
    QUrl,
)
from PySide6.QtGui import QAction, QDesktopServices, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGraphicsProxyWidget,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from . import APP_NAME, APP_VERSION, integrations
from .assembly import (
    Clip,
    RenderConfig,
    Source,
    clip_duration,
    clip_from_probe,
    column_arguments,
    composition_arguments,
    division_arguments,
    division_segment_arguments,
    division_segments,
    join_division_arguments,
    timeline_name,
    video_paths,
)
from .audio import normalization_filter, peak_measurement_arguments
from .classification import (
    BACKGROUND_LABELS,
    GPU_MODEL_ID,
    MODEL_FILE,
    MODEL_ID,
    WINDOW_SECONDS,
)
from .hardware import render_hardware
from .media_tasks import MediaCommand, MediaTask
from .music_runtime import model_cache_path
from .preview import Preview
from .settings import NoProfileSettings
from .styles.timeline import TimelineClipStyle, TimelineTrackStyle
from .three_column import AssemblyControls, AssemblyEditor, TimelineSegment
from .timeline import CLIP_HEIGHT, CLIP_Y_OFFSET, TRACK_HEIGHT, clip_spans, move_clips
from .updates import UpdateDialog


def timestamp(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class VideoSourceDialog(QFileDialog):
    def __init__(self, parent, directory):
        super().__init__(parent, "Add Videos", directory)
        self.setOption(QFileDialog.Option.DontUseNativeDialog)
        self.setFileMode(QFileDialog.FileMode.ExistingFiles)
        self.setNameFilter("Videos (*.mp4 *.mkv *.mov *.avi *.webm)")
        self.setLabelText(QFileDialog.DialogLabel.Accept, "Add")

    def accept(self):
        QDialog.accept(self)


class Application(QObject):
    def __init__(
        self,
        ffmpeg="ffmpeg",
        ffprobe="ffprobe",
        paths=(),
        launcher_module=integrations.APP_MODULE,
        no_profile=False,
        minimize=False,
    ):
        super().__init__()
        self.native_style = QApplication.style().objectName()
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.launcher_module = launcher_module
        if no_profile:
            self.settings = NoProfileSettings()
        else:
            self.settings = QSettings(
                str(user_config_path(APP_NAME, appauthor=False) / "settings.ini"),
                QSettings.Format.IniFormat,
            )
        self.clips = []
        self.missing_sources = set()
        self.failing_sources = set()
        self.pending = []
        self.loading = False
        self.running = False
        self.scan_stop_requested = False
        self.stop_requested = False
        self.selected_clip = None
        self.export_directory = None
        self.window = QMainWindow()
        self.window.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.window.resize(1280, 850)
        self.window.setAcceptDrops(True)
        self.window.installEventFilter(self)
        self.probing_paths = {}
        self.render_task = None
        self.normalizing_audio = False
        self.measurement_processes = {}
        self.normalization_cache = json.loads(self.settings.value("audio/measurements", "{}"))
        self.audio_gains = json.loads(self.settings.value("audio/gains", "{}"))
        self.audio_muted = set(json.loads(self.settings.value("audio/muted", "[]")))
        self.classification_cache = json.loads(self.settings.value("music/scores", "{}"))
        self.classifying_music = False
        self.classification_error_bytes = b""
        self.classification_process = QProcess(self)
        self.classification_process.readyReadStandardOutput.connect(self.read_classification)
        self.classification_process.readyReadStandardError.connect(self.read_classification)
        self.classification_process.finished.connect(self.classification_finished)
        self.classification_process.started.connect(
            lambda: self.stop_export() if self.stop_requested else None)
        self.classification_prepare_timer = QTimer(self.window)
        self.classification_prepare_timer.timeout.connect(self.prepare_classification)
        self.classification_timer = QTimer(self.window)
        self.classification_timer.setInterval(1000)
        self.classification_timer.timeout.connect(self.update_classification_progress)
        self.music_setup_process = QProcess(self)
        self.music_setup_process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.music_setup_process.readyReadStandardOutput.connect(self.read_music_setup)
        self.music_setup_process.finished.connect(self.music_setup_finished)
        self.replace_outputs = set()
        self.runtime_timer = QTimer(self.window)
        self.runtime_timer.setInterval(1000)
        self.runtime_timer.timeout.connect(self.update_runtime)
        self.build_ui()
        self.apply_appearance()
        if self.settings.contains("mainWindow/geometry"):
            self.window.restoreGeometry(self.settings.value("mainWindow/geometry"))
        if self.settings.contains("mainWindow/state"):
            self.window.restoreState(self.settings.value("mainWindow/state"), 1)
        saved_sources = self.settings.value("sources/paths", [], type=list)
        scanned = {}
        for index in range(self.settings.beginReadArray("sources/scanned")):
            self.settings.setArrayIndex(index)
            path = Path(self.settings.value("path"))
            scanned[path] = Clip(
                path,
                self.settings.value("duration", type=float),
                self.settings.value("width", type=float),
                self.settings.value("height", type=float),
                self.settings.value("has_audio", type=bool),
            )
        self.settings.endArray()
        self.clips = [
            scanned[Path(path)] if Path(path) in scanned else Source(Path(path))
            for path in saved_sources
        ]
        for assembler in self.assemblers:
            for index in range(self.settings.beginReadArray(f"{assembler.key}/timelines")):
                self.settings.setArrayIndex(index)
                assembler.tracks[index] = [
                    scanned[path]
                    for path in map(Path, self.settings.value("paths", type=list))
                    if path in scanned
                ]
            self.settings.endArray()
        if minimize:
            self.window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.window.setWindowState(self.window.windowState() | Qt.WindowState.WindowMinimized)
        self.refresh()
        if paths:
            self.add_paths(paths, initialize_project=not saved_sources)

    @property
    def assembler(self):
        return self.assembler_tabs.currentWidget()

    def build_ui(self):
        self.logo = QLabel()
        self.logo.setAccessibleName(APP_NAME)
        self.logo.setContentsMargins(4, 0, 4, 0)
        self.window.menuBar().setCornerWidget(self.logo, Qt.Corner.TopLeftCorner)
        file_menu = self.window.menuBar().addMenu("&File")
        self.open_action = QAction("&Add Videos...", self)
        self.open_action.setShortcut(QKeySequence.StandardKey.Open)
        self.open_action.triggered.connect(self.open_folder)
        file_menu.addAction(self.open_action)
        self.clear_action = file_menu.addAction("Clear assembly", self.clear)
        file_menu.addSeparator()
        file_menu.addAction("Exit", self.window.close)
        view_menu = self.window.menuBar().addMenu("&View")
        settings_menu = self.window.menuBar().addMenu("&Settings")
        appearance = settings_menu.addMenu("Appearance")
        appearance_widget = QWidget()
        appearance_layout = QVBoxLayout(appearance_widget)
        self.theme = QComboBox()
        self.theme.addItem("System", "")
        for theme in qt_themes.get_themes():
            self.theme.addItem(theme.replace("_", " ").title(), theme)
        self.theme.setCurrentIndex(
            self.theme.findData(self.settings.value("appearance/theme", ""))
        )
        self.icon = QComboBox()
        for path in sorted(Path(__file__).with_name("icons").glob("*.ico")):
            self.icon.addItem(path.stem.title(), path.stem)
        self.icon.setCurrentIndex(
            self.icon.findData(self.settings.value("appearance/icon", "violet"))
        )
        appearance_layout.addWidget(QLabel("Theme"))
        appearance_layout.addWidget(self.theme)
        appearance_layout.addWidget(QLabel("Application icon"))
        appearance_layout.addWidget(self.icon)
        apply = QPushButton("Apply")
        apply.clicked.connect(self.apply_appearance)
        appearance_layout.addWidget(apply)
        appearance_action = QWidgetAction(self.window)
        appearance_action.setDefaultWidget(appearance_widget)
        appearance.addAction(appearance_action)
        help_menu = self.window.menuBar().addMenu("&Help")
        self.update_action = help_menu.addAction("Check for Updates...", self.check_updates)
        help_menu.addAction("Install in File Explorer", self.install_explorer)

        library_widget = QWidget()
        library_layout = QVBoxLayout(library_widget)
        self.open_button = QPushButton("Add Videos")
        self.open_button.clicked.connect(self.open_folder)
        library_layout.addWidget(self.open_button)
        self.library = QTreeWidget()
        self.library.setAccessibleName("Source videos")
        self.library.setHeaderLabels(["Filename", "Aspect ratio"])
        self.library.setRootIsDecorated(False)
        self.library.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.library.setTextElideMode(Qt.TextElideMode.ElideRight)
        header = self.library.header()
        header.setStretchLastSection(False)
        header.setSectionsMovable(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.library.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.library.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.library.setAcceptDrops(True)
        self.library.viewport().setAcceptDrops(True)
        self.library.viewport().installEventFilter(self)
        self.library.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if self.settings.value("assembly/stickyClipSelections", True, type=bool)
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        self.library.itemSelectionChanged.connect(self.select_source)
        library_layout.addWidget(self.library)
        self.remove_missing_button = QPushButton("Remove missing (0)")
        self.remove_missing_button.setEnabled(False)
        self.remove_missing_button.clicked.connect(self.remove_missing_sources)
        library_layout.addWidget(self.remove_missing_button)
        self.remove_sources_button = QPushButton("Remove selected")
        self.remove_sources_button.clicked.connect(self.remove_selected_clip)
        library_layout.addWidget(self.remove_sources_button)
        self.clear_sources_button = QPushButton("Clear all")
        self.clear_sources_button.clicked.connect(self.clear)
        library_layout.addWidget(self.clear_sources_button)
        check_row = QHBoxLayout()
        self.check_videos_button = QPushButton("Check Videos")
        self.check_videos_button.clicked.connect(partial(self.start_scan, True))
        check_row.addWidget(self.check_videos_button)
        self.remove_failing_button = QPushButton()
        self.remove_failing_button.clicked.connect(lambda: self.remove_sources(self.failing_sources))
        check_row.addWidget(self.remove_failing_button)
        library_layout.addLayout(check_row)
        self.active_scans = QComboBox()
        self.active_scans.setAccessibleName("Active videos")
        self.active_scans.setMinimumContentsLength(12)
        self.active_scans.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.bypass_button = QPushButton("Bypass")
        self.bypass_button.clicked.connect(self.bypass_video)
        bypass_row = QHBoxLayout()
        bypass_row.addWidget(self.active_scans, 1)
        bypass_row.addWidget(self.bypass_button)
        library_layout.addLayout(bypass_row)
        scan_row = QHBoxLayout()
        self.parallel_scanning = QCheckBox("Source scanning threads")
        self.parallel_scanning.setChecked(
            self.settings.value("sources/parallel_scanning", True, type=bool)
        )
        self.scan_threads = QSpinBox()
        self.scan_threads.setRange(1, 2147483647)
        self.scan_threads.setValue(
            self.settings.value("sources/scan_threads", 2, type=int)
        )
        self.scan_threads.setAccessibleName("Source scanning threads")
        self.scan_threads.setToolTip(
            "Maximum number of videos to scan or check at once."
        )
        self.parallel_scanning.toggled.connect(
            lambda enabled: self.settings.setValue("sources/parallel_scanning", enabled)
        )
        self.scan_threads.valueChanged.connect(
            lambda count: self.settings.setValue("sources/scan_threads", count)
        )
        scan_row.addWidget(self.parallel_scanning)
        scan_row.addWidget(self.scan_threads)
        library_layout.addLayout(scan_row)
        self.library_dock = QDockWidget("Source videos", self.window)
        self.library_dock.setObjectName("sourceVideos")
        self.library_dock.setWidget(library_widget)
        self.window.addDockWidget(
            Qt.DockWidgetArea.LeftDockWidgetArea, self.library_dock
        )
        view_menu.addAction(self.library_dock.toggleViewAction())
        self.preview = Preview()
        self.preview.gain_applied.connect(self.apply_clip_gain)
        self.preview.mute_changed.connect(self.apply_clip_mute)
        self.preview_dock = QDockWidget("Preview", self.window)
        self.preview_dock.setObjectName("clipPreview")
        self.preview_dock.setWidget(self.preview)
        self.window.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea, self.preview_dock
        )
        view_menu.addAction(self.preview_dock.toggleViewAction())
        self.build_render_settings(view_menu)
        self.window.splitDockWidget(
            self.preview_dock, self.config_dock, Qt.Orientation.Vertical
        )
        self.build_audio_settings(view_menu)
        self.build_output_settings(view_menu)
        self.build_music_settings(view_menu)
        self.build_models_settings(view_menu)

        self.assembler_tabs = QTabWidget()
        self.column_assembly = AssemblyEditor(self, grid=False)
        self.grid_assembly = AssemblyEditor(self, grid=True)
        self.assemblers = (self.column_assembly, self.grid_assembly)
        self.assembler_tabs.addTab(self.column_assembly, "Column Assembly")
        self.assembler_tabs.addTab(self.grid_assembly, "Grid Assembly")
        self.controls = AssemblyControls(self)
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addWidget(self.assembler_tabs, 1)
        layout.addWidget(self.controls)
        self.window.setCentralWidget(central)
        self.audio_settings_changed()
        self.assembler_tabs.currentChanged.connect(self.refresh)
        process_panel = QWidget()
        process_layout = QVBoxLayout(process_panel)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        process_layout.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log_dock = QDockWidget("Activity", self.window)
        self.log_dock.setObjectName("processLog")
        process_layout.addWidget(self.log, 1)
        log_actions = QHBoxLayout()
        self.copy_output = QPushButton("Copy output")
        self.copy_output.clicked.connect(self.copy_log)
        self.clear_output = QPushButton("Clear output")
        self.clear_output.clicked.connect(self.log.clear)
        log_actions.addWidget(self.copy_output)
        log_actions.addWidget(self.clear_output)
        log_actions.addStretch()
        process_layout.addLayout(log_actions)
        self.log_dock.setWidget(process_panel)
        self.window.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log_dock)
        self.log_dock.hide()
        self.preview.activity.connect(self.log.appendPlainText)
        self.preview.activity.connect(self.window.statusBar().showMessage)
        self.preview.activity.connect(self.log_dock.show)
        view_menu.addAction(self.log_dock.toggleViewAction())

    def build_models_settings(self, view_menu):
        self.models_panel = QWidget()
        form = QFormLayout(self.models_panel)
        self.huggingface_token = QLineEdit(self.settings.value("models/huggingface_token", ""))
        self.huggingface_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.huggingface_token.setAccessibleName("Hugging Face token")
        self.huggingface_token.textChanged.connect(
            lambda value: self.settings.setValue("models/huggingface_token", value)
        )
        form.addRow("Hugging Face token:", self.huggingface_token)
        self.models_dock = QDockWidget("Models", self.window)
        self.models_dock.setObjectName("models")
        self.models_dock.setWidget(self.models_panel)
        self.window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.models_dock)
        view_menu.addAction(self.models_dock.toggleViewAction())

    def build_music_settings(self, view_menu):
        self.music_panel = QWidget()
        form = QFormLayout(self.music_panel)
        self.music_device = QComboBox()
        self.music_device.addItem("CPU", "cpu")
        self.music_device.addItem("NVIDIA GPU (CUDA)", "cuda")
        self.music_device.setCurrentIndex(self.music_device.findData(self.settings.value("music/device", "cpu")))
        form.addRow("Device:", self.music_device)
        self.music_model = QLineEdit()
        self.music_model.setReadOnly(True)
        form.addRow("Model:", self.music_model)
        self.music_precision = QComboBox()
        form.addRow("Precision:", self.music_precision)
        self.music_gpu_index = QSpinBox()
        self.music_gpu_index.setRange(0, 2147483647)
        self.music_gpu_index.setValue(self.settings.value("music/gpu_index", 0, type=int))
        form.addRow("GPU index:", self.music_gpu_index)
        self.install_music_dependencies = QPushButton("Install GPU Dependencies")
        self.install_music_dependencies.clicked.connect(lambda: self.start_music_setup("install"))
        form.addRow(self.install_music_dependencies)
        model_actions = QHBoxLayout()
        self.download_music_model = QPushButton("Download Model")
        self.download_music_model.clicked.connect(lambda: self.start_music_setup("download"))
        model_actions.addWidget(self.download_music_model)
        self.open_music_cache = QPushButton("Open Model Cache")
        self.open_music_cache.clicked.connect(self.open_model_cache)
        model_actions.addWidget(self.open_music_cache)
        form.addRow(model_actions)
        self.music_cache_location = QLineEdit(str(model_cache_path()))
        self.music_cache_location.setReadOnly(True)
        form.addRow("Model cache:", self.music_cache_location)
        self.music_device.currentIndexChanged.connect(self.music_device_changed)
        self.music_precision.currentIndexChanged.connect(
            lambda: self.settings.setValue("music/gpu_precision", self.music_precision.currentData())
        )
        self.music_gpu_index.valueChanged.connect(lambda value: self.settings.setValue("music/gpu_index", value))
        self.music_threads = QSpinBox()
        self.music_threads.setRange(1, 2147483647)
        self.music_threads.setValue(self.settings.value("music/threads", 1, type=int))
        self.music_threads.setAccessibleName("CPU classification threads")
        form.addRow("CPU threads:", self.music_threads)
        self.music_gpu_threads = QSpinBox()
        self.music_gpu_threads.setRange(1, 2147483647)
        self.music_gpu_threads.setValue(self.settings.value("music/gpu_threads", 1, type=int))
        self.music_gpu_threads.setAccessibleName("CUDA classification threads")
        form.addRow("CUDA threads:", self.music_gpu_threads)
        self.music_device_changed()
        tabs = QTabWidget()
        form.addRow(tabs)
        music_tab = QWidget()
        tabs.addTab(music_tab, "Music")
        music_form = QFormLayout(music_tab)
        self.music_enabled = QCheckBox("Enabled")
        self.music_enabled.setChecked(self.settings.value("music/enabled", True, type=bool))
        music_form.addRow(self.music_enabled)
        self.music_enabled.toggled.connect(lambda value: self.settings.setValue("music/enabled", value))
        self.music_enabled.toggled.connect(self.update_enabled)
        self.music_label = QLineEdit(self.settings.value("music/label", "music"))
        music_form.addRow("Candidate label", self.music_label)
        self.music_threshold = QDoubleSpinBox()
        self.music_threshold.setRange(0, 1)
        self.music_threshold.setSingleStep(0.05)
        self.music_threshold.setValue(self.settings.value("music/threshold", 0.5, type=float))
        self.music_threshold.setAccessibleName("Music classification threshold")
        threshold_row = QHBoxLayout()
        threshold_row.addWidget(self.music_threshold)
        self.apply_music_threshold_button = QPushButton("Apply")
        self.apply_music_threshold_button.clicked.connect(self.apply_music_threshold)
        threshold_row.addWidget(self.apply_music_threshold_button)
        music_form.addRow("Threshold:", threshold_row)
        self.mute_music = QCheckBox("Mute music clips")
        self.mute_music.setChecked(self.settings.value("music/mute", True, type=bool))
        music_form.addRow(self.mute_music)
        talking_tab = QWidget()
        tabs.addTab(talking_tab, "Talking")
        talking_form = QFormLayout(talking_tab)
        self.talking_enabled = QCheckBox("Enabled")
        self.talking_enabled.setChecked(self.settings.value("talking/enabled", True, type=bool))
        talking_form.addRow(self.talking_enabled)
        self.talking_enabled.toggled.connect(lambda value: self.settings.setValue("talking/enabled", value))
        self.talking_enabled.toggled.connect(self.update_enabled)
        self.talking_label = QLineEdit(self.settings.value("talking/label", "talking"))
        talking_form.addRow("Candidate label", self.talking_label)
        self.talking_threshold = QDoubleSpinBox()
        self.talking_threshold.setRange(0, 1)
        self.talking_threshold.setSingleStep(0.05)
        self.talking_threshold.setValue(self.settings.value("talking/threshold", 0.5, type=float))
        self.talking_threshold.setAccessibleName("Talking classification threshold")
        talking_threshold_row = QHBoxLayout()
        talking_threshold_row.addWidget(self.talking_threshold)
        self.apply_talking_threshold_button = QPushButton("Apply")
        self.apply_talking_threshold_button.clicked.connect(self.apply_music_threshold)
        talking_threshold_row.addWidget(self.apply_talking_threshold_button)
        talking_form.addRow("Threshold:", talking_threshold_row)
        self.mute_talking = QCheckBox("Mute talking clips")
        self.mute_talking.setChecked(self.settings.value("talking/mute", False, type=bool))
        talking_form.addRow(self.mute_talking)
        self.talking_label.textChanged.connect(lambda value: self.settings.setValue("talking/label", value))
        self.talking_threshold.valueChanged.connect(lambda value: self.settings.setValue("talking/threshold", value))
        self.mute_talking.toggled.connect(lambda value: self.settings.setValue("talking/mute", value))
        self.music_label.textChanged.connect(lambda value: self.settings.setValue("music/label", value))
        self.music_threshold.valueChanged.connect(lambda value: self.settings.setValue("music/threshold", value))
        self.music_threads.valueChanged.connect(lambda value: self.settings.setValue("music/threads", value))
        self.music_gpu_threads.valueChanged.connect(lambda value: self.settings.setValue("music/gpu_threads", value))
        self.mute_music.toggled.connect(lambda value: self.settings.setValue("music/mute", value))
        self.music_dock = QDockWidget("Audio Classification", self.window)
        self.music_dock.setObjectName("musicClassification")
        music_scroll = QScrollArea()
        music_scroll.setWidgetResizable(True)
        music_scroll.setWidget(self.music_panel)
        self.music_dock.setWidget(music_scroll)
        self.window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.music_dock)
        self.window.splitDockWidget(self.audio_dock, self.music_dock, Qt.Orientation.Vertical)
        view_menu.addAction(self.music_dock.toggleViewAction())

    def music_device_changed(self):
        gpu = self.music_device.currentData() == "cuda"
        self.settings.setValue("music/device", self.music_device.currentData())
        self.music_model.setText(GPU_MODEL_ID if gpu else MODEL_ID)
        self.music_precision.blockSignals(True)
        self.music_precision.clear()
        self.music_precision.addItem("FP16", "float16")
        if gpu:
            self.music_precision.addItem("FP32", "float32")
            self.music_precision.setCurrentIndex(self.music_precision.findData(
                self.settings.value("music/gpu_precision", "float16")))
        self.music_precision.blockSignals(False)
        self.music_precision.setEnabled(gpu)
        self.music_gpu_index.setEnabled(gpu)
        self.music_threads.setEnabled(not gpu)
        self.music_gpu_threads.setEnabled(gpu)
        self.install_music_dependencies.setEnabled(gpu)

    def open_model_cache(self):
        directory = model_cache_path()
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def start_music_setup(self, operation):
        self.music_setup_operation = operation
        self.running = True
        self.classifying_music = True
        self.update_enabled()
        self.log_dock.show()
        self.log_dock.raise_()
        self.progress.setRange(0, 0)
        self.progress.setFormat("GPU dependencies - %p%" if operation == "install" else "Model download - %p%")
        self.window.statusBar().showMessage(
            "Installing GPU dependencies" if operation == "install" else "Downloading classification model")
        arguments = ["-m", "fastvideoassembly.music_runtime", operation]
        if operation == "download":
            arguments.append(self.music_device.currentData())
            self.log.appendPlainText(f"Downloading {self.music_model.text()} for {self.music_device.currentText()}")
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONUNBUFFERED", "1")
        environment.insert("PYTHONIOENCODING", "utf-8")
        if self.huggingface_token.text():
            environment.insert("HF_TOKEN", self.huggingface_token.text())
        self.music_setup_process.setProcessEnvironment(environment)
        self.music_setup_process.start(sys.executable, arguments)

    def read_music_setup(self):
        while self.music_setup_process.canReadLine():
            line = bytes(self.music_setup_process.readLine()).decode().rstrip("\r\n")
            self.log.appendPlainText(line)
            if self.music_setup_operation == "download" and (counts := re.fullmatch(r"Model files: (\d+)/(\d+)", line)):
                completed, total = map(int, counts.groups())
                self.progress.setRange(0, total)
                self.progress.setValue(completed)
                self.progress.setFormat("Model files: %v/%m")

    def music_setup_finished(self, exit_code, exit_status):
        self.read_music_setup()
        tail = bytes(self.music_setup_process.readAllStandardOutput()).decode()
        if tail:
            self.log.appendPlainText(tail)
        self.running = False
        self.classifying_music = False
        self.progress.setRange(0, 1)
        self.progress.setValue(int(exit_code == 0))
        self.update_enabled()
        if self.music_setup_operation == "download":
            message = "Model downloaded" if exit_code == 0 else f"Model download failed (exit code {exit_code})"
            self.progress.setFormat(message)
            self.window.statusBar().showMessage(message)
            self.log.appendPlainText(message)
        subprocess.CompletedProcess([self.music_setup_process.program(),
            *self.music_setup_process.arguments()], exit_code).check_returncode()
        self.window.statusBar().showMessage(
            "GPU dependencies installed" if self.music_setup_operation == "install" else "Model downloaded")

    def classification_labels(self):
        labels = {}
        if self.music_enabled.isChecked():
            labels["music"] = self.music_label.text()
        if self.talking_enabled.isChecked():
            labels["talking"] = self.talking_label.text()
        return labels

    def classification_key(self, clip, labels):
        if self.music_device.currentData() == "cuda":
            model = ["music-gpu-v2", GPU_MODEL_ID, self.music_precision.currentData()]
        else:
            model = ["music-v2", MODEL_ID, MODEL_FILE]
        return json.dumps([*model, WINDOW_SECONDS, labels, BACKGROUND_LABELS, self.source_audio_key(clip)])

    def score_mutes_clip(self, score):
        return ((self.music_enabled.isChecked() and self.mute_music.isChecked()
                 and score["music"] >= self.music_threshold.value())
                or (self.talking_enabled.isChecked() and self.mute_talking.isChecked()
                    and score["talking"] >= self.talking_threshold.value()))

    def apply_music_threshold(self):
        labels = self.classification_labels()
        if not labels:
            return
        both = {"music": self.music_label.text(), "talking": self.talking_label.text()}
        for clip in self.clips:
            if isinstance(clip, Clip) and clip.has_audio:
                key = self.classification_key(clip, labels)
                if len(labels) == 1 and key not in self.classification_cache:
                    key = self.classification_key(clip, both)
                if key in self.classification_cache:
                    path = str(clip.path)
                    if self.score_mutes_clip(self.classification_cache[key]):
                        self.audio_muted.add(path)
                    else:
                        self.audio_muted.discard(path)
        self.save_active_state()
        self.update_preview_audio()
        self.update_enabled()

    def classify_music(self, timelines=False):
        if not self.classification_labels():
            return
        clips = (list(dict.fromkeys(clip for index in self.target_timelines
                                   for clip in self.assembler.tracks[index])) if timelines
                 else [clip for clip in self.clips if clip in self.selected_clips])
        clips = [clip for clip in clips if isinstance(clip, Clip) and clip.has_audio]
        self.classification_buffer = ""
        self.classification_error = ""
        self.classification_error_bytes = b""
        self.classification_completed = 0
        self.classification_scanned = 0
        self.progress.setRange(0, len(clips))
        self.progress.setValue(0)
        self.progress.setFormat("Audio Classification - %v / %m - 0.0 it/s - ETA --:--:--")
        self.log_dock.show()
        self.classification_clips = list(reversed(clips))
        self.classification_pending = []
        self.classification_started = monotonic()
        self.classifying_music = True
        self.stop_requested = False
        self.running = True
        self.classification_timer.start()
        self.update_enabled()
        self.window.statusBar().showMessage("Audio Classification")
        self.classification_prepare_timer.start(0)

    def prepare_classification(self):
        if self.classification_clips:
            clip = self.classification_clips.pop()
            key = self.classification_key(clip, self.classification_labels())
            if key in self.classification_cache:
                self.apply_music_score(str(clip.path), self.classification_cache[key])
            else:
                self.classification_pending.append({"key": key, "path": str(clip.path), "duration": clip.duration})
            return
        self.classification_prepare_timer.stop()
        self.update_classification_progress()
        if not self.classification_pending:
            self.save_active_state()
            self.classification_finished(0, QProcess.ExitStatus.NormalExit)
            return
        arguments = (["-m", "fastvideoassembly.music_runtime", "classify"]
                     if self.music_device.currentData() == "cuda"
                     else ["-m", "fastvideoassembly.classification"])
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        environment.insert("PYTHONIOENCODING", "utf-8")
        if self.huggingface_token.text():
            environment.insert("HF_TOKEN", self.huggingface_token.text())
        self.classification_process.setProcessEnvironment(environment)
        self.classification_process.start(sys.executable, arguments)
        self.classification_process.write(json.dumps({"ffmpeg": self.ffmpeg,
            "labels": self.classification_labels(),
            "threads": self.music_gpu_threads.value() if self.music_device.currentData() == "cuda" else self.music_threads.value(), "clips": self.classification_pending,
            "device": self.music_device.currentData(), "precision": self.music_precision.currentData(),
            "gpu_index": self.music_gpu_index.value(), "cache_dir": str(model_cache_path())}).encode())
        self.classification_process.closeWriteChannel()

    def apply_music_score(self, path, score):
        if self.score_mutes_clip(score):
            self.audio_muted.add(path)
        self.classification_completed += 1
        self.progress.setValue(self.classification_completed)
        details = ", ".join(f"{label} {score[category]:.3f}" for category, label in self.classification_labels().items())
        self.log.appendPlainText(f"{path}: {details}")

    def update_classification_progress(self):
        elapsed = monotonic() - self.classification_started
        rate = self.classification_scanned / elapsed if self.classification_scanned else 0.0
        remaining = self.progress.maximum() - self.classification_completed
        eta = (timestamp(remaining / rate) if self.classification_scanned else "--:--:--") if remaining else "00:00:00"
        self.progress.setFormat(f"Audio Classification - %v / %m - {rate:.1f} it/s - ETA {eta}")

    def read_classification_error(self, final=False):
        self.classification_error_bytes += bytes(self.classification_process.readAllStandardError())
        while self.classification_error_bytes:
            # ONNX Runtime's Windows logger writes colored UTF-16LE lines to stderr.
            native = self.classification_error_bytes.startswith(b"\x1b\x00")
            delimiter = b"\n\x00" if native else b"\n"
            if delimiter not in self.classification_error_bytes:
                if not final:
                    break
                line, self.classification_error_bytes = self.classification_error_bytes, b""
            else:
                line, self.classification_error_bytes = self.classification_error_bytes.split(delimiter, 1)
            if native and line.endswith(b"\r"):
                # Windows CRT text mode inserts a single-byte CR before the UTF-16 LF.
                line = line[:-1]
            error = line.decode("utf-16-le" if native else "utf-8")
            error = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", error).rstrip("\r")
            self.classification_error += error + "\n"
            self.log.appendPlainText(error)

    def read_classification(self):
        self.read_classification_error()
        self.classification_buffer += bytes(self.classification_process.readAllStandardOutput()).decode()
        while "\n" in self.classification_buffer:
            line, self.classification_buffer = self.classification_buffer.split("\n", 1)
            result = json.loads(line)
            self.classification_cache[result["key"]] = result["score"]
            self.classification_scanned += 1
            self.apply_music_score(result["path"], result["score"])
            self.update_classification_progress()
            self.save_active_state()

    def classification_finished(self, exit_code, exit_status):
        self.read_classification()
        self.read_classification_error(final=True)
        self.classification_timer.stop()
        self.update_classification_progress()
        self.running = False
        self.classifying_music = False
        self.update_enabled()
        self.update_preview_audio()
        if self.stop_requested:
            self.progress.setFormat("Audio Classification stopped - %v / %m")
            self.window.statusBar().showMessage("Audio Classification stopped")
        elif (exit_code != 0 and self.music_device.currentData() == "cuda"
              and "uv trampoline failed to spawn Python child process" in self.classification_error
              and "entity not found (os error 2)" in self.classification_error):
            message = "GPU runtime could not start. Click Install GPU Dependencies in Audio Classification."
            self.log.appendPlainText(message)
            self.progress.setFormat("Audio Classification failed - %v / %m")
            self.window.statusBar().showMessage(message)
        else:
            if exit_code != 0:
                self.progress.setFormat("Audio Classification failed - %v / %m")
                self.window.statusBar().showMessage(f"Audio Classification failed (exit {exit_code})")
            subprocess.CompletedProcess([self.classification_process.program(),
                *self.classification_process.arguments()], exit_code).check_returncode()
            self.window.statusBar().showMessage("Audio Classification complete")

    def copy_log(self):
        self.log.selectAll()
        self.log.copy()

    def build_render_settings(self, view_menu):
        self.render_panel = QWidget()
        form = QFormLayout(self.render_panel)
        self.resolution = QComboBox()
        self.resolution.addItem("1920 x 1080", [1920, 1080])
        self.resolution.addItem("3840 x 2160", [3840, 2160])
        self.frame_rate = QComboBox()
        for label, value in [
            ("23.976", "24000/1001"),
            ("24", "24"),
            ("25", "25"),
            ("29.97", "30000/1001"),
            ("30", "30"),
            ("60", "60"),
        ]:
            self.frame_rate.addItem(label, value)
        self.encoder = QComboBox()
        self.encoder.addItem("NVIDIA HEVC - 10-bit", "hevc_nvenc")
        self.encoder.addItem("NVIDIA H.264 - 8-bit", "h264_nvenc")
        self.encoder.addItem("CPU H.264 - 8-bit", "libx264")
        self.speed = QComboBox()
        for label, value in (
            ("Fastest", "fastest"),
            ("Faster", "fast"),
            ("Fast", "fast_medium"),
            ("Balanced", "balanced"),
            ("Slow", "slow"),
            ("Slower", "quality"),
            ("Slowest", "slowest"),
        ):
            self.speed.addItem(label, value)
        self.quality = QSpinBox()
        self.quality.setRange(1, 51)
        decoders, scalers = render_hardware(self.ffmpeg)
        self.decoder = QComboBox()
        for label, value in decoders:
            self.decoder.addItem(label, value)
        self.decoder.setToolTip("Supported source codecs depend on the selected GPU.")
        self.scaler = QComboBox()
        for label, value in scalers:
            self.scaler.addItem(label, value)
        self.scaling_algorithm = QComboBox()
        for value in ("nearest", "bilinear", "bicubic", "lanczos"):
            self.scaling_algorithm.addItem(value.title(), value)
        self.qsv_scaling_mode = QComboBox()
        self.qsv_scaling_mode.addItem("Low Power", "low_power")
        self.qsv_scaling_mode.addItem("High Quality", "hq")
        self.combine = QCheckBox("Create final assembly")
        self.settings.remove("render/config")
        saved = RenderConfig(**{
            key: self.settings.value(f"render/{key}", value, type=type(value))
            for key, value in asdict(RenderConfig()).items()
            if key not in ("audio_gains", "audio_muted", "rows", "columns", "width")
        })
        self.resolution.setCurrentIndex(
            # Each full-canvas preset has a unique height, including saved Column projects.
            next(i for i in range(self.resolution.count()) if self.resolution.itemData(i)[1] == saved.height)
        )
        self.frame_rate.setCurrentIndex(self.frame_rate.findData(saved.fps))
        self.encoder.setCurrentIndex(self.encoder.findData(saved.encoder))
        self.speed.setCurrentIndex(self.speed.findData(saved.speed))
        self.quality.setValue(saved.quality)
        for combo, value, labels in (
            (self.decoder, saved.decoder, {
                "none": "CPU", "cuda": "NVIDIA NVDEC", "qsv": "Intel Quick Sync",
                "d3d11va": "Windows D3D11", "dxva2": "Windows DXVA2",
            }),
            (self.scaler, saved.scaler, {
                "cpu": "CPU", "cuda": "NVIDIA CUDA", "qsv": "Intel Quick Sync",
            }),
        ):
            if combo.findData(value) == -1:
                combo.addItem(f"{labels[value]} (unavailable)", value)
                combo.model().item(combo.count() - 1).setEnabled(False)
        self.decoder.setCurrentIndex(self.decoder.findData(saved.decoder))
        self.scaler.setCurrentIndex(self.scaler.findData(saved.scaler))
        self.scaling_algorithm.setCurrentIndex(self.scaling_algorithm.findData(saved.scaling_algorithm))
        self.qsv_scaling_mode.setCurrentIndex(self.qsv_scaling_mode.findData(saved.qsv_scaling_mode))
        self.scaling_algorithm.setEnabled(saved.scaler in ("cpu", "cuda"))
        self.qsv_scaling_mode.setEnabled(saved.scaler == "qsv")
        self.filter_threads = QSpinBox()
        self.filter_threads.setRange(1, 256)
        self.filter_threads.setValue(saved.filter_threads)
        self.applied_filter_threads = saved.filter_threads
        self.filter_threads.setToolTip("CPU threads for video and audio filter graphs per render job.")
        self.combine.setChecked(self.settings.value("render/combine", True, type=bool))
        for title, widget in [
            ("Output size", self.resolution),
            ("Frames / second", self.frame_rate),
            ("Encoder", self.encoder),
            ("Speed / quality", self.speed),
            ("Quality value", self.quality),
            ("Video decoding", self.decoder),
            ("Video scaling", self.scaler),
            ("Scaling interpolation", self.scaling_algorithm),
            ("Quick Sync scaling", self.qsv_scaling_mode),
        ]:
            form.addRow(title, widget)
            widget.setAccessibleName(title)
        self.filter_threads.setAccessibleName("CPU filter threads")
        filter_threads_row = QHBoxLayout()
        filter_threads_row.addWidget(self.filter_threads)
        self.apply_filter_threads_button = QPushButton("Apply")
        self.apply_filter_threads_button.clicked.connect(self.apply_filter_threads)
        filter_threads_row.addWidget(self.apply_filter_threads_button)
        self.reset_filter_threads_button = QPushButton("Reset")
        self.reset_filter_threads_button.clicked.connect(
            lambda: self.filter_threads.setValue(self.applied_filter_threads)
        )
        filter_threads_row.addWidget(self.reset_filter_threads_button)
        form.addRow("CPU filter threads", filter_threads_row)
        self.config_dock = QDockWidget("Render Settings", self.window)
        self.config_dock.setObjectName("sharedRenderConfiguration")
        self.config_dock.setWidget(self.render_panel)
        self.window.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea, self.config_dock
        )
        view_menu.addAction(self.config_dock.toggleViewAction())
        for combo in (self.resolution, self.frame_rate, self.encoder, self.speed,
                      self.decoder, self.scaler, self.scaling_algorithm, self.qsv_scaling_mode):
            combo.currentIndexChanged.connect(self.render_settings_changed)
        self.quality.valueChanged.connect(self.render_settings_changed)
        self.combine.toggled.connect(
            lambda checked: self.settings.setValue("render/combine", checked)
        )

    def build_audio_settings(self, view_menu):
        self.audio_panel = QWidget()
        layout = QVBoxLayout(self.audio_panel)
        codec_form = QFormLayout()
        self.audio_codec = QComboBox()
        for label, value in (
            ("No Audio", "none"),
            ("AAC", "aac"),
            ("MP3", "libmp3lame"),
            ("AC-3", "ac3"),
            ("E-AC-3", "eac3"),
        ):
            self.audio_codec.addItem(label, value)
        self.audio_codec.setAccessibleName("Audio codec")
        self.audio_codec.setCurrentIndex(
            self.audio_codec.findData(self.settings.value("audio/codec", "aac"))
        )
        codec_form.addRow("Codec", self.audio_codec)
        self.normalization = QComboBox()
        self.normalization.addItems(["None", "True Peak", "YouTube"])
        self.normalization.setAccessibleName("Normalization mode")
        self.normalization.setCurrentText(
            self.settings.value("audio/normalization", "None")
        )
        codec_form.addRow("Normalization", self.normalization)
        self.analysis_workers = QSpinBox()
        self.analysis_workers.setRange(1, 32)
        self.analysis_workers.setValue(self.settings.value("audio/analysis_workers", 2, type=int))
        self.analysis_workers.setAccessibleName("Audio analysis workers")
        self.analysis_workers.setToolTip("Maximum simultaneous True Peak measurements before each column render.")
        codec_form.addRow("Audio analysis workers", self.analysis_workers)
        layout.addLayout(codec_form)
        layout.addStretch()
        self.audio_dock = QDockWidget("Audio Settings", self.window)
        self.audio_dock.setObjectName("audioSettings")
        self.audio_dock.setWidget(self.audio_panel)
        self.window.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea, self.audio_dock
        )
        self.window.splitDockWidget(
            self.config_dock, self.audio_dock, Qt.Orientation.Vertical
        )
        view_menu.addAction(self.audio_dock.toggleViewAction())
        self.normalization.currentTextChanged.connect(self.audio_settings_changed)
        self.audio_codec.currentIndexChanged.connect(self.audio_settings_changed)
        self.analysis_workers.valueChanged.connect(self.audio_settings_changed)

    def build_output_settings(self, view_menu):
        self.output_panel = QWidget()
        form = QFormLayout(self.output_panel)
        self.project_name = QLineEdit(self.settings.value("output/project", ""))
        self.project_from_folder = QCheckBox("Enable")
        self.project_from_folder.setAccessibleName("Enable project from folder")
        self.project_from_folder.setChecked(
            self.settings.value("output/project_from_folder", False, type=bool)
        )
        self.project_folder_level = QSpinBox()
        self.project_folder_level.setRange(-2147483648, 0)
        self.project_folder_level.setValue(
            self.settings.value("output/project_folder_level", 0, type=int)
        )
        self.project_folder_level.setAccessibleName("Project from folder")
        self.project_folder_level.setToolTip(
            "0: first source's parent folder; -1: one folder up; -2: two folders up."
        )
        project_folder_row = QHBoxLayout()
        project_folder_row.addWidget(self.project_from_folder)
        project_folder_row.addWidget(self.project_folder_level, 1)
        self.project_from_folder.toggled.connect(self.update_project_from_folder)
        self.project_folder_level.valueChanged.connect(self.update_project_from_folder)
        self.filename_format = QLineEdit(
            self.settings.value("output/format", "{project}.Assembly.{date}.mp4")
        )
        self.filename_format.setToolTip(
            "{project}  Project name\n"
            "{aspect-ratio}, {aspect}, {ratio}  Vertical (Column) or Landscape (Grid)\n"
            "{date}  YYYY-MM-DD\n"
            "Timeline and final suffixes are added automatically."
        )
        self.output_folder = QLineEdit(self.settings.value("output/folder", ""))
        self.output_browse = QPushButton("Browse...")
        self.output_browse.clicked.connect(self.browse_output_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.output_folder, 1)
        folder_row.addWidget(self.output_browse)
        self.output_open = QPushButton("Open folder")
        self.output_open.setEnabled(bool(self.output_folder.text().strip()))
        self.output_folder.textChanged.connect(
            lambda text: self.output_open.setEnabled(bool(text.strip()))
        )
        self.output_open.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.output_folder.text()))
        )
        form.addRow("Project", self.project_name)
        form.addRow("Project from folder", project_folder_row)
        form.addRow("Name format", self.filename_format)
        form.addRow("Output folder", folder_row)
        form.addRow("", self.output_open)
        for label, widget, key in (
            ("Project", self.project_name, "project"),
            ("Name format", self.filename_format, "format"),
            ("Output folder", self.output_folder, "folder"),
        ):
            widget.setAccessibleName(label)
            widget.textChanged.connect(
                lambda text, key=key: self.settings.setValue(f"output/{key}", text)
            )
        self.output_dock = QDockWidget("Output Settings", self.window)
        self.output_dock.setObjectName("outputSettings")
        self.output_dock.setWidget(self.output_panel)
        self.window.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea, self.output_dock
        )
        self.window.splitDockWidget(
            self.audio_dock, self.output_dock, Qt.Orientation.Vertical
        )
        view_menu.addAction(self.output_dock.toggleViewAction())

    def update_project_from_folder(self):
        enabled = self.project_from_folder.isChecked()
        self.project_name.setReadOnly(enabled)
        if self.clips:
            parents = self.clips[0].path.parents
            self.project_folder_level.blockSignals(True)
            self.project_folder_level.setRange(1 - len(parents), 0)
            self.project_folder_level.blockSignals(False)
            if enabled:
                self.project_name.setText(parents[-self.project_folder_level.value()].name)
        self.settings.setValue("output/project_from_folder", enabled)
        self.settings.setValue("output/project_folder_level", self.project_folder_level.value())

    def browse_output_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self.window, "Select output folder", self.output_folder.text()
        )
        if folder:
            self.output_folder.setText(folder)

    def audio_settings_changed(self):
        self.normalization.setEnabled(self.audio_codec.currentData() != "none")
        mode = self.normalization.currentText()
        self.controls.normalize_button.setEnabled(
            not self.loading and not self.running
            and self.audio_codec.currentData() != "none" and mode == "True Peak"
            and any(isinstance(clip, Clip) and clip.has_audio and str(clip.path) not in self.audio_muted
                    for clip in self.clips)
        )
        self.analysis_workers.setEnabled(self.audio_codec.currentData() != "none" and mode == "True Peak")
        self.settings.setValue("audio/analysis_workers", self.analysis_workers.value())
        self.settings.setValue("audio/normalization", mode)
        self.settings.setValue("audio/codec", self.audio_codec.currentData())
        self.update_preview_audio()

    def render_config(self):
        width, height = self.resolution.currentData()
        return RenderConfig(
            width,
            height,
            self.frame_rate.currentData(),
            self.encoder.currentData(),
            self.speed.currentData(),
            self.quality.value(),
            self.normalization.currentText(),
            self.audio_codec.currentData(),
            self.applied_filter_threads,
            self.decoder.currentData(),
            self.scaler.currentData(),
            self.scaling_algorithm.currentData(),
            self.qsv_scaling_mode.currentData(),
            dict(self.audio_gains),
            set(self.audio_muted),
            rows=self.assembler.row_count,
            columns=self.assembler.columns.currentData(),
        )

    def apply_filter_threads(self):
        self.applied_filter_threads = self.filter_threads.value()
        self.render_settings_changed()

    def render_settings_changed(self):
        self.scaling_algorithm.setEnabled(self.scaler.currentData() in ("cpu", "cuda"))
        self.qsv_scaling_mode.setEnabled(self.scaler.currentData() == "qsv")
        for key, value in asdict(self.render_config()).items():
            if key not in ("audio_gains", "audio_muted", "rows", "columns", "width"):
                self.settings.setValue(f"render/{key}", value)
        self.settings.setValue("render/combine", self.combine.isChecked())
        self.refresh()

    def apply_appearance(self):
        app = QApplication.instance()
        app.setStyleSheet("")
        theme = self.theme.currentData()
        if theme:
            qt_themes.set_theme(qt_themes.get_themes()[theme])
        else:
            qt_themes.set_theme(None, style=self.native_style)
        button = QPushButton()
        normal_height = button.sizeHint().height()
        frame = 2 * button.style().pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth)
        font_size = app.font().pointSizeF()
        button.deleteLater()
        app.setStyleSheet(
            Template(
                Path(__file__)
                .with_name("styles")
                .joinpath("components.qss")
                .read_text()
            ).substitute(
                medium_font_size=font_size * 1.25,
                medium_height=round(normal_height * 1.5) - frame,
                large_font_size=font_size * 1.5,
                large_height=normal_height * 2 - frame,
                xlarge_font_size=font_size * 2.5,
                xlarge_height=normal_height * 3 - frame,
            )
        )
        icon = QIcon(
            str(Path(__file__).with_name("icons") / f"{self.icon.currentData()}.ico")
        )
        app.setWindowIcon(icon)
        self.window.setWindowIcon(icon)
        size = self.logo.style().pixelMetric(QStyle.PixelMetric.PM_SmallIconSize)
        self.logo.setPixmap(icon.pixmap(size, size))
        self.settings.setValue("appearance/theme", theme)
        self.settings.setValue("appearance/icon", self.icon.currentData())
        self.refresh()

    def open_folder(self):
        dialog = VideoSourceDialog(
            self.window, self.settings.value("folder_path", "")
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings.setValue("folder_path", dialog.directory().absolutePath())
            self.add_paths(dialog.selectedFiles())
        dialog.deleteLater()

    def add_paths(self, paths, initialize_project=True):
        known = {clip.path for clip in self.clips}
        additions = [path for path in video_paths(paths) if path not in known]
        if (
            initialize_project and paths and not self.clips
            and not self.project_from_folder.isChecked()
        ):
            source = Path(paths[0]).resolve()
            self.project_name.setText(
                source.name if source.is_dir() else source.parent.name
            )
        if not additions:
            return
        self.clips.extend(Source(path) for path in additions)
        self.save_active_state()
        self.refresh()

    def save_active_state(self):
        self.settings.setValue("sources/paths", [str(clip.path) for clip in self.clips])
        scanned = [clip for clip in self.clips if isinstance(clip, Clip)]
        self.settings.remove("sources/scanned")
        self.settings.beginWriteArray("sources/scanned", len(scanned))
        for index, clip in enumerate(scanned):
            self.settings.setArrayIndex(index)
            self.settings.setValue("path", str(clip.path))
            self.settings.setValue("duration", clip.duration)
            self.settings.setValue("width", clip.width)
            self.settings.setValue("height", clip.height)
            self.settings.setValue("has_audio", clip.has_audio)
        self.settings.endArray()
        for assembler in self.assemblers:
            self.settings.remove(f"{assembler.key}/timelines")
            self.settings.beginWriteArray(f"{assembler.key}/timelines", len(assembler.tracks))
            for index, track in enumerate(assembler.tracks):
                self.settings.setArrayIndex(index)
                self.settings.setValue("paths", [str(clip.path) for clip in track])
            self.settings.endArray()
        self.settings.setValue("audio/measurements", json.dumps(self.normalization_cache))
        self.settings.setValue("audio/gains", json.dumps(self.audio_gains))
        self.settings.setValue("audio/muted", json.dumps(sorted(self.audio_muted)))
        self.settings.setValue("music/scores", json.dumps(self.classification_cache))
        self.settings.sync()

    def create_timelines(self):
        self.start_scan(False)

    def start_scan(self, checking):
        self.checking = checking
        self.scan_assembler = self.assembler
        if not self.controls.keep_logs.isChecked():
            self.log.clear()
        self.scan_stop_requested = False
        self.pending = [
            clip.path for clip in self.clips if checking or isinstance(clip, Source)
        ]
        if not self.pending:
            self.rebalance()
            return
        self.scan_started = monotonic()
        self.scan_completed = 0
        self.scan_action = "checked" if checking else "scanned"
        self.progress.setFormat(f"%v / %m videos {self.scan_action} - 0.0 it/s")
        self.progress.setRange(0, len(self.clips))
        self.progress.setValue(len(self.clips) - len(self.pending))
        self.scan_worker_count = (
            self.scan_threads.value() if self.parallel_scanning.isChecked() else 1
        )
        self.loading = True
        self.update_enabled()
        self.probe_next()

    def probe_next(self):
        while (self.pending and not self.scan_stop_requested
               and len(self.probing_paths) < self.scan_worker_count):
            path = self.pending.pop(0)
            process = QProcess(self)
            self.probing_paths[process] = path
            self.active_scans.addItem(f"{path.name} ({path.parent})", process)
            process.finished.connect(partial(self.probed, process))
            self.log_dock.show()
            if self.checking:
                process.start(self.ffmpeg, [
                    "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                    "-map", "0:v:0", "-c:v", "copy", "-map", "0:a?", "-f", "null", "-",
                ])
            else:
                process.start(self.ffprobe, [
                    "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
                ])
        if self.probing_paths:
            return
        self.loading = False
        stopped = self.scan_stop_requested
        self.scan_stop_requested = False
        action = "Video check" if self.checking else "Scanning"
        message = f"{action} stopped" if stopped else f"{action} completed"
        self.log.appendPlainText(message)
        if stopped or self.checking:
            self.refresh()
        else:
            self.rebalance()
        self.window.statusBar().showMessage(message)

    def stop_scanning(self):
        self.scan_stop_requested = True
        self.log_dock.show()
        self.log.appendPlainText("Stopping scanning after active scans finish")
        self.window.statusBar().showMessage("Stopping scanning after active scans finish")
        self.update_enabled()
        self.probe_next()

    def cancel_scan(self, process):
        # Release the worker slot immediately, before the OS reports termination.
        process.finished.disconnect()
        process.finished.connect(process.deleteLater)
        process.kill()

    def detach_scan(self, process):
        self.active_scans.removeItem(self.active_scans.findData(process))
        return self.probing_paths.pop(process)

    def bypass_video(self):
        process = self.active_scans.currentData()
        self.cancel_scan(process)
        self.finish_scan_item(process, "Bypassed")

    def probed(self, process, exit_code, exit_status):
        process.deleteLater()
        errors = bytes(process.readAllStandardError()).decode()
        if exit_code or exit_status == QProcess.ExitStatus.CrashExit or errors:
            self.finish_scan_item(process, f"Exit {exit_code} {errors}")
            return
        if not self.checking:
            path = self.probing_paths[process]
            metadata = json.loads(bytes(process.readAllStandardOutput()))
            if not any(stream["codec_type"] == "video" for stream in metadata["streams"]):
                self.finish_scan_item(process, "No video stream")
                return
            clip = clip_from_probe(path, metadata)
            index = self.library.indexOfTopLevelItem(self.source_items[path])
            if self.selected_clip == self.clips[index]:
                self.selected_clip = clip
            self.clips[index] = clip
            self.save_active_state()
        self.finish_scan_item(process, "")

    def finish_scan_item(self, process, failure):
        path = self.detach_scan(process)
        if failure:
            self.failing_sources.add(path)
            self.log.appendPlainText(f"{path}: {failure}")
        elif self.checking:
            self.failing_sources.discard(path)
        item = self.source_items[path]
        self.update_source_item(item, self.clips[self.library.indexOfTopLevelItem(item)])
        self.update_failure_count()
        self.progress.setValue(self.progress.value() + 1)
        self.scan_completed += 1
        rate = self.scan_completed / (monotonic() - self.scan_started)
        self.progress.setFormat(f"%v / %m videos {self.scan_action} - {rate:.1f} it/s")
        self.probe_next()

    def clear(self):
        for assembler in self.assemblers:
            assembler.reset_tracks()
        self.selected_clip = None
        self.clips.clear()
        self.save_active_state()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.window.statusBar().showMessage("Ready")
        self.refresh()

    def set_sticky_clip_selections(self, checked):
        if not checked:
            self.select_clip(self.selected_clip)
        self.library.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection if checked
            else QAbstractItemView.SelectionMode.SingleSelection
        )

    def set_sticky_timeline_selections(self, checked):
        if not checked:
            for assembler in self.assemblers:
                if assembler.selected_timelines:
                    column = min(assembler.selected_timelines)
                    assembler.selected_timelines.intersection_update({column})
                    for index, background in enumerate(assembler.track_backgrounds):
                        TimelineTrackStyle.apply(background, index == column)
            self.update_enabled()

    def clear_timeline_selection(self):
        self.assembler.selected_timelines.clear()
        for background in self.assembler.track_backgrounds:
            TimelineTrackStyle.apply(background, False)
        self.update_enabled()

    def finish_timeline_edit(self):
        self.save_active_state()
        view_range = self.assembler.timeline.getViewBox().viewRange()
        self.refresh()
        self.assembler.timeline.getViewBox().setRange(xRange=view_range[0], yRange=view_range[1], padding=0)

    @property
    def selected_clips(self):
        return {item.data(0, Qt.ItemDataRole.UserRole) for item in self.library.selectedItems()}

    @property
    def target_timelines(self):
        return self.assembler.selected_timelines or range(len(self.assembler.tracks))

    def sort_timelines(self, longest_first=False):
        for column in self.target_timelines:
            self.assembler.tracks[column].sort(key=lambda clip: clip.duration, reverse=longest_first)
        self.finish_timeline_edit()

    def shuffle_timelines(self):
        for column in self.target_timelines:
            random.shuffle(self.assembler.tracks[column])
        self.finish_timeline_edit()

    def rebalance(self):
        self.scan_assembler.rebalance([
            clip for clip in self.clips
            if isinstance(clip, Clip) and clip.path not in self.failing_sources
        ])
        self.save_active_state()
        self.refresh()
        self.window.statusBar().showMessage("Ready")

    def update_source_item(self, item, source):
        item.setData(0, Qt.ItemDataRole.UserRole, source)
        name = source.path.name
        item.setText(0, f"Failing: {name}" if source.path in self.failing_sources else name)
        if isinstance(source, Clip):
            item.setText(1, "Landscape" if source.landscape else "Vertical")

    def refresh(self):
        self.failing_sources.intersection_update(source.path for source in self.clips)
        self.update_missing_sources()
        self.update_project_from_folder()
        selected_paths = {source.path for source in self.selected_clips}
        config = self.render_config()
        self.library.blockSignals(True)
        self.library.clear()
        self.source_items = {}
        for source in self.clips:
            item = QTreeWidgetItem()
            item.setToolTip(0, str(source.path))
            item.setToolTip(1, str(source.path))
            self.update_source_item(item, source)
            self.library.addTopLevelItem(item)
            self.source_items[source.path] = item
            if source.path in selected_paths:
                item.setSelected(True)
            if self.selected_clip is not None and source.path == self.selected_clip.path:
                self.library.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        self.library.blockSignals(False)
        durations = [
            sum(clip_duration(clip, config) for clip in track)
            for track in self.assembler.tracks
        ]
        self.assembler.timeline.clear()
        self.assembler.segment_bars = []
        palette = QApplication.palette()
        self.assembler.timeline.setBackground(palette.base().color())
        self.assembler.timeline.setLabel(
            "bottom", "Time", units="s", color=palette.text().color().name()
        )
        for axis in ("left", "bottom"):
            self.assembler.timeline.getAxis(axis).setTextPen(palette.text().color())
            self.assembler.timeline.getAxis(axis).setPen(palette.text().color())
        self.assembler.division_offsets = []
        self.assembler.division_checkboxes = []
        self.assembler.segment_bounds = []
        self.assembler.dividers = []
        self.assembler.track_labels = []
        self.assembler.track_backgrounds = []
        self.assembler.track_bounds = []
        offset = 0.0
        tracks_per_division = self.assembler.tracks_per_division
        grid = self.assembler.grid
        display_columns = self.assembler.columns.currentData() if grid else 1
        display_rows = tracks_per_division // display_columns
        if grid:
            cell_width = max(1, math.ceil(max(durations)))
            total_columns = display_columns * self.assembler.divisions.value()
            timeline = self.assembler.timeline
            label_width = self.assembler.fontMetrics().horizontalAdvance("AA - 999 clips - 00:00:00")
            timeline.setMinimumWidth((label_width + 40) * total_columns)
            pen = pg.mkPen(palette.mid().color())
            for row in range(1, display_rows):
                timeline.addItem(pg.InfiniteLine(row - 0.5, angle=0, pen=pen))
            ticks = []
            for index in range(total_columns):
                left = index * cell_width
                if index % display_columns:
                    timeline.addItem(pg.PlotCurveItem(
                        [left, left], [-0.5, display_rows - 0.5], pen=pen,
                    ))
                for step in range(4):
                    seconds = step * cell_width / 4
                    ticks.append((left + seconds, f"{seconds:g}"))
            ticks.append((total_columns * cell_width, str(cell_width)))
            timeline.getAxis("bottom").setTicks([ticks])
        heading_height = TRACK_HEIGHT / 2 - (CLIP_Y_OFFSET + CLIP_HEIGHT / 2)
        self.assembler.timeline.setMinimumHeight(
            round(display_rows * (self.assembler.fontMetrics().height() + 8) / heading_height
                  + self.assembler.timeline.getAxis("bottom").height())
        )
        for group_start in range(0, len(self.assembler.tracks), tracks_per_division):
            if not grid:
                cell_width = max(1, max(durations[group_start:group_start + tracks_per_division]))
            group_width = cell_width * display_columns
            self.assembler.division_offsets.append(offset)
            division_heading = pg.TextItem(
                f"Division {group_start // tracks_per_division + 1}",
                color=palette.text().color(), anchor=(0.5, 0.5),
            )
            division_heading.setPos(offset + group_width / 2, display_rows - 0.35)
            self.assembler.timeline.addItem(division_heading)
            division = group_start // tracks_per_division + 1
            checkbox = self.assembler.division_checkbox(division, self.settings)
            checkbox.toggled.connect(self.update_enabled)
            proxy = QGraphicsProxyWidget(division_heading)
            proxy.setWidget(checkbox)
            proxy.setPos(division_heading.boundingRect().right() + 4, -proxy.boundingRect().height() / 2)
            self.assembler.division_checkboxes.append(checkbox)
            if group_start:
                divider = pg.InfiniteLine(offset, angle=90, pen=pg.mkPen(palette.text().color(), width=2))
                self.assembler.timeline.addItem(divider)
                self.assembler.dividers.append(divider)
            for column in range(group_start, group_start + tracks_per_division):
                track = self.assembler.tracks[column]
                row, col = divmod(column - group_start, display_columns)
                y = display_rows - 1 - row
                left = offset + col * cell_width
                background = pg.BarGraphItem(x0=left, width=cell_width, y=y, height=TRACK_HEIGHT)
                background.setZValue(-10)
                TimelineTrackStyle.apply(background, column in self.assembler.selected_timelines)
                self.assembler.timeline.addItem(background)
                self.assembler.track_backgrounds.append(background)
                self.assembler.track_bounds.append((column, left, left + cell_width, y))
                heading = pg.TextItem(
                    f"{timeline_name(column)} - {len(track)} clips - {timestamp(durations[column])}",
                    color=palette.text().color(), anchor=(0, 0.5),
                )
                heading.textItem.document().setDocumentMargin(8)
                heading.setPos(left, y + (CLIP_Y_OFFSET + CLIP_HEIGHT / 2 + TRACK_HEIGHT / 2) / 2)
                self.assembler.timeline.addItem(heading)
                self.assembler.track_labels.append(heading)
                for number, (clip_start, clip_end, clip) in enumerate(clip_spans(track, config)):
                    start = left + clip_start
                    duration = clip_end - clip_start
                    bar = TimelineSegment(
                        self, self.assembler, column, number,
                        x0=start, width=duration, y=y + CLIP_Y_OFFSET, height=CLIP_HEIGHT,
                    )
                    bar.setToolTip(f"{timeline_name(column)} - {clip.path.name} - {timestamp(duration)}")
                    self.assembler.timeline.addItem(bar)
                    self.assembler.segment_bars.append((clip, bar))
                    self.assembler.segment_bounds.append((column, start, start + duration, clip))
                    label = pg.TextItem(str(number + 1), color=palette.text().color(),
                                        fill=palette.base().color(), anchor=(0.5, 0.5))
                    label.setParentItem(bar)
                    label.setPos(start + duration / 2, y + CLIP_Y_OFFSET)
            offset += group_width
        self.assembler.timeline.setYRange(-0.6, display_rows - 0.2, padding=0)
        self.assembler.timeline.setXRange(0, offset, padding=0.02)
        self.select_clip(self.selected_clip, sync_source=False)

    def select_source(self):
        items = self.library.selectedItems()
        current = self.library.currentItem()
        item = current if current in items else next(iter(items), None)
        self.select_clip(
            item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None,
            sync_source=False,
        )

    def select_clip(self, clip, sync_source=True):
        self.selected_clip = clip
        if sync_source:
            self.library.blockSignals(True)
            self.library.clearSelection()
            if clip is not None and clip.path in self.source_items:
                item = self.source_items[clip.path]
                self.library.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.ClearAndSelect
                                            | QItemSelectionModel.SelectionFlag.Rows)
                self.library.scrollToItem(item)
            self.library.blockSignals(False)
        selected = self.selected_clips
        for source, bar in self.assembler.segment_bars:
            TimelineClipStyle.apply(bar, source in selected)
        self.preview.set_clip(clip)
        self.update_preview_audio()
        self.update_enabled()

    def update_preview_audio(self):
        clip = self.selected_clip
        enabled = isinstance(clip, Clip) and clip.has_audio
        gain = 0.0
        level = "No audio" if isinstance(clip, Clip) else ""
        source_level = ""
        audio_filter = "anull"
        muted = clip is not None and str(clip.path) in self.audio_muted
        self.preview.mute_checkbox.blockSignals(True)
        self.preview.mute_checkbox.setChecked(muted)
        self.preview.mute_checkbox.blockSignals(False)
        self.preview.audio.setMuted(muted)
        if enabled:
            mode = self.normalization.currentText()
            level = "True peak: Not measured"
            peak = None
            if self.normalization_cache:
                key = json.dumps(["source-v1", self.source_audio_key(clip)])
                if key in self.normalization_cache:
                    peak = float(self.normalization_cache[key])
                    source_level = f"Source true peak: {peak:.2f} dBTP"
            manual = str(clip.path) in self.audio_gains
            if manual:
                gain = self.audio_gains[str(clip.path)]
                audio_filter = normalization_filter(mode, gain=gain)
            elif mode == "True Peak" and peak is not None:
                gain = 0.0 if peak == -math.inf else -1.0 - peak
                audio_filter = normalization_filter(mode, peak)
            elif mode == "YouTube":
                level = "Normalization: YouTube (dynamic)"
                audio_filter = normalization_filter(mode)
            if peak is not None and (mode != "YouTube" or manual):
                level = f"Estimated true peak: {peak + gain:.2f} dBTP"
        self.preview.audio_level.setToolTip(source_level)
        if muted:
            audio_filter = "anull"
            level = ""
        self.preview.set_audio(gain, level, audio_filter,
                               enabled and not self.running and not self.loading, self.ffmpeg)

    def apply_clip_gain(self, gain):
        self.audio_gains[str(self.selected_clip.path)] = gain
        self.save_active_state()
        self.update_preview_audio()

    def apply_clip_mute(self, muted):
        path = str(self.selected_clip.path)
        if muted:
            self.audio_muted.add(path)
        else:
            self.audio_muted.remove(path)
        self.save_active_state()
        self.update_preview_audio()
        self.update_enabled()

    def remove_selected_clip(self):
        self.remove_sources({source.path for source in self.selected_clips})

    def update_failure_count(self):
        self.remove_failing_button.setText(f"Remove Failing ({len(self.failing_sources)})")
        self.remove_failing_button.setEnabled(bool(self.failing_sources) and not self.running)

    def remove_sources(self, paths):
        if self.loading:
            self.pending = [path for path in self.pending if path not in paths]
            for process, path in list(self.probing_paths.items()):
                if path in paths:
                    self.cancel_scan(process)
                    self.detach_scan(process)
            self.progress.setRange(0, len(self.clips) - len(paths))
            self.progress.setValue(self.progress.maximum() - len(self.pending) - len(self.probing_paths))
        self.clips = [clip for clip in self.clips if clip.path not in paths]
        for assembler in self.assemblers:
            assembler.tracks = [
                [clip for clip in track if clip.path not in paths]
                for track in assembler.tracks
            ]
        self.selected_clip = None
        self.finish_timeline_edit()
        if self.loading:
            self.probe_next()

    def update_missing_sources(self):
        self.missing_sources = {clip.path for clip in self.clips if not clip.path.is_file()}
        self.remove_missing_button.setText(f"Remove missing ({len(self.missing_sources)})")
        self.remove_missing_button.setEnabled(
            not self.loading and not self.running and bool(self.missing_sources)
        )

    def remove_missing_sources(self):
        self.update_missing_sources()
        self.remove_sources(self.missing_sources)

    def move_selected_clips(self, target):
        selected = self.selected_clips
        config = self.render_config()
        for track in self.assembler.tracks:
            track[:], _position = move_clips(track, selected, target, config)
        self.finish_timeline_edit()

    def timeline_clicked(self, event):
        if self.running or self.loading or event.isAccepted() or event.button() != Qt.MouseButton.LeftButton:
            return
        point = self.assembler.timeline.getViewBox().mapSceneToView(event.scenePos())
        row_y = round(point.y())
        if abs(point.y() - (row_y + CLIP_Y_OFFSET)) <= CLIP_HEIGHT / 2:
            for column, start, end, clip in self.assembler.segment_bounds:
                if self.assembler.track_bounds[column][3] == row_y and start <= point.x() < end:
                    item = self.source_items[clip.path]
                    self.library.blockSignals(True)
                    selected = not item.isSelected()
                    if not self.controls.sticky_clip_selections.isChecked():
                        self.library.clearSelection()
                        selected = True
                    self.library.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
                    item.setSelected(selected)
                    self.library.blockSignals(False)
                    self.select_source()
                    event.accept()
                    return
        for column, start, end, y in self.assembler.track_bounds:
            if start <= point.x() < end and abs(point.y() - y) <= TRACK_HEIGHT / 2:
                if self.controls.sticky_timeline_selections.isChecked():
                    self.assembler.selected_timelines.symmetric_difference_update({column})
                else:
                    self.assembler.selected_timelines.clear()
                    self.assembler.selected_timelines.add(column)
                for index, background in enumerate(self.assembler.track_backgrounds):
                    TimelineTrackStyle.apply(background, index in self.assembler.selected_timelines)
                self.update_enabled()
                event.accept()
                return

    def update_enabled(self):
        idle = not self.loading and not self.running
        self.update_action.setEnabled(idle)
        for widget in (self.open_button, self.open_action, self.clear_action):
            widget.setEnabled(idle)
        scanned = bool(self.clips) and all(isinstance(clip, Clip) for clip in self.clips)
        selected_count = len(self.assembler.selected_timelines)
        self.controls.timelines_group.setTitle(f"Timelines ({selected_count if selected_count else 'All'})")
        self.controls.select_no_timelines_button.setEnabled(idle and selected_count > 0)
        self.controls.balance_button.setEnabled(idle and scanned)
        self.controls.longest_button.setEnabled(idle and scanned)
        self.controls.shuffle_button.setEnabled(idle and scanned)
        self.music_panel.setEnabled(idle)
        self.models_panel.setEnabled(idle)
        self.controls.classify_timelines_button.setEnabled(idle and bool(self.classification_labels()) and any(
            clip.has_audio for index in self.target_timelines for clip in self.assembler.tracks[index]))
        self.controls.classification_stop_button.setEnabled(
            self.running and self.classifying_music and self.classification_timer.isActive())
        self.controls.normalization_stop_button.setEnabled(self.running and self.normalizing_audio)
        self.controls.create_button.setEnabled(idle and bool(self.clips))
        self.controls.scan_stop_button.setEnabled(self.loading and not self.scan_stop_requested)
        self.controls.export_button.setEnabled(idle and all(self.assembler.tracks)
                                                and any(box.isChecked() for box in self.assembler.division_checkboxes)
                                                and (self.combine.isChecked() or self.controls.render_timelines.isChecked()))
        for assembler in self.assemblers:
            for checkbox in assembler.division_checkboxes:
                checkbox.setEnabled(idle)
        self.controls.stop_button.setEnabled(self.running and
                                             (not self.classifying_music or self.classification_timer.isActive()))
        self.render_panel.setEnabled(idle)
        self.combine.setEnabled(idle)
        self.controls.render_timelines.setEnabled(idle)
        self.controls.remove_timelines.setEnabled(idle and self.combine.isChecked()
                                                  and self.controls.render_timelines.isChecked())
        self.audio_panel.setEnabled(idle)
        self.preview.audio_controls.setEnabled(
            idle and isinstance(self.selected_clip, Clip) and self.selected_clip.has_audio
        )
        self.controls.normalize_button.setEnabled(
            idle and self.audio_codec.currentData() != "none"
            and self.normalization.currentText() == "True Peak"
            and any(isinstance(clip, Clip) and clip.has_audio and str(clip.path) not in self.audio_muted
                    for clip in self.clips)
        )
        self.output_panel.setEnabled(idle)
        self.library.setEnabled(idle)
        removable = idle and bool(self.library.selectedItems())
        self.controls.remove_button.setEnabled(removable)
        self.controls.select_none_button.setEnabled(removable)
        self.remove_sources_button.setEnabled(removable)
        self.check_videos_button.setEnabled(idle and bool(self.clips))
        self.active_scans.setVisible(self.loading)
        self.bypass_button.setVisible(self.loading)
        self.update_failure_count()
        self.remove_missing_button.setEnabled(idle and bool(self.missing_sources))
        self.clear_sources_button.setEnabled(idle and bool(self.clips))
        self.parallel_scanning.setEnabled(idle)
        self.scan_threads.setEnabled(idle)
        for assembler in self.assemblers:
            assembler.divisions.setEnabled(idle)
            assembler.columns.setEnabled(idle)
        self.grid_assembly.rows.setEnabled(idle)
        selected = self.selected_clips
        count = sum(clip in selected for track in self.assembler.tracks for clip in track)
        self.controls.clips_group.setTitle(f"Clips ({count})")
        earlier = idle and any(track[i] in selected and track[i - 1] not in selected
                               for track in self.assembler.tracks for i in range(1, len(track)))
        later = idle and any(track[i] in selected and track[i + 1] not in selected
                             for track in self.assembler.tracks for i in range(len(track) - 1))
        self.controls.forward_button.setEnabled(later)
        self.controls.start_button.setEnabled(earlier)
        self.controls.backward_button.setEnabled(earlier)
        self.controls.end_button.setEnabled(later)

    def choose_export(self):
        self.update_missing_sources()
        if not self.output_folder.text().strip():
            self.window.statusBar().showMessage(
                "Export stopped: select an output folder in Output Settings."
            )
            return
        aspect = "Landscape" if self.assembler.grid else "Vertical"
        filename = self.filename_format.text().format_map({
            "project": self.project_name.text(),
            "aspect-ratio": aspect,
            "aspect": aspect,
            "ratio": aspect,
            "date": date.today().isoformat(),
        })
        self.start_export(Path(self.output_folder.text()) / filename)

    def source_audio_key(self, clip):
        stat = clip.path.stat()
        return [str(clip.path.resolve()), stat.st_size, stat.st_mtime_ns, clip.duration]

    def mix_cache_key(self, tracks, config):
        return json.dumps([
            "mix-v5", self.controls.render_timelines.isChecked(), config.audio_codec, config.fps,
            [[self.source_audio_key(clip) + [clip.has_audio, clip_duration(clip, config),
              config.audio_gains.get(str(clip.path)), str(clip.path) in config.audio_muted]
              for clip in track] for track in tracks],
        ])

    def normalize_audio(self):
        self.export_directory = tempfile.TemporaryDirectory(prefix="fastvideoassembly-")
        self.export_jobs = []
        self.measurement_keys = {}
        self.measurement_cache_keys = {}
        self.audio_peaks = {}
        self.column_cleanup = {}
        self.replace_outputs = set()
        self.normalizing_audio = True
        for clip in self.clips:
            if isinstance(clip, Clip) and clip.has_audio and str(clip.path) not in self.audio_muted:
                cache_key = json.dumps(["source-v1", self.source_audio_key(clip)])
                if cache_key in self.normalization_cache:
                    self.audio_peaks[clip.path] = float(self.normalization_cache[cache_key])
                    continue
                index = len(self.export_jobs)
                self.measurement_keys[index] = clip.path
                self.measurement_cache_keys[index] = cache_key
                self.export_jobs.append((clip.path, clip.duration, peak_measurement_arguments(clip)))
        config = self.render_config()
        tracks_per_division = self.assembler.tracks_per_division
        graph_root = Path(self.export_directory.name)
        if self.combine.isChecked():
            for division, checkbox in enumerate(self.assembler.division_checkboxes):
                tracks = self.assembler.tracks[division * tracks_per_division:(division + 1) * tracks_per_division]
                if not checkbox.isChecked() or not all(tracks):
                    continue
                cache_key = self.mix_cache_key(tracks, config)
                if not any(clip.has_audio and str(clip.path) not in config.audio_muted
                           for track in tracks for clip in track):
                    continue
                path = graph_root / f"FINAL_{division + 1}.mp4"
                if cache_key in self.normalization_cache:
                    self.audio_peaks[path] = float(self.normalization_cache[cache_key])
                    continue
                duration = max(sum(clip_duration(clip, config) for clip in track) for track in tracks)
                index = len(self.export_jobs)
                self.measurement_keys[index] = path
                self.measurement_cache_keys[index] = cache_key
                self.export_jobs.append((
                    path, duration, partial(
                        division_arguments, tracks, duration, path,
                        graph_root / f"mix{division}.ffgraph", config, self.audio_peaks, measure=True,
                    ),
                ))
        self.export_groups = [("Normalize Audio", 0, len(self.export_jobs))]
        self.export_index = 0
        self.stop_requested = False
        self.progress.setValue(0)
        if not self.controls.keep_logs.isChecked():
            self.log.clear()
        for path, peak in self.audio_peaks.items():
            self.log.appendPlainText(f"Reusing saved audio measurement {path}: true peak {peak} dBTP")
        self.log_dock.show()
        if not self.export_jobs:
            self.export_directory.cleanup()
            self.export_directory = None
            self.normalizing_audio = False
            self.progress.setRange(0, 1000)
            self.progress.setValue(1000)
            self.progress.setFormat("Normalize Audio - %p%")
            self.window.statusBar().showMessage("Normalize Audio complete: saved measurements reused")
            return
        self.running = True
        self.update_enabled()
        self.start_export_job()

    def start_export(self, output):
        self.normalizing_audio = False
        count = len(self.assembler.tracks)
        tracks_per_division = self.assembler.tracks_per_division
        division_starts = [
            index * tracks_per_division
            for index, checkbox in enumerate(self.assembler.division_checkboxes) if checkbox.isChecked()
        ]
        columns = [output.with_name(f"{output.stem}_{timeline_name(index)}.mp4") for index in range(count)]
        finals = [
            output.with_name(f"{output.stem}_FINAL{suffix}.mp4")
            for suffix in ([""] if count == tracks_per_division else [
                "_" + "".join(timeline_name(index) for index in range(start, start + tracks_per_division))
                for start in range(0, count, tracks_per_division)
            ])
        ]
        render_timelines = self.controls.render_timelines.isChecked()
        targets = (
            [columns[index] for start in division_starts for index in range(start, start + tracks_per_division)]
            if render_timelines else []
        ) + ([finals[start // tracks_per_division] for start in division_starts] if self.combine.isChecked() else [])
        existing = [path for path in targets if path.exists()]
        self.replace_outputs = set()
        if existing:
            dialog = QMessageBox(self.window)
            dialog.setIcon(QMessageBox.Icon.Warning)
            dialog.setWindowTitle("Output files already exist")
            dialog.setText(
                "Replace these files and continue rendering?\n\n"
                + "\n".join(str(path) for path in existing)
            )
            replace = dialog.addButton("Replace files and continue", QMessageBox.ButtonRole.AcceptRole)
            cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
            dialog.setDefaultButton(cancel)
            dialog.setEscapeButton(cancel)
            dialog.exec()
            if dialog.clickedButton() != replace:
                return
            self.replace_outputs = set(existing)
        self.export_directory = tempfile.TemporaryDirectory(prefix="fastvideoassembly-")
        graph_root = Path(self.export_directory.name)
        config = self.render_config()
        self.export_config = config
        self.export_jobs = []
        self.export_groups = []
        self.measurement_keys = {}
        self.measurement_cache_keys = {}
        self.audio_peaks = {}
        durations = [
            sum(clip_duration(clip, config) for clip in track)
            for track in self.assembler.tracks
        ]
        scheduled_measurements = set()
        self.column_cleanup = {}
        for division_start in division_starts:
            division_group_start = len(self.export_jobs)
            for index in range(division_start, division_start + tracks_per_division):
                track, path = self.assembler.tracks[index], columns[index]
                group_start = len(self.export_jobs)
                graph_path = graph_root / f"column{index}.ffgraph"
                for clip in track:
                    if (
                        config.audio_codec != "none"
                        and config.normalization == "True Peak"
                        and clip.has_audio
                        and str(clip.path) not in config.audio_muted
                        and str(clip.path) not in config.audio_gains
                        and clip.path not in scheduled_measurements
                    ):
                        cache_key = json.dumps(["source-v1", self.source_audio_key(clip)])
                        scheduled_measurements.add(clip.path)
                        if cache_key in self.normalization_cache:
                            self.audio_peaks[clip.path] = float(self.normalization_cache[cache_key])
                            continue
                        self.measurement_cache_keys[len(self.export_jobs)] = cache_key
                        self.measurement_keys[len(self.export_jobs)] = clip.path
                        self.export_jobs.append(
                            (clip.path, clip.duration, peak_measurement_arguments(clip))
                        )
                if render_timelines:
                    self.column_cleanup[len(self.export_jobs)] = [graph_path]
                    self.export_jobs.append((
                        path, durations[index],
                        partial(column_arguments, track, path, graph_path, config, self.audio_peaks),
                    ))
                    self.export_groups.append((f"Division {division_start // tracks_per_division + 1} - {timeline_name(index)}", group_start, len(self.export_jobs)))
            if self.combine.isChecked():
                output = finals[division_start // tracks_per_division]
                group_columns = columns[division_start:division_start + tracks_per_division]
                duration = max(durations[division_start:division_start + tracks_per_division])
                group_start = len(self.export_jobs) if render_timelines else division_group_start
                group_tracks = self.assembler.tracks[division_start:division_start + tracks_per_division]
                graph_path = graph_root / f"composition{division_start // tracks_per_division}.ffgraph"
                if config.audio_codec != "none" and config.normalization == "True Peak":
                    cache_key = self.mix_cache_key(group_tracks, config)
                    if not any(clip.has_audio and str(clip.path) not in config.audio_muted
                               for track in group_tracks for clip in track):
                        self.audio_peaks[output] = -math.inf
                    elif cache_key in self.normalization_cache:
                        self.audio_peaks[output] = float(self.normalization_cache[cache_key])
                    else:
                        self.measurement_cache_keys[len(self.export_jobs)] = cache_key
                        self.measurement_keys[len(self.export_jobs)] = output
                        self.export_jobs.append(
                            (
                                output,
                                duration,
                                partial(
                                    division_arguments, group_tracks, duration, output,
                                    graph_root / f"mix{division_start}.ffgraph", config, self.audio_peaks, measure=True,
                                ),
                            )
                        )
                if render_timelines:
                    args = partial(composition_arguments, group_columns, duration, output, graph_path, config)
                else:
                    segments = division_segments(group_tracks, config)
                    if len(segments) == 1:
                        args = partial(division_arguments, group_tracks, duration, output, graph_path, config, self.audio_peaks)
                    else:
                        segment_paths = []
                        for segment_index, (first, last) in enumerate(segments):
                            segment_path = graph_root / f"division{division_start}-segment{segment_index}.nut"
                            segment_paths.append(segment_path)
                            self.export_jobs.append((
                                segment_path, float((last - first) / Fraction(config.fps)),
                                partial(division_segment_arguments, group_tracks, first, last,
                                        segment_path, segment_path.with_suffix(".ffgraph"), config,
                                        self.audio_peaks),
                            ))
                        args = partial(join_division_arguments, segment_paths, group_tracks, duration, output,
                                       graph_root / f"division{division_start}.ffconcat", config, self.audio_peaks)
                        self.column_cleanup[len(self.export_jobs)] = segment_paths
                self.export_jobs.append((output, duration, args))
                if render_timelines and self.controls.remove_timelines.isChecked():
                    self.column_cleanup[len(self.export_jobs) - 1] = group_columns
                self.export_groups.append((f"Division {division_start // tracks_per_division + 1} - " + ("FINAL" if count == tracks_per_division else "FINAL " + "".join(timeline_name(i) for i in range(division_start, division_start + tracks_per_division))), group_start, len(self.export_jobs)))
        self.export_index = 0
        self.stop_requested = False
        self.progress.setValue(0)
        if not self.controls.keep_logs.isChecked():
            self.log.clear()
        for path, peak in self.audio_peaks.items():
            self.log.appendPlainText(f"Reusing saved audio measurement {path}: true peak {peak} dBTP")
        self.log_dock.show()
        self.running = True
        self.update_enabled()
        self.start_export_job()

    def start_export_job(self):
        self.group_name, self.group_start, self.group_end = next(
            group for group in self.export_groups
            if group[1] <= self.export_index < group[2]
        )
        if self.export_index == self.group_start:
            self.group_started = monotonic()
            self.progress.setRange(0, 1000)
            self.progress.setValue(0)
        self.stage_seconds = 0.0
        self.stage_started = monotonic()
        self.render_frames_per_second = 0.0
        path, self.stage_duration, args = self.export_jobs[self.export_index]
        measuring = self.export_index in self.measurement_keys
        self.measuring_audio = measuring
        self.measurement_seconds = {}
        if callable(args) and not measuring:
            if (
                args.func in (composition_arguments, division_arguments)
                and self.export_config.audio_codec != "none"
                and self.export_config.normalization == "True Peak"
            ):
                args = args(peak=self.audio_peaks[path])
            else:
                args = args()
        operation = "Measuring audio" if measuring else "Rendering"
        self.stage_description = f"{operation} - {path.name}"
        self.update_export_progress()
        self.runtime_timer.start()
        if measuring:
            self.start_measurement_batch()
            return
        self.log.appendPlainText(f"{operation} {path}\n")
        if path in self.replace_outputs:
            args[args.index("-n")] = "-y"
        self.render_task = MediaTask(MediaCommand(self.ffmpeg, args), self)
        self.render_task.progress.connect(self.render_progress)
        self.render_task.stderr.connect(self.log.appendPlainText)
        self.render_task.finished.connect(self.render_finished)
        self.render_task.start()

    def start_measurement_batch(self):
        self.measurement_failure = None
        self.measurement_last = self.export_index
        self.measurement_seconds = {}
        for index in range(self.export_index, min(len(self.export_jobs), self.export_index + self.analysis_workers.value())):
            if index not in self.measurement_keys:
                break
            path, _duration, args = self.export_jobs[index]
            if index > self.export_index and (callable(args) or callable(self.export_jobs[self.export_index][2])):
                break
            if callable(args):
                args = args()
            task = MediaTask(MediaCommand(self.ffmpeg, args), self)
            self.measurement_processes[task] = index
            self.measurement_seconds[index] = 0.0
            task.progress.connect(partial(self.measurement_progress, task))
            task.stderr.connect(self.log.appendPlainText)
            task.finished.connect(partial(self.measurement_finished, task))
            self.measurement_last = index
            self.log.appendPlainText(f"Measuring audio {path}\n")
            task.start()
        self.update_export_progress()

    def measurement_progress(self, task, progress):
        index = self.measurement_processes[task]
        self.measurement_seconds[index] = max(
            self.measurement_seconds[index],
            min(self.export_jobs[index][1] * 0.999, progress.time.total_seconds()),
        )
        self.stage_seconds = sum(self.measurement_seconds.values())
        self.update_export_progress()

    def measurement_finished(self, task):
        index = self.measurement_processes.pop(task)
        if task.future.exception() is not None:
            self.measurement_failure = task
        elif not self.stop_requested:
            first = task.lines.index("{")
            measured = json.loads("\n".join(task.lines[first:task.lines.index("}", first) + 1]))
            self.audio_peaks[self.measurement_keys[index]] = float(measured["input_tp"])
            self.normalization_cache[self.measurement_cache_keys[index]] = measured["input_tp"]
            self.save_active_state()
            self.update_preview_audio()
            self.measurement_seconds[index] = self.export_jobs[index][1]
            self.stage_seconds = sum(self.measurement_seconds.values())
            self.log.appendPlainText(
                f"Audio measured {self.export_jobs[index][0].name}: "
                f"{self.export_jobs[index][1]:.1f} s, true peak {measured['input_tp']} dBTP"
            )
            self.update_runtime()
        task.deleteLater()
        if self.measurement_processes:
            return
        self.stage_seconds = sum(self.measurement_seconds.values())
        self.update_export_progress()
        self.export_index = self.measurement_last
        failure = self.measurement_failure
        self.advance_export(failure is None)
        if failure is not None:
            failure.future.result()

    def stop_export(self):
        self.stop_requested = True
        self.log_dock.show()
        self.log.appendPlainText("Stop requested. Waiting for active work to exit")
        self.window.statusBar().showMessage("Stop requested. Waiting for active work to exit")
        if self.classifying_music:
            if self.classification_prepare_timer.isActive():
                self.classification_prepare_timer.stop()
                self.save_active_state()
                self.classification_finished(0, QProcess.ExitStatus.NormalExit)
                return
            if self.classification_process.state() == QProcess.ProcessState.Starting:
                return
            subprocess.run(["taskkill", "/PID", str(self.classification_process.processId()), "/T", "/F"],
                           check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        elif self.measurement_processes:
            for process in list(self.measurement_processes):
                process.stop()
        else:
            self.render_task.stop()

    def render_progress(self, progress):
        self.render_frames_per_second = progress.fps
        self.stage_seconds = max(
            self.stage_seconds, min(self.stage_duration * 0.999, progress.time.total_seconds()),
        )
        self.update_export_progress()

    def update_export_progress(self):
        total = sum(job[1] for job in self.export_jobs[self.group_start:self.group_end])
        completed = sum(job[1] for job in self.export_jobs[self.group_start:self.export_index]) + self.stage_seconds
        fraction = completed / total
        self.progress.setRange(0, 0 if self.measuring_audio and not self.stage_seconds else 1000)
        self.progress.setValue(min(999, int(fraction * 1000)) if fraction < 1 else 1000)
        self.update_runtime()

    def update_runtime(self):
        elapsed_seconds = monotonic() - self.group_started
        elapsed = timestamp(elapsed_seconds)
        total = sum(job[1] for job in self.export_jobs[self.group_start:self.group_end])
        completed = sum(job[1] for job in self.export_jobs[self.group_start:self.export_index]) + self.stage_seconds
        eta = timestamp(elapsed_seconds * (total - completed) / completed) if completed else "--:--:--"
        if self.measuring_audio:
            rate = self.stage_seconds / (monotonic() - self.stage_started) if self.stage_seconds else 0.0
            remaining = sum(self.export_jobs[index][1] for index in self.measurement_seconds) - self.stage_seconds
            audio_eta = timestamp(remaining / rate) if self.stage_seconds else "--:--:--"
            self.progress.setFormat(
                f"{self.group_name} - Measuring audio" + (" - %p%" if self.stage_seconds else "")
                + f" - {rate:.1f} s/s - ETA {audio_eta}"
            )
        else:
            timing = f"Runtime {elapsed}" if completed / total < 0.49 else f"ETA {eta}"
            self.progress.setFormat(
                f"{self.group_name} - %p% - {self.render_frames_per_second:.1f} it/s - {timing}"
            )
        if self.stop_requested:
            self.window.statusBar().showMessage("Stop requested. Waiting for active work to exit")
        elif self.measuring_audio:
            self.window.statusBar().showMessage(self.stage_description)
        else:
            self.window.statusBar().showMessage(
                f"{self.stage_description}. Runtime {elapsed}"
            )

    def render_finished(self):
        task = self.render_task
        success = task.future.exception() is None
        if success and not self.stop_requested:
            self.stage_seconds = self.stage_duration
            self.update_export_progress()
        task.deleteLater()
        self.advance_export(success)
        task.future.result()

    def advance_export(self, success):
        if success and not self.stop_requested and self.export_index in self.column_cleanup:
            for path in self.column_cleanup[self.export_index]:
                path.unlink()
        if (
            success
            and not self.stop_requested
            and self.export_index + 1 < len(self.export_jobs)
        ):
            self.export_index += 1
            self.start_export_job()
            return
        self.end_export(
            "Rendering stopped" if self.stop_requested else "Processing complete" if success else "Processing failed"
        )

    def end_export(self, result):
        self.runtime_timer.stop()
        self.running = False
        self.normalizing_audio = False
        self.window.statusBar().showMessage(
            f"{result} - {self.export_jobs[self.export_index][0]}"
        )
        self.log.appendPlainText(f"{result} - {self.export_jobs[self.export_index][0]}")
        self.update_enabled()
        self.export_directory.cleanup()
        self.export_directory = None

    def check_updates(self):
        dialog = UpdateDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def install_explorer(self):
        integrations.install(self.launcher_module)
        self.window.statusBar().showMessage(
            "Installed FastVideoAssembly in File Explorer"
        )

    def eventFilter(self, watched, event):
        if (
            event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)
            and not self.loading
            and not self.running
            and event.mimeData().hasUrls()
            and all(url.isLocalFile() for url in event.mimeData().urls())
        ):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            if event.type() == QEvent.Type.Drop:
                self.add_paths([url.toLocalFile() for url in event.mimeData().urls()])
            return True
        if event.type() == QEvent.Type.Close:
            if self.running or self.loading:
                event.ignore()
                return True
            self.preview.cancel_audio()
            if self.preview.audio_tasks:
                event.ignore()
                for task in self.preview.audio_tasks:
                    task.stop()
                    task.finished.connect(self.window.close)
                return True
            self.preview.player.stop()
            self.preview.set_clip(None)
            self.settings.setValue("mainWindow/geometry", self.window.saveGeometry())
            self.settings.setValue("mainWindow/state", self.window.saveState(1))
            self.save_active_state()
        return super().eventFilter(watched, event)


def main(ffmpeg="ffmpeg", ffprobe="ffprobe", launcher_module=integrations.APP_MODULE):
    args = sys.argv[1:]
    if "--debug" in args:
        os.environ["QT_WIN_DEBUG_CONSOLE"] = "new"
    else:
        os.environ.pop("QT_WIN_DEBUG_CONSOLE", None)
    paths = [arg for arg in args if arg not in ("-NoProfile", "-Minimize", "--debug")]
    if paths == ["--install-explorer"]:
        return integrations.install(launcher_module)
    app = QApplication([sys.argv[0], *paths])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName(APP_NAME)
    controller = Application(
        ffmpeg, ffprobe, paths=paths, launcher_module=launcher_module,
        no_profile="-NoProfile" in args, minimize="-Minimize" in args,
    )
    controller.window.show()
    return app.exec()
