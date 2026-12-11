"""PyQt6 explorer for the streams exposed by libfreenect2."""

import sys
import shutil
import os
from datetime import datetime
from pathlib import Path
from time import monotonic

from PyQt6.QtCore import Qt, pyqtSignal, QProcess, QUrl, QStandardPaths, QTimer
from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QDesktopServices
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
    QScrollArea, QSpinBox, QTabWidget, QTextEdit, QVBoxLayout, QBoxLayout, QLayout,
    QWidget,
)

from capture import CaptureThread, available_pipelines, display_image
from gestures import GestureThread
from sign_commands import Templates, ActivationGate, ActionRegistry
from alphabet_model import AlphabetModel
from dynamic_gestures import DYNAMIC_GESTURES, GESTURE_SYMBOLS, DynamicGestureDetector
from smart_devices import SmartHome
from tuya_qr import merge_into_config
from tuya_qr_dialog import TuyaQrDialog

# Local keys stay outside Git; override with KINECT_SMART_DEVICES=/path/file.json.
SMART_DEVICES_FILE = Path(os.environ.get(
    "KINECT_SMART_DEVICES", Path(__file__).resolve().parent.parent / "smart-devices.json"))


HAND_EDGES = ((0, 1), (1, 2), (2, 3), (3, 4),
              (0, 5), (5, 6), (6, 7), (7, 8),
              (5, 9), (9, 10), (10, 11), (11, 12),
              (9, 13), (13, 14), (14, 15), (15, 16),
              (13, 17), (17, 18), (18, 19), (19, 20), (0, 17))

APPLICATIONS = {
    "terminal": ("x-terminal-emulator", "konsole", "gnome-terminal", "kitty", "alacritty", "xterm"),
    "files": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm"),
    "calculator": ("gnome-calculator", "kcalc", "galculator", "qalculate-gtk"),
    "editor": ("gnome-text-editor", "gedit", "kate", "mousepad", "xed"),
    "vscode": ("code", "codium"),
}


