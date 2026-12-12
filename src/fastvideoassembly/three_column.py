"""Timeline editors and shared assembly controls."""

import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .assembly import balance, timeline_name
from .timeline import TRACK_HEIGHT, move_clips


class TimelineSegment(pg.BarGraphItem):
    def __init__(self, controller, assembler, column, index, **options):
        super().__init__(**options)
        self.setFlag(self.GraphicsItemFlag.ItemClipsChildrenToShape)
        self.controller = controller
        self.assembler = assembler
        self.column = column
        self.index = index

    def hoverEvent(self, event):
        if not self.controller.running and not self.controller.loading:
            event.acceptDrags(Qt.MouseButton.LeftButton)

    def mouseDragEvent(self, event):
        controller = self.controller
        if event.button() != Qt.MouseButton.LeftButton or controller.running or controller.loading:
            event.ignore()
            return
        event.accept()
        assembler = self.assembler
        timeline = assembler.timeline
        track = assembler.tracks[self.column]
        _column, start, end, y = assembler.track_bounds[self.column]
        if event.isStart():
            selected = controller.selected_clips
            controller.select_clip(track[self.index], sync_source=track[self.index] not in selected)
            self.dragged_clips = controller.selected_clips
            self.marker = pg.PlotCurveItem(pen=pg.mkPen(QApplication.palette().text().color(), width=3))
            timeline.addItem(self.marker, ignoreBounds=True)
        point = timeline.getViewBox().mapSceneToView(event.scenePos())
        valid = abs(point.y() - y) <= TRACK_HEIGHT / 2 and start <= point.x() <= end
        reordered, position = move_clips(track, self.dragged_clips, point.x() - start, controller.render_config())
        self.marker.setData([start + position] * 2, [y - 0.4, y + 0.4])
        self.marker.setVisible(valid)
        if event.isFinish():
            timeline.removeItem(self.marker)
            if valid and reordered != track:
                track[:] = reordered
                controller.finish_timeline_edit()


class AssemblyEditor(QWidget):
    def __init__(self, controller, *, grid):
        super().__init__()
        self.grid = grid
        self.key = "grid" if grid else "assembly"
        settings = controller.settings
        dimensions = QHBoxLayout()
        if grid:
            self.rows = QComboBox()
            self.rows.setAccessibleName("Rows")
            for number in range(2, 7):
                self.rows.addItem(str(number), number)
            self.rows.setCurrentIndex(self.rows.findData(settings.value("grid/rows", 2, type=int)))
            dimensions.addWidget(QLabel("Rows"))
            dimensions.addWidget(self.rows)
        self.columns = QComboBox()
        for number in range(2, 7) if grid else (3, 4):
            self.columns.addItem(str(number), number)
        columns = settings.value(f"{self.key}/columns", 2 if grid else 3, type=int)
        self.columns.setCurrentIndex(self.columns.findData(columns))
        self.columns.setAccessibleName("Columns")
        self.divisions = QSpinBox()
        self.divisions.setRange(1, 100)
        self.divisions.setValue(settings.value(f"{self.key}/divisions", 1, type=int))
        self.divisions.setAccessibleName("Divisions")
        dimensions.addWidget(QLabel("Columns"))
        dimensions.addWidget(self.columns)
        dimensions.addWidget(QLabel("Divisions"))
        dimensions.addWidget(self.divisions)
        dimensions.addStretch()
        self.selected_timelines = set()
        self.reset_tracks()
        self.division_checkboxes = []
        self.render_divisions = {}
        layout = QVBoxLayout(self)
        self.timeline = pg.PlotWidget()
        self.timeline.setAccessibleName(
            "Timelines with a shared time axis in seconds"
        )
        self.timeline.setLabel("bottom", "Time", units="s")
        self.timeline.getAxis("left").setTicks([])
        self.timeline.setMouseEnabled(x=True, y=False)
        self.timeline.setMenuEnabled(False)
        self.timeline.hideButtons()
        self.timeline.scene().sigMouseClicked.connect(controller.timeline_clicked)
        if grid:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(self.timeline)
            layout.addWidget(scroll, 1)
        else:
            layout.addWidget(self.timeline, 1)
        layout.addLayout(dimensions)

        def resize_tracks():
            settings.setValue(f"{self.key}/columns", self.columns.currentData())
            settings.setValue(f"{self.key}/divisions", self.divisions.value())
            if grid:
                settings.setValue("grid/rows", self.row_count)
            self.reset_tracks()
            controller.save_active_state()
            controller.refresh()

        self.divisions.valueChanged.connect(resize_tracks)
        self.columns.currentIndexChanged.connect(resize_tracks)
        if grid:
            self.rows.currentIndexChanged.connect(resize_tracks)

    @property
    def row_count(self):
        return self.rows.currentData() if self.grid else 1

    @property
    def tracks_per_division(self):
        return self.row_count * self.columns.currentData()

    def reset_tracks(self):
        self.selected_timelines.clear()
        self.tracks = [[] for _ in range(self.tracks_per_division * self.divisions.value())]

    def division_checkbox(self, division, settings):
        key = f"{self.key}/render_division_{division}"
        if division not in self.render_divisions:
            self.render_divisions[division] = settings.value(key, True, type=bool)

        def set_checked(checked):
            self.render_divisions[division] = checked
            settings.setValue(key, checked)

        checkbox = QCheckBox()
        checkbox.setAccessibleName(f"Render Division {division}")
        checkbox.setChecked(self.render_divisions[division])
        checkbox.toggled.connect(set_checked)
        return checkbox

    def track_name(self, index):
        name = timeline_name(index)
        if self.grid:
            row, column = divmod(index % self.tracks_per_division, self.columns.currentData())
            name += f" (R{row + 1} C{column + 1})"
        return name

    def rebalance(self, clips):
        eligible = [clip for clip in clips if (clip.landscape if self.grid else clip.portrait)]
        self.tracks = balance(eligible, track_count=self.tracks_per_division * self.divisions.value())