class ImageView(QLabel):
    clicked = pyqtSignal(float, float)

    def __init__(self):
        super().__init__("Connect a Kinect v2 and press Start")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(320, 240)
        self.setStyleSheet("background: #161b23; color: #dce6f1; padding: 10px;")
        self._size = None

    def show_array(self, array, hands=(), letter=None):
        height, width, _ = array.shape
        image = QImage(array.data, width, height, array.strides[0],
                       QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image).scaled(
            960, 640, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation
        )
        if hands or letter:
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for hand in hands:
                points = hand["landmarks"]
                painter.setPen(QPen(QColor("#24d6bc"), 2))
                for start, end in HAND_EDGES:
                    a, b = points[start], points[end]
                    painter.drawLine(round(a[0] * pixmap.width()), round(a[1] * pixmap.height()),
                                     round(b[0] * pixmap.width()), round(b[1] * pixmap.height()))
                painter.setPen(QPen(QColor("#ffdd72"), 4))
                for x, y, _ in points:
                    painter.drawPoint(round(x * pixmap.width()), round(y * pixmap.height()))
            if letter:
                painter.fillRect(8, 8, 180, 64, QColor("#161b23"))
                painter.setPen(QColor("#ffdd72"))
                font = painter.font()
                font.setPointSize(28)
                font.setBold(True)
                painter.setFont(font)
                painter.drawText(18, 54, f"Letra: {letter}")
            painter.end()
        self.setPixmap(pixmap)
        self._size = (width, height)

    def mousePressEvent(self, event):
        pixmap = self.pixmap()
        if pixmap is not None and self._size is not None:
            x = (event.position().x() - (self.width() - pixmap.width()) / 2) / pixmap.width()
            y = (event.position().y() - (self.height() - pixmap.height()) / 2) / pixmap.height()
            if 0 <= x < 1 and 0 <= y < 1:
                self.clicked.emit(x, y)
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    device_message = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Kinect v2 Explorer")
        self.resize(1120, 780)
        self.worker = None
        self.gesture_worker = None
        self.gesture_overlay = None
        self.gesture_received_at = 0.0
        self.command_gate = ActivationGate()
        self.dynamic_detector = DynamicGestureDetector()
        self.dynamic_shown_until = 0.0
        handlers = {"browser": self.open_browser, "terminal": self.open_terminal}
        for name, candidates in APPLICATIONS.items():
            if name != "terminal" and any(shutil.which(candidate) for candidate in candidates):
                handlers[name] = lambda candidates=candidates: self.launch_application(candidates)
        # The worker thread emits this signal; Qt delivers it on the GUI thread.
        self.smart_error = ""
        try:
            self.smart_home = SmartHome(SMART_DEVICES_FILE, notify=self.device_message.emit)
            handlers.update(self.smart_home.handlers())
        except (OSError, ValueError, TypeError) as error:
            self.smart_home = None
            self.smart_error = f"{SMART_DEVICES_FILE.name}: {error}"
        self.actions = ActionRegistry(handlers)
        if self.smart_home is not None:
            self.actions.bindings.update(self.smart_home.bindings())
        self.template_error = ""
        self.base_models = {}
        self.model_errors = {}
        for language in ("LSP", "ASL"):
            try:
                self.base_models[language] = AlphabetModel(language)
            except (OSError, ValueError, KeyError) as error:
                self.model_errors[language] = str(error)
        template_path = Path(QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation)) / "sign-templates.json"
        try:
            self.templates = Templates(template_path)
        except (ValueError, OSError) as error:
            self.templates = None
            self.template_error = str(error)
        self.latest = None
        self.info = None
        self.capability_status = "No capture verified in this session"
        self.capability_probe_complete = False

        self.start_button = QPushButton("Start capture")
        self.stop_button = QPushButton("Stop capture")
        self.snapshot_button = QPushButton("Save frame data (.npz)")
        self.stop_button.setEnabled(False)
        self.snapshot_button.setEnabled(False)
        self.pipeline = QComboBox()
        self.pipeline.addItems(available_pipelines())
        self.pipeline.setToolTip("Depth processing backend; CPU works without GPU support")
        self.extended = QCheckBox("Extended registration")
        self.extended.setToolTip("Include full-resolution depth and color-depth pixel mapping in snapshots")
        self.rgb_stream = QCheckBox("Color stream")
        self.rgb_stream.setChecked(True)
        self.depth_stream = QCheckBox("Infrared + depth streams")
        self.depth_stream.setChecked(True)
        self.preview_fps = QSpinBox()
        self.preview_fps.setRange(1, 30)
        self.preview_fps.setValue(15)
        self.preview_fps.setSuffix(" preview FPS")
        self.gesture_mode = QComboBox()
        self.gesture_mode.addItems(("Off", "Gestures", "Landmarks"))
        self.gesture_mode.setCurrentText("Landmarks")
        self.hand_count = QSpinBox()
        self.hand_count.setRange(1, 4)
        self.hand_count.setValue(2)
        self.hand_count.setSuffix(" hands max")
        self.gesture_status = QLabel("Hand analysis off")
        self.gesture_mode.currentTextChanged.connect(
            lambda mode: self.gesture_status.setText(
                "Hand analysis off" if mode == "Off" else f"Ready: {mode}"
            )
        )
        self.devices = QComboBox()
        self.devices.addItem("First available device", None)
        self.refresh_button = QPushButton("Refresh devices")
        self.refresh_button.clicked.connect(self.refresh_devices)
        self.settings_panel = QGroupBox("Sensor settings (applied when capture starts)")
        settings_layout = QGridLayout(self.settings_panel)

        self.min_depth = QDoubleSpinBox()
        self.min_depth.setRange(0, 9.9)
        self.min_depth.setValue(0.5)
        self.min_depth.setSuffix(" m min")
        self.max_depth = QDoubleSpinBox()
        self.max_depth.setRange(0.1, 10)
        self.max_depth.setValue(4.5)
        self.max_depth.setSuffix(" m max")
        self.bilateral = QCheckBox("Bilateral filter")
        self.bilateral.setChecked(True)
        self.edge_aware = QCheckBox("Edge-aware filter")
        self.edge_aware.setChecked(True)
        self.exposure = QComboBox()
        self.exposure.addItems(("Default", "Auto", "Semi-auto", "Manual"))
        self.compensation = QDoubleSpinBox()
        self.compensation.setRange(-2, 2)
        self.compensation.setSingleStep(0.1)
        self.compensation.setPrefix("Compensation ")
        self.exposure_ms = QDoubleSpinBox()
        self.exposure_ms.setRange(0.1, 66)
        self.exposure_ms.setValue(10)
        self.exposure_ms.setSuffix(" ms")
        self.gain = QDoubleSpinBox()
        self.gain.setRange(1, 4)
        self.gain.setSingleStep(0.1)
        self.gain.setValue(1)
        self.gain.setPrefix("Gain ")
        self.set_led = QCheckBox("Set LED")
        self.led_id = QSpinBox()
        self.led_id.setRange(0, 1)
        self.led_id.setPrefix("LED ")
        self.led_level = QSpinBox()
        self.led_level.setRange(0, 1000)
        self.led_level.setValue(500)
        self.led_level.setPrefix("Level ")
        self.blink_ms = QSpinBox()
        self.blink_ms.setRange(0, 10000)
        self.blink_ms.setSuffix(" ms blink (0 = steady)")

        from pylibfreenect2 import ColorSettingCommand

        self.rgb_command = QComboBox()
        for command in ColorSettingCommand:
            self.rgb_command.addItem(f"{command.name} ({command.value})", command.value)
        self.rgb_command.setCurrentIndex(self.rgb_command.findData(83))
        self.rgb_value = QLineEdit()
        self.rgb_value.setPlaceholderText("Value to write")
        self.rgb_float = QCheckBox("Float")
        self.read_setting = QPushButton("Read RGB setting")
        self.write_setting = QPushButton("Write RGB setting")
        self.read_setting.setEnabled(False)
        self.write_setting.setEnabled(False)
        self.read_setting.clicked.connect(self.query_rgb_setting)
        self.write_setting.clicked.connect(self.write_rgb_setting)

        for row, widgets in enumerate((
            (self.min_depth, self.max_depth, self.bilateral, self.edge_aware),
            (self.exposure, self.compensation, self.exposure_ms, self.gain),
            (self.set_led, self.led_id, self.led_level, self.blink_ms),
        )):
            for column, widget in enumerate(widgets):
                settings_layout.addWidget(widget, row, column)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Processing pipeline:"))
        controls.addWidget(self.pipeline)
        controls.addWidget(self.extended)
        controls.addWidget(self.start_button)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.snapshot_button)
        controls.addStretch()
        stream_controls = QHBoxLayout()
        stream_controls.addWidget(QLabel("Device:"))
        stream_controls.addWidget(self.devices)
        stream_controls.addWidget(self.refresh_button)
        stream_controls.addWidget(self.rgb_stream)
        stream_controls.addWidget(self.depth_stream)
        stream_controls.addWidget(self.preview_fps)
        stream_controls.addStretch()
        gesture_controls = QHBoxLayout()
        gesture_controls.addWidget(QLabel("Hand analysis:"))
        gesture_controls.addWidget(self.gesture_mode)
        gesture_controls.addWidget(self.hand_count)
        gesture_controls.addWidget(self.gesture_status, 1)
        setting_controls = QHBoxLayout()
        setting_controls.addWidget(QLabel("Advanced RGB setting:"))
        for widget in (self.rgb_command, self.rgb_value, self.rgb_float,
                       self.read_setting, self.write_setting):
            setting_controls.addWidget(widget)

        self.tabs = QTabWidget()
        self.views = {}
        for name in ("Color", "Infrared", "Depth", "Undistorted", "Registered",
                     "Big depth", "Color-depth map"):
            view = ImageView()
            scroll = QScrollArea()
            scroll.setWidget(view)
            scroll.setWidgetResizable(True)
            self.views[name] = view
            self.tabs.addTab(scroll, name)
            if name in ("Depth", "Undistorted"):
                view.clicked.connect(self.inspect_depth)
        for index in (5, 6):
            self.tabs.setTabEnabled(index, False)
        self.extended.toggled.connect(self.update_tabs)
        self.rgb_stream.toggled.connect(self.update_tabs)
        self.depth_stream.toggled.connect(self.update_tabs)

        self.capabilities = QTextEdit()
        self.capabilities.setReadOnly(True)
        self.tabs.addTab(self.capabilities, "Capabilities")
        commands = QWidget()
        self.sign_split_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, commands)
        self.sign_split_layout.setContentsMargins(8, 8, 8, 8)
        self.sign_split_layout.setSpacing(16)

        vision_panel = QWidget()
        vision_layout = QVBoxLayout(vision_panel)
        vision_layout.setContentsMargins(0, 0, 0, 0)
        vision_layout.setSpacing(10)

        self.alphabet = QComboBox()
        for language in ("LSP", "ASL", "LSE"):
            self.alphabet.addItem(language, f"{language} — personal samples")
        self.letter = QComboBox()
        self.letter.addItems(list("ABCDEFGHIJKLMNÑOPQRSTUVWXYZ"))
        self.letter.setCurrentText("N")
        self.action_choice = QComboBox()
        self.action_choice.addItems(("none", *self.actions.handlers))
        self.action_choice.setCurrentText("browser")
        self.letter.currentTextChanged.connect(lambda letter: self.action_choice.setCurrentText(
            self.actions.bindings.get(letter, "none")))
        self.action_choice.currentTextChanged.connect(self.assign_action)
        self.record_sample = QPushButton("Record current pose")
        self.record_sample.clicked.connect(self.record_pose)
        self.enable_actions = QCheckBox("Enable actions (off by default)")
        self.enable_actions.toggled.connect(lambda _: self.reset_commands())
        self.enable_actions.toggled.connect(self.update_actions_badge)
        self.alphabet.currentTextChanged.connect(lambda _: self.reset_commands())
        self.require_distance = QCheckBox("Require wrist distance 0.5–2.5 m")
        self.require_distance.toggled.connect(lambda _: self.reset_commands())

        live_card = QGroupBox()
        live_card.setStyleSheet(
            "QGroupBox { background: #161b23; border: 1px solid #2d3748; border-radius: 10px; padding: 10px; }"
            "QLabel { color: #e2e8f0; }"
        )
        live_layout = QHBoxLayout(live_card)
        live_layout.setSpacing(16)
        self.recognized_letter = QLabel("—")
        self.recognized_letter.setAccessibleName("Recognized letter")
        self.recognized_letter.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.recognized_letter.setMinimumWidth(72)
        letter_font = self.recognized_letter.font()
        letter_font.setPointSize(36)
        letter_font.setBold(True)
        self.recognized_letter.setFont(letter_font)
        self.recognized_letter.setStyleSheet("color: #f8fafc;")
        live_layout.addWidget(self.recognized_letter)

        live_info = QVBoxLayout()
        live_info.setSpacing(4)
        letter_caption = QLabel("Recognized letter · live result")
        letter_caption.setStyleSheet("color: #94a3b8; font-size: 11px;")
        self.recognized_target = QLabel("Target: —")
        self.recognized_target.setAccessibleName("Recognized target")
        self.recognized_target.setStyleSheet("color: #94a3b8; font-weight: 600;")
        self.command_status = QLabel(self.template_error or "No command recognized")
        self.command_status.setWordWrap(True)
        self.command_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.command_status.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        live_info.addWidget(letter_caption)
        live_info.addWidget(self.recognized_target)
        live_info.addWidget(self.command_status)
        live_layout.addLayout(live_info, 1)
        vision_layout.addWidget(live_card)

        self.letter_expiry = QTimer(self)
        self.letter_expiry.setInterval(250)
        self.letter_expiry.timeout.connect(self.expire_recognized_letter)
        self.letter_expiry.start()
        self.sign_preview = ImageView()
        self.sign_preview.setText("1. Click Start recognition above\n2. Show one clear hand to the camera")
        self.sign_preview.setMinimumSize(320, 260)
        vision_layout.addWidget(self.sign_preview, 1)

        controls_panel = QWidget()
        command_layout = QVBoxLayout(controls_panel)
        command_layout.setContentsMargins(0, 0, 4, 0)
        command_layout.setSpacing(12)
        self.steps_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.steps_layout.setSpacing(10)
        command_layout.addLayout(self.steps_layout)
        groups = []
        for title in ("1. Alphabet & letter", "2. Personalize (optional)", "3. Action & activation"):
            group = QGroupBox(title)
            box = QVBoxLayout(group)
            box.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
            box.setSpacing(8)
            self.steps_layout.addWidget(group)
            groups.append(box)
        for label, widget, box in (("Alphabet profile", self.alphabet, groups[0]),
                                   ("Letter", self.letter, groups[0]),
                                   ("Assigned action (smart devices auto-save)", self.action_choice, groups[2])):
            caption = QLabel(label)
            caption.setBuddy(widget)
            widget.setAccessibleName(label)
            box.addWidget(caption)
            box.addWidget(widget)
        self.sample_status = QLabel()
        self.sample_status.setWordWrap(True)
        groups[1].addWidget(self.sample_status)
        groups[1].addWidget(self.record_sample)
        tip = QLabel("Record at least 3 samples with the same hand to override the base model.")
        tip.setWordWrap(True)
        groups[1].addWidget(tip)
        self.add_application = QPushButton("Choose another application…")
        self.add_application.clicked.connect(self.choose_application)
        groups[2].addWidget(self.add_application)
        self.bindings_status = QLabel()
        self.bindings_status.setWordWrap(True)
        groups[2].addWidget(self.bindings_status)
        self.update_bindings_status()
        groups[2].addWidget(self.enable_actions)
        tip = QLabel("Hold pose 0.8 s to trigger; release 0.5 s before next command.")
        tip.setWordWrap(True)
        groups[2].addWidget(tip)

        dynamic_group = QGroupBox("4. Dynamic gestures (motion)")
        dynamic_box = QVBoxLayout(dynamic_group)
        dynamic_box.setSpacing(8)
        self.enable_dynamic_gestures = QCheckBox("Detect hand motion (↑ ↓ ← → ⊕ ⊖)")
        self.enable_dynamic_gestures.setChecked(True)
        self.enable_dynamic_gestures.toggled.connect(lambda _: self.dynamic_detector.reset())
        self.dynamic_gesture = QComboBox()
        self.dynamic_gesture.addItems(DYNAMIC_GESTURES)
        self.dynamic_action_choice = QComboBox()
        self.dynamic_action_choice.addItems(("none", *self.actions.handlers))
        self.dynamic_action_choice.setCurrentText(
            self.actions.bindings.get(self.dynamic_gesture.currentText(), "none"))
        self.dynamic_gesture.currentTextChanged.connect(
            lambda gesture: self.dynamic_action_choice.setCurrentText(
                self.actions.bindings.get(gesture, "none")))
        self.dynamic_action_choice.currentTextChanged.connect(
            lambda action: self.assign_trigger_action(self.dynamic_gesture.currentText(), action))
        dynamic_box.addWidget(self.enable_dynamic_gestures)
        for label, widget in (("Motion gesture", self.dynamic_gesture),
                              ("Assigned action (auto-saved)", self.dynamic_action_choice)):
            caption = QLabel(label)
            caption.setBuddy(widget)
            dynamic_box.addWidget(caption)
            dynamic_box.addWidget(widget)
        dynamic_tip = QLabel("Move one hand quickly (up, down, left, or right) to trigger.")
        dynamic_tip.setWordWrap(True)
        dynamic_box.addWidget(dynamic_tip)
        self.steps_layout.addWidget(dynamic_group)

        command_layout.addWidget(self.build_smart_devices_panel())
        self.model_status = QLabel()
        self.model_status.setWordWrap(True)
        self.model_status.setStyleSheet("color: #64748b; font-size: 11px;")
        command_layout.addWidget(self.model_status)
        command_layout.addStretch()

        controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setWidget(controls_panel)
        controls_scroll.setMinimumWidth(340)
        self.sign_split_layout.addWidget(vision_panel, 3)
        self.sign_split_layout.addWidget(controls_scroll, 2)
        self.letter.currentTextChanged.connect(self.update_sample_status)
        self.alphabet.currentTextChanged.connect(self.update_sample_status)
        self.update_sample_status()
        self.update_capabilities()

        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(155)
        self.details.setPlainText(
            "Color: 1920×1080 BGRA | IR and depth: 512×424 float32. "
            "Registered: color aligned to depth; Undistorted: corrected depth. "
            "Click the depth image to inspect distance and 3D coordinates. "
            "Audio and skeletal tracking are not provided by libfreenect2. "
            "Hand gestures are available separately through MediaPipe."
        )
        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.addLayout(controls)
        advanced_layout.addLayout(stream_controls)
        advanced_layout.addLayout(gesture_controls)
        advanced_layout.addWidget(self.settings_panel)
        advanced_layout.addLayout(setting_controls)
        advanced_layout.addWidget(self.require_distance)
        advanced_layout.addWidget(QLabel("Distance filtering requires both streams and Extended registration."))
        advanced_layout.addWidget(self.tabs)
        advanced_layout.addWidget(self.details)
        advanced_scroll = QScrollArea()
        advanced_scroll.setWidgetResizable(True)
        advanced_scroll.setWidget(advanced)
        self.workspace = QTabWidget()
        self.workspace.addTab(commands, "Recognize signs")
        self.workspace.addTab(advanced_scroll, "Advanced sensor tools")
        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(10)
        title = QLabel("Recognize signs and run actions")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.25)
        font.setBold(True)
        title.setFont(font)
        controls.removeWidget(self.start_button)
        controls.removeWidget(self.stop_button)
        self.start_button.setText("Start recognition")
        self.stop_button.setText("Stop")
        self.start_button.setMinimumHeight(36)
        self.stop_button.setMinimumHeight(36)
        self.start_button.setStyleSheet(
            "QPushButton { background: #2563eb; color: #ffffff; font-weight: 600; "
            "padding: 6px 14px; border-radius: 6px; }"
            "QPushButton:disabled { background: #94a3b8; }"
        )
        self.stop_button.setStyleSheet(
            "QPushButton { padding: 6px 12px; border-radius: 6px; }"
        )
        self.actions_badge = QLabel()
        self.update_actions_badge(self.enable_actions.isChecked())
        toolbar.addWidget(title)
        toolbar.addStretch()
        toolbar.addWidget(self.actions_badge)
        toolbar.addWidget(self.start_button)
        toolbar.addWidget(self.stop_button)
        layout.addLayout(toolbar)
        layout.addWidget(self.workspace)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Disconnected")

        self.start_button.clicked.connect(self.start_recognition)
        self.stop_button.clicked.connect(self.stop_capture)
        self.snapshot_button.clicked.connect(self.save_snapshot)

    def update_actions_badge(self, enabled):
        if enabled:
            self.actions_badge.setText("Actions: LIVE")
            self.actions_badge.setStyleSheet(
                "background: #dcfce7; color: #166534; font-weight: 600; "
                "padding: 4px 10px; border-radius: 10px;"
            )
        else:
            self.actions_badge.setText("Actions: PAUSED (preview only)")
            self.actions_badge.setStyleSheet(
                "background: #fef3c7; color: #92400e; font-weight: 600; "
                "padding: 4px 10px; border-radius: 10px;"
            )

    def resizeEvent(self, event):
        if hasattr(self, "sign_split_layout"):
            self.sign_split_layout.setDirection(
                QBoxLayout.Direction.TopToBottom if self.width() < 960
                else QBoxLayout.Direction.LeftToRight
            )
        super().resizeEvent(event)

    def build_smart_devices_panel(self):
        panel = QGroupBox("Smart devices (Tuya / Smart Life)")
        layout = QVBoxLayout(panel)
        layout.setSpacing(8)
        self.devices_summary = QLabel(self.smart_error or (
            self.smart_home.summary() if self.smart_home else ""))
        self.devices_summary.setWordWrap(True)
        self.device_status = QLabel("Test a device here or assign it to a letter above.")
        self.device_status.setWordWrap(True)
        self.device_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.device_status.setStyleSheet("color: #475569; font-size: 12px;")
        self.device_message.connect(self.on_device_message)
        self.smart_buttons_layout = QVBoxLayout()
        self.smart_buttons_layout.setSpacing(6)
        network_controls = QHBoxLayout()
        network_controls.setSpacing(6)
        self.discover_button = QPushButton("Find devices on network")
        self.discover_button.setToolTip("Listen for Tuya UDP broadcasts and update saved IP addresses")
        self.discover_button.clicked.connect(lambda: self.device_status.setText(self.smart_home.discover()))
        network_controls.addWidget(self.discover_button)
        sync_qr = QPushButton("Sync Tuya account (QR)")
        sync_qr.setToolTip("Sign in to Smart Life with a QR code to fetch device IDs and local keys")
        sync_qr.clicked.connect(self.sync_tuya_account)
        network_controls.addWidget(sync_qr)
        network_controls.addStretch()
        self.rebuild_smart_device_buttons()
        layout.addWidget(self.devices_summary)
        layout.addLayout(self.smart_buttons_layout)
        layout.addLayout(network_controls)
        layout.addWidget(self.device_status)
        return panel

    def rebuild_smart_device_buttons(self):
        while self.smart_buttons_layout.count():
            item = self.smart_buttons_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        devices = self.smart_home.devices if self.smart_home else []
        self.devices_summary.setVisible(bool(self.smart_error) or not devices)
        for device in devices:
            row = QGroupBox()
            row.setStyleSheet(
                "QGroupBox { border: 1px solid #cbd5e1; border-radius: 6px; padding: 6px 8px; }"
            )
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(6, 4, 6, 4)
            row_layout.setSpacing(8)

            dot = QLabel("●" if device.ip else "○")
            dot.setStyleSheet(f"color: {'#16a34a' if device.ip else '#d97706'}; font-size: 14px;")
            dot.setToolTip("IP assigned" if device.ip else "IP not discovered yet")
            row_layout.addWidget(dot)

            info = QVBoxLayout()
            info.setSpacing(1)
            ip_text = device.ip or "pending IP"
            header = QLabel(f"<b>{device.name}</b> <span style='color:#64748b;'>({device.kind} · {ip_text})</span>")
            header.setWordWrap(True)
            bindings_text = " · ".join(
                f"{letter} → {action}" for letter, action in sorted(device.bindings.items())
            )
            sub = QLabel(f"Signs: {bindings_text}" if bindings_text else "Signs: none assigned")
            sub.setStyleSheet("color: #475569; font-size: 11px;")
            sub.setWordWrap(True)
            info.addWidget(header)
            info.addWidget(sub)
            row_layout.addLayout(info, 1)

            button = QPushButton("Toggle")
            button.setToolTip(f"Toggle {device.name}")
            button.clicked.connect(lambda _, d=device: self.device_status.setText(
                self.smart_home.submit(d, "toggle")))
            row_layout.addWidget(button)
            self.smart_buttons_layout.addWidget(row)
        self.discover_button.setEnabled(bool(devices))

    def sync_tuya_account(self):
        dialog = TuyaQrDialog(self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        try:
            merge_into_config(SMART_DEVICES_FILE, dialog.fetched_devices)
            if self.smart_home is None:
                self.smart_home = SmartHome(SMART_DEVICES_FILE, notify=self.device_message.emit)
            else:
                self.smart_home.reload()
            self.smart_error = ""
            handlers = self.smart_home.handlers()
            self.actions.handlers.update(handlers)
            for action in sorted(handlers):
                for combo in (self.action_choice, self.dynamic_action_choice):
                    if combo.findText(action) < 0:
                        combo.addItem(action)
            for letter, action in self.smart_home.bindings().items():
                self.actions.bindings.setdefault(letter, action)
            self.update_bindings_status()
            self.rebuild_smart_device_buttons()
            self.devices_summary.setText(self.smart_home.summary())
            if self.smart_home.devices:
                self.device_status.setText(self.smart_home.discover())
            else:
                self.device_status.setText("No devices with local keys were returned by Smart Life.")
        except (OSError, ValueError, TypeError) as error:
            self.device_status.setText(f"Could not save devices: {error}")

    def on_device_message(self, message):
        self.device_status.setText(message)
        if self.smart_home is not None:
            self.devices_summary.setText(self.smart_home.summary())
            self.rebuild_smart_device_buttons()

    def update_sample_status(self):
        samples = (self.templates.data.get(self.alphabet.currentData(), {}).get(self.letter.currentText(), [])
                   if self.templates is not None else [])
        left = sum(sample["side"] == "Left" for sample in samples)
        right = sum(sample["side"] == "Right" for sample in samples)
        self.sample_status.setText(f"{self.letter.currentText()}: {left} left-hand / {right} right-hand samples\n"
                                   "Personal matching needs 3 for the same hand.")
        language = self.alphabet.currentText()
        model = self.base_models.get(language)
        if model is not None:
            self.model_status.setText(f"{language} experimental base model ready · 24 static letters · "
                                     "J, Z and Ñ are not supported by the base model. "
                                     "No samples needed to start. Personal samples take priority. "
                                     "Closed-fist letters such as M/N/T may need personalization.")
        else:
            detail = self.model_errors.get(language, "No base model bundled for this alphabet")
            self.model_status.setText(f"{language}: personal samples only. {detail}")

    def start_recognition(self):
        if self.workspace.currentIndex() == 0 and self.worker is None and self.gesture_worker is None:
            self.rgb_stream.setChecked(True)
            self.gesture_mode.setCurrentText("Landmarks")
        self.start_capture()

    def refresh_devices(self):
        from pylibfreenect2 import Freenect2

        self.devices.clear()
        self.devices.addItem("First available device", None)
        try:
            sensor = Freenect2()
            for index in range(sensor.enumerateDevices()):
                serial = sensor.getDeviceSerialNumber(index).decode()
                self.devices.addItem(f"Device {index}: {serial}", serial)
        except Exception as error:
            QMessageBox.warning(self, "Device discovery failed", str(error))
        self.update_capabilities()

    def update_tabs(self):
        rgb, depth = self.rgb_stream.isChecked(), self.depth_stream.isChecked()
        enabled = (rgb, depth, depth, depth, rgb and depth,
                   rgb and depth and self.extended.isChecked(),
                   rgb and depth and self.extended.isChecked())
        for index, active in enumerate(enabled):
            self.tabs.setTabEnabled(index, active)
        if self.tabs.currentIndex() < len(enabled) and not enabled[self.tabs.currentIndex()]:
            self.tabs.setCurrentIndex(next((i for i, active in enumerate(enabled) if active), 7))

    def query_rgb_setting(self):
        if self.worker is not None:
            self.worker.query_color_setting(self.rgb_command.currentData(), floating=self.rgb_float.isChecked())

    def write_rgb_setting(self):
        try:
            value = (float(self.rgb_value.text()) if self.rgb_float.isChecked()
                     else int(self.rgb_value.text()))
        except ValueError:
            QMessageBox.warning(self, "Invalid RGB value", "Enter a numeric value first.")
            return
        if self.worker is not None:
            self.worker.query_color_setting(self.rgb_command.currentData(), value,
                                            self.rgb_float.isChecked())

    def update_capabilities(self):
        from pylibfreenect2 import (
            ColorCameraParams, ColorSettingCommand, Frame, FrameFormat, FrameMap,
            Freenect2, Freenect2Device, Freenect2Replay, IrCameraParams,
            Registration, SyncMultiFrameListener,
        )

        native_only = (
            "Native replay: only raw .depth packets are processed (not .npz or .jpg)",
            "Skeleton and microphone: not provided by the public image-stream API",
            "Hand gestures: optional MediaPipe analysis of the color stream",
        )
        lines = ["Python API exported (not necessarily tested on this device)", "",
                 "Available pipelines: " + ", ".join(available_pipelines()),
                 "Frame formats: " + ", ".join(f"{item.name}={item.value}" for item in FrameFormat),
                 f"Named RGB commands: {len(ColorSettingCommand)}",
                 f"Discovered devices: {max(0, self.devices.count() - 1)} (press Refresh devices)",
                 "Last capture: " + self.capability_status, ""]
        for title, interface in (("Discovery", Freenect2), ("Device", Freenect2Device),
                                 ("Frame", Frame), ("Frame map", FrameMap),
                                 ("Listener", SyncMultiFrameListener),
                                 ("RGB calibration", ColorCameraParams),
                                 ("IR calibration", IrCameraParams),
                                 ("Registration", Registration), ("Raw replay", Freenect2Replay)):
            lines.append(title + ": " + ", ".join(
                name for name in dir(interface) if not name.startswith("_")))
        lines.extend(("", "Logger: createConsoleLogger, getGlobalLogger, setGlobalLogger",
                      "", "Native limitations", *native_only))
        self.capabilities.setPlainText("\n".join(lines))

    def start_capture(self):
        if self.worker is not None or self.gesture_worker is not None:
            return
        if self.gesture_mode.currentText() != "Off" and not self.rgb_stream.isChecked():
            QMessageBox.warning(self, "Color stream required", "Hand analysis needs the color stream.")
            return
        if not self.rgb_stream.isChecked() and not self.depth_stream.isChecked():
            QMessageBox.warning(self, "No streams selected", "Enable color or infrared/depth.")
            return
        if self.min_depth.value() >= self.max_depth.value():
            QMessageBox.warning(self, "Invalid depth range", "Minimum depth must be smaller than maximum depth.")
            return
        settings = {
            "min_depth": self.min_depth.value(), "max_depth": self.max_depth.value(),
            "bilateral": self.bilateral.isChecked(),
            "edge_aware": self.edge_aware.isChecked(),
            "exposure": self.exposure.currentText(),
            "compensation": self.compensation.value(),
            "exposure_ms": self.exposure_ms.value(), "gain": self.gain.value(),
            "set_led": self.set_led.isChecked(), "led_id": self.led_id.value(),
            "led_level": self.led_level.value(), "blink_ms": self.blink_ms.value(),
            "rgb": self.rgb_stream.isChecked(), "depth": self.depth_stream.isChecked(),
            "serial": self.devices.currentData(),
            "preview_fps": self.preview_fps.value(),
        }
        self.worker = CaptureThread(self.pipeline.currentText(), self.extended.isChecked(), settings)
        self.gesture_overlay = None
        self.gesture_status.setText("Hand analysis off")
        if self.gesture_mode.currentText() != "Off":
            self.gesture_worker = GestureThread(self.gesture_mode.currentText(), self.hand_count.value())
            self.gesture_worker.results_ready.connect(self.on_gestures)
            self.gesture_worker.analysis_error.connect(self.on_gesture_error)
            self.gesture_worker.finished.connect(self.on_gesture_finished)
            self.gesture_status.setText("Loading hand model...")
            self.gesture_worker.start()
        self.capability_probe_complete = False
        self.worker.device_ready.connect(self.on_device_ready)
        self.worker.point_ready.connect(self.on_point)
        self.worker.setting_result.connect(self.statusBar().showMessage)
        self.worker.frames_ready.connect(self.on_frames)
        self.worker.capture_error.connect(self.on_error)
        self.worker.snapshot_saved.connect(
            lambda path: self.statusBar().showMessage(f"Saved: {path}")
        )
        self.worker.finished.connect(self.on_finished)
        self.pipeline.setEnabled(False)
        self.extended.setEnabled(False)
        self.settings_panel.setEnabled(False)
        self.devices.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.rgb_stream.setEnabled(False)
        self.depth_stream.setEnabled(False)
        self.preview_fps.setEnabled(False)
        self.gesture_mode.setEnabled(False)
        self.hand_count.setEnabled(False)
        self.read_setting.setEnabled(settings["rgb"])
        self.write_setting.setEnabled(settings["rgb"])
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.statusBar().showMessage("Connecting...")
        self.worker.start()

    def stop_capture(self):
        self.reset_commands()
        if self.gesture_worker is not None:
            self.gesture_worker.stop()
        if self.worker is not None:
            self.stop_button.setEnabled(False)
            self.worker.requestInterruption()
            self.snapshot_button.setEnabled(False)
            self.statusBar().showMessage("Stopping capture...")

    def on_finished(self):
        self.reset_commands()
        if self.gesture_worker is not None:
            self.gesture_worker.stop()
        self.worker = None
        self.start_button.setEnabled(self.gesture_worker is None)
        self.stop_button.setEnabled(False)
        self.snapshot_button.setEnabled(False)
        self.pipeline.setEnabled(True)
        self.extended.setEnabled(True)
        self.settings_panel.setEnabled(True)
        self.devices.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.rgb_stream.setEnabled(True)
        self.depth_stream.setEnabled(True)
        self.preview_fps.setEnabled(True)
        self.gesture_mode.setEnabled(True)
        self.hand_count.setEnabled(True)
        self.read_setting.setEnabled(False)
        self.write_setting.setEnabled(False)
        self.statusBar().showMessage("Disconnected")

    def on_gesture_finished(self):
        self.gesture_worker = None
        if self.worker is None:
            self.start_button.setEnabled(True)

    def on_gesture_error(self, message):
        self.reset_commands()
        self.gesture_status.setText(f"Hand analysis error: {message}")
        if self.gesture_worker is not None:
            self.gesture_worker.stop()

    def on_gestures(self, result):
        if self.worker is None or self.worker.isInterruptionRequested():
            return
        self.gesture_overlay = result["hands"]
        self.gesture_received_at = monotonic()
        self.process_commands(result["hands"])
        if result["hands"]:
            labels = []
            for hand in result["hands"]:
                description = (f"{hand['gesture']} ({hand['score']:.0%})"
                               if result["mode"] == "Gestures" else "21 landmarks")
                distance = (f" ~{hand['wrist_depth_m']:.2f} m"
                            if "wrist_depth_m" in hand else "")
                labels.append(f"{hand['handedness']}: {description}{distance}")
            summary = ", ".join(labels)
            self.gesture_status.setText(summary)
        else:
            self.gesture_status.setText("No hands detected")

    def _update_recognized_display(self, trigger=None):
        if not hasattr(self, "recognized_letter"):
            return
        self.recognized_letter.setText(GESTURE_SYMBOLS.get(trigger, trigger) if trigger else "—")
        if not trigger:
            self.recognized_target.setText("Target: —")
            self.recognized_target.setStyleSheet("color: #94a3b8; font-weight: 600;")
        else:
            action = self.actions.bindings.get(trigger)
            self.recognized_target.setText(f"Target: {action or 'no action assigned'}")
            color = "#38bdf8" if action else "#94a3b8"
            self.recognized_target.setStyleSheet(f"color: {color}; font-weight: 600;")

    def reset_commands(self):
        self.command_gate = ActivationGate()
        self.dynamic_detector.reset()
        self.dynamic_shown_until = 0.0
        self.gesture_overlay = None
        self._update_recognized_display(None)

    def expire_recognized_letter(self):
        now = monotonic()
        if now - self.gesture_received_at > 0.5 and now >= self.dynamic_shown_until:
            self._update_recognized_display(None)

    def assign_action(self, action):
        self.assign_trigger_action(self.letter.currentText(), action)

    def assign_trigger_action(self, trigger, action):
        if action == "none":
            self.actions.bindings.pop(trigger, None)
        else:
            self.actions.bindings[trigger] = action
        if self.smart_home is not None:
            try:
                if self.smart_home.set_binding(trigger, None if action == "none" else action):
                    self.rebuild_smart_device_buttons()
            except OSError as error:
                self.device_status.setText(f"Could not save binding: {error}")
        self.reset_commands()
        self.update_bindings_status()

    def update_bindings_status(self):
        self.bindings_status.setText(" · ".join(
            f"{letter} → {action}" for letter, action in sorted(self.actions.bindings.items())
        ) or "No actions assigned")

    def choose_application(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose an application executable (not a .desktop file)", "/usr/bin")
        if not path:
            return
        if not Path(path).is_file() or not os.access(path, os.X_OK) or path.endswith(".desktop"):
            self.command_status.setText("Choose an executable file, not a desktop shortcut")
            return
        self.enable_actions.setChecked(False)
        action = f"app: {path}"
        self.actions.handlers[action] = lambda: self.launch_application((path,))
        for combo in (self.action_choice, self.dynamic_action_choice):
            if combo.findText(action) < 0:
                combo.addItem(action)
        self.action_choice.setCurrentText(action)
        self.command_status.setText(f"Assigned {self.letter.currentText()} → {path}")

    def record_pose(self):
        if (self.templates is None or not self.gesture_overlay or
                len(self.gesture_overlay) != 1 or monotonic() - self.gesture_received_at > 0.5):
            self.command_status.setText("Show exactly one hand during capture first")
            return
        hand = self.gesture_overlay[0]
        self.enable_actions.setChecked(False)
        try:
            self.templates.add(self.alphabet.currentData(), self.letter.currentText(),
                               hand)
            self.command_status.setText(f"Sample saved for {self.letter.currentText()}")
            self.update_sample_status()
        except (ValueError, OSError) as error:
            self.command_status.setText(str(error))

    def process_commands(self, hands):
        now = monotonic()
        letter = None
        source = "No match"
        if now >= self.dynamic_shown_until:
            self._update_recognized_display(None)
        try:
            in_range_hand = None
            if len(hands) == 1:
                hand = hands[0]
                if (not self.require_distance.isChecked() or
                        0.5 <= hand.get("wrist_depth_m", -1) <= 2.5):
                    in_range_hand = hand

            if self.enable_dynamic_gestures.isChecked():
                dynamic = self.dynamic_detector.update(in_range_hand, now)
                if dynamic is not None:
                    self.command_gate = ActivationGate()
                    self.dynamic_shown_until = now + 0.8
                    self._update_recognized_display(dynamic)
                    self.command_status.setText(f"Dynamic gesture: {dynamic}")
                    if self.enable_actions.isChecked():
                        self.command_status.setText(self.actions.execute(dynamic))
                    return
            else:
                self.dynamic_detector.reset()

            if in_range_hand is not None:
                if self.templates is not None:
                    letter = self.templates.recognize(self.alphabet.currentData(), in_range_hand)
                if letter:
                    source = "Personal sample"
                else:
                    model = self.base_models.get(self.alphabet.currentText())
                    if model is not None:
                        prediction = model.recognize(in_range_hand)
                        letter = prediction["letter"]
                        source = f"{self.alphabet.currentText()} base model"
            fired = self.command_gate.update(letter, now)
            if now >= self.dynamic_shown_until:
                self._update_recognized_display(letter)
                self.command_status.setText(f"{source}: {letter or 'unknown — show one clear hand pose'}")
            if fired and self.enable_actions.isChecked():
                self.command_status.setText(self.actions.execute(fired))
        except (ValueError, OSError, KeyError, TypeError) as error:
            self.command_status.setText(f"Command error: {error}")

    def open_browser(self):
        if not QDesktopServices.openUrl(QUrl("https://www.google.com")):
            raise OSError("Could not open the browser")

    def open_terminal(self):
        self.launch_application(APPLICATIONS["terminal"])

    def launch_application(self, candidates):
        executable = next((path for name in candidates if (path := shutil.which(name))), None)
        if executable is None or not QProcess.startDetached(executable, [])[0]:
            raise OSError(f"Could not launch application: {', '.join(candidates)}")

    def on_device_ready(self, info):
        self.info = info
        lines = [f"Serial: {info['serial']} | Firmware: {info['firmware']} | "
                 f"Pipeline: {info['pipeline']} | Color: {info['rgb_enabled']} | Depth: {info['depth_enabled']}"]
        for camera in ("color", "ir"):
            params = ", ".join(f"{key}={value:.2f}" for key, value in info[camera].items())
            lines.append(f"{camera.upper()} intrinsics: {params}")
        self.details.setPlainText("\n".join(lines))

    def on_frames(self, frames):
        if self.worker is None or self.worker.isInterruptionRequested():
            return
        self.latest = frames
        if self.gesture_worker is not None:
            self.gesture_worker.submit(frames)
        if not self.capability_probe_complete:
            captured = ", ".join(name for name in self.views if name in frames)
            self.capability_status = f"{captured} via {self.info['pipeline'] if self.info else 'device'}"
            self.capability_probe_complete = True
            self.update_capabilities()
        active = self.tabs.tabText(self.tabs.currentIndex())
        if self.workspace.currentIndex() == 0 and "Color" in frames:
            overlay = self.gesture_overlay if monotonic() - self.gesture_received_at < 0.5 else ()
            letter = self.recognized_letter.text() if overlay else None
            self.sign_preview.show_array(display_image("Color", frames["Color"]), overlay,
                                         letter if letter != "—" else None)
        elif active in self.views and active in frames:
            overlay = (self.gesture_overlay if active == "Color" and
                       monotonic() - self.gesture_received_at < 0.5 else ())
            self.views[active].show_array(display_image(active, frames[active]), overlay)
        self.snapshot_button.setEnabled(True)
        self.statusBar().showMessage(
            f"Streaming | sequence {frames['sequence']} | sensor timestamp {frames['timestamp']} (0.125 ms units)"
        )

    def inspect_depth(self, x, y):
        if self.latest is None or "Undistorted" not in self.latest:
            return
        data = self.latest["Undistorted"]
        row = min(int(y * data.shape[0]), data.shape[0] - 1)
        col = min(int(x * data.shape[1]), data.shape[1] - 1)
        if self.worker is not None:
            self.worker.inspect_point(col, row)

    def on_point(self, result):
        x, y, z = result["xyz"]
        col, row = result["column"], result["row"]
        if not (0 < z < float("inf")):
            self.statusBar().showMessage(f"Pixel ({col}, {row}): no valid depth")
            return
        color = result.get("xyz_bgr")
        extra = f" | BGR {color[3:]}" if color else ""
        if "color_uv" in result:
            extra += f" | color UV {result['color_uv']}"
        self.statusBar().showMessage(
            f"Pixel ({col}, {row}): {z * 1000:.0f} mm | "
            f"3D ({x:.3f}, {y:.3f}, {z:.3f}) m{extra}"
        )

    def save_snapshot(self):
        if self.worker is None or self.worker.isInterruptionRequested() or self.latest is None:
            return
        suggested = f"kinect-{datetime.now():%Y%m%d-%H%M%S}.npz"
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save raw sensor frames", suggested, "NumPy archive (*.npz)"
        )
        if filename:
            path = Path(filename)
            self.worker.save_next_frame(path if path.suffix == ".npz" else path.with_suffix(".npz"))
            self.statusBar().showMessage("Saving next frame...")

    def on_error(self, message):
        QMessageBox.warning(self, "Kinect capture error", message)

    def closeEvent(self, event):
        if self.worker is not None:
            self.worker.requestInterruption()
            if not self.worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for Kinect to stop...")
                return
        if self.gesture_worker is not None:
            self.gesture_worker.stop()
            if not self.gesture_worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for hand analysis to stop...")
                return
        if self.smart_home is not None:
            self.smart_home.shutdown()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