class AssemblyControls(QWidget):
    def __init__(self, controller):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        selection_groups = QHBoxLayout()
        layout.addLayout(selection_groups)
        self.timelines_group = QGroupBox("Timelines (All)")
        timelines_layout = QVBoxLayout(self.timelines_group)
        ordering_buttons = QGridLayout()
        timelines_layout.addLayout(ordering_buttons)
        timelines_layout.addStretch()
        self.balance_button = QPushButton("Shortest First")
        self.balance_button.clicked.connect(controller.sort_timelines)
        ordering_buttons.addWidget(self.balance_button, 0, 0)
        self.longest_button = QPushButton("Longest First")
        self.longest_button.clicked.connect(
            lambda: controller.sort_timelines(longest_first=True)
        )
        ordering_buttons.addWidget(self.longest_button, 0, 1)
        self.shuffle_button = QPushButton("Shuffle")
        self.shuffle_button.clicked.connect(controller.shuffle_timelines)
        ordering_buttons.addWidget(self.shuffle_button, 1, 0)
        self.select_no_timelines_button = QPushButton("Select None")
        self.select_no_timelines_button.clicked.connect(controller.clear_timeline_selection)
        ordering_buttons.addWidget(self.select_no_timelines_button, 1, 1)
        self.classify_timelines_button = QPushButton("Audio Classification")
        self.classify_timelines_button.clicked.connect(lambda: controller.classify_music(timelines=True))
        ordering_buttons.addWidget(self.classify_timelines_button, 2, 0)
        self.classification_stop_button = QPushButton("Stop")
        self.classification_stop_button.setAccessibleName("Stop audio classification")
        self.classification_stop_button.clicked.connect(controller.stop_export)
        ordering_buttons.addWidget(self.classification_stop_button, 2, 1)
        self.normalize_button = QPushButton("Normalize Audio")
        self.normalize_button.setToolTip("Measure missing True Peak adjustments and reuse saved measurements.")
        self.normalize_button.clicked.connect(controller.normalize_audio)
        ordering_buttons.addWidget(self.normalize_button, 3, 0)
        self.normalization_stop_button = QPushButton("Stop")
        self.normalization_stop_button.setAccessibleName("Stop audio normalization")
        self.normalization_stop_button.clicked.connect(controller.stop_export)
        ordering_buttons.addWidget(self.normalization_stop_button, 3, 1)
        self.sticky_timeline_selections = QCheckBox("Sticky timeline selections")
        self.sticky_timeline_selections.setChecked(
            controller.settings.value("assembly/stickyTimelineSelections", True, type=bool)
        )
        self.sticky_timeline_selections.toggled.connect(
            lambda checked: controller.settings.setValue("assembly/stickyTimelineSelections", checked)
        )
        self.sticky_timeline_selections.toggled.connect(controller.set_sticky_timeline_selections)
        timelines_layout.addWidget(self.sticky_timeline_selections)
        selection_groups.addWidget(self.timelines_group, 1)
        self.clips_group = QGroupBox("Clips (0)")
        clips_layout = QVBoxLayout(self.clips_group)
        clip_buttons = QGridLayout()
        clips_layout.addLayout(clip_buttons)
        clips_layout.addStretch()
        self.forward_button = QPushButton("Move Forward")
        self.forward_button.clicked.connect(lambda: controller.move_selected_clips("forward"))
        self.backward_button = QPushButton("Move Backward")
        self.backward_button.clicked.connect(lambda: controller.move_selected_clips("backward"))
        self.start_button = QPushButton("Move to Start")
        self.start_button.clicked.connect(lambda: controller.move_selected_clips("start"))
        self.end_button = QPushButton("Move to End")
        self.end_button.clicked.connect(lambda: controller.move_selected_clips("end"))
        self.remove_button = QPushButton("Remove selected")
        self.remove_button.clicked.connect(controller.remove_selected_clip)
        self.select_none_button = QPushButton("Select None")
        self.select_none_button.clicked.connect(controller.library.clearSelection)
        for index, button in enumerate(
            (
                self.forward_button,
                self.backward_button,
                self.start_button,
                self.end_button,
                self.select_none_button,
                self.remove_button,
            )
        ):
            clip_buttons.addWidget(button, index // 2, index % 2)
        grids = (ordering_buttons, clip_buttons)
        column_width = max(
            grid.itemAt(i).widget().minimumSizeHint().width()
            for grid in grids for i in range(grid.count())
        )
        for grid in grids:
            for column in range(2):
                grid.setColumnMinimumWidth(column, column_width)
                grid.setColumnStretch(column, 1)
        self.sticky_clip_selections = QCheckBox("Sticky clip selections")
        self.sticky_clip_selections.setChecked(
            controller.settings.value("assembly/stickyClipSelections", True, type=bool)
        )
        self.sticky_clip_selections.toggled.connect(
            lambda checked: controller.settings.setValue("assembly/stickyClipSelections", checked)
        )
        self.sticky_clip_selections.toggled.connect(controller.set_sticky_clip_selections)
        clips_layout.addWidget(self.sticky_clip_selections)
        selection_groups.addWidget(self.clips_group, 1)
        layout.addWidget(controller.combine)
        self.render_timelines = QCheckBox("Render interim timelines")
        self.render_timelines.setChecked(controller.settings.value("assembly/renderTimelines", True, type=bool))
        self.render_timelines.toggled.connect(
            lambda checked: controller.settings.setValue("assembly/renderTimelines", checked)
        )
        self.render_timelines.toggled.connect(controller.update_enabled)
        layout.addWidget(self.render_timelines)
        self.remove_timelines = QCheckBox("Delete timelines after final render")
        self.remove_timelines.setChecked(controller.settings.value("assembly/removeTimelines", False, type=bool))
        self.remove_timelines.toggled.connect(
            lambda checked: controller.settings.setValue("assembly/removeTimelines", checked)
        )
        layout.addWidget(self.remove_timelines)
        controller.combine.toggled.connect(controller.update_enabled)
        self.keep_logs = QCheckBox("Keep logs between runs")
        layout.addWidget(self.keep_logs)
        export_row = QGridLayout()
        self.create_button = QPushButton("Create Timelines")
        self.create_button.setProperty("buttonSize", "large")
        self.create_button.clicked.connect(controller.create_timelines)
        export_row.addWidget(self.create_button, 0, 0)
        self.scan_stop_button = QPushButton("Stop")
        self.scan_stop_button.setProperty("buttonSize", "large")
        self.scan_stop_button.setAccessibleName("Stop timeline scanning")
        self.scan_stop_button.setToolTip("Stop after active scans finish. Create Timelines to continue.")
        self.scan_stop_button.clicked.connect(controller.stop_scanning)
        export_row.addWidget(self.scan_stop_button, 0, 1)
        self.export_button = QPushButton("Render")
        self.export_button.setProperty("variant", "primary")
        self.export_button.setProperty("buttonSize", "large")
        self.export_button.clicked.connect(controller.choose_export)
        export_row.addWidget(self.export_button, 1, 0)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setProperty("buttonSize", "large")
        self.stop_button.setAccessibleName("Stop rendering")
        self.stop_button.clicked.connect(controller.stop_export)
        export_row.addWidget(self.stop_button, 1, 1)
        export_row.setColumnStretch(0, 1)
        layout.addLayout(export_row)
