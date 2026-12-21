"""Klassische native Widgets; die Diktat-Zustände kommen aus der Pipeline."""

from typing import cast

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QColor, QIcon, QKeySequence, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStyle,
    QSystemTrayIcon,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .config import resource_dir
from .pipeline import State


def _record_button_style(text: str, fill: str, border: str, hover: str, pressed: str) -> str:
    return (
        f"QPushButton {{ color: {text}; background-color: {fill}; border: 2px solid {border};"
        " border-radius: 5px; padding: 3px 8px; font-weight: bold; }"
        f"QPushButton:hover {{ background-color: {hover}; }}"
        f"QPushButton:pressed {{ background-color: {pressed}; }}"
        "QPushButton:focus { border-color: #111827; }"
    )


_START_STYLE = _record_button_style("#14532d", "#bbf7d0", "#15803d", "#a1efbd", "#86efac")
_STOP_STYLE = _record_button_style("#7f1d1d", "#fecaca", "#b91c1c", "#fcbcbc", "#fca5a5")
_PROCESSING_STYLE = (
    "QPushButton:disabled { color: #713f12; background-color: #fef3c7;"
    " border: 2px solid #b45309; border-radius: 5px; padding: 3px 8px; font-weight: bold; }"
)


def _tinted_icon(source: QIcon, color: str) -> QIcon:
    icon = QIcon()
    tint = QColor(color)
    for size in (16, 20, 24, 32, 40, 48, 64, 96):
        pixmap = source.pixmap(QSize(size, size), 1.0)
        with QPainter(pixmap) as painter:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            painter.fillRect(pixmap.rect(), tint)
        icon.addPixmap(pixmap)
    return icon


class Window(QMainWindow):
    start_stop = Signal()
    copy = Signal(str)
    setup = Signal()
    settings = Signal()
    quit = Signal()
    taskbar_status = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Hooman Voice")
        self.resize(440, 320)
        self._closing = False
        self._state = State.SETUP
        self._can_record = False
        self._setup_action = "Modelle herunterladen"
        speaker = QIcon(str(resource_dir() / "HoomanVoice.ico"))
        self._idle = (speaker, "#22c55e", "Keine Aufnahme")
        red, yellow = "#ff3838", "#ffcc00"
        self._recording = (_tinted_icon(speaker, red), red, "Aufnahme läuft")
        self._working = (_tinted_icon(speaker, yellow), yellow, "Modell verarbeitet")
        self._indicator = self._idle
        self.setWindowIcon(speaker)
        quit_shortcut = QAction(self)
        quit_shortcut.setShortcut(QKeySequence("Ctrl+Q"))
        quit_shortcut.triggered.connect(self.quit)
        self.addAction(quit_shortcut)
        content = QWidget()
        self.setCentralWidget(content)
        layout = QVBoxLayout(content)
        header = QHBoxLayout()
        title = QLabel("Hooman Voice")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch()
        self.stopped = QLabel("✓ Aufnahme gestoppt")
        self.stopped.setStyleSheet(
            "color: white; background-color: #075985; font-weight: bold;"
            " border-radius: 5px; padding: 3px 8px;"
        )
        self.stopped.hide()
        header.addWidget(self.stopped)
        # Resolve the checkmark's fallback font during startup, not on the first stop.
        self.stopped.ensurePolished()
        self.stopped.setMinimumSize(self.stopped.sizeHint())
        header.addStretch()
        settings = QPushButton("E&instellungen")
        settings.clicked.connect(self.settings)
        header.addWidget(settings)
        layout.addLayout(header)
        self.status = QLabel("Modelle werden geprüft …")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.hide()
        layout.addWidget(self.warning)
        self.fallback = QLabel()
        self.fallback.setWordWrap(True)
        self.fallback.hide()
        layout.addWidget(self.fallback)
        controls = QHBoxLayout()
        self.record = QPushButton()
        self.record.setFont(font)
        self._start_icon = self.record.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay)
        self._stop_icon = self.record.style().standardIcon(QStyle.StandardPixmap.SP_MediaStop)
        self._processing_icon = self.record.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        self._empty_icon = QIcon()
        self.record.clicked.connect(self._activate_record)
        self.record.installEventFilter(self)
        controls.addWidget(self.record)
        controls.addStretch()
        self.clock = QLabel()
        controls.addWidget(self.clock)
        self.level = QProgressBar()
        self.level.setRange(0, 100)
        self.level.setTextVisible(False)
        self.level.setMaximumWidth(50)
        self.level.setAccessibleName("Mikrofonpegel")
        controls.addWidget(self.level)
        layout.addLayout(controls)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.backends = QToolButton()
        self.backends.setText("STT: – · Text: –")
        self.backends.setCheckable(True)
        self.backends.setArrowType(Qt.ArrowType.RightArrow)
        self.backends.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.backends.setAccessibleName("Gerätedetails einblenden")
        self.backends.toggled.connect(self._show_details)
        layout.addWidget(self.backends, alignment=Qt.AlignmentFlag.AlignLeft)
        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details.hide()
        layout.addWidget(self.details)
        self.tabs = QTabWidget()
        self.result = QPlainTextEdit()
        self.result.setObjectName("result")
        self.result.setReadOnly(True)
        self.original = QPlainTextEdit()
        self.original.setObjectName("original")
        self.original.setReadOnly(True)
        self.tabs.addTab(self.result, "Ü&berarbeitet")
        self.tabs.addTab(self.original, "&Original")
        self.tabs.currentChanged.connect(self._update_copy)
        layout.addWidget(self.tabs, stretch=1)
        footer = QHBoxLayout()
        footer.addStretch()
        self.copy_button = QPushButton("&Kopieren")
        self.copy_button.clicked.connect(self._copy)
        footer.addWidget(self.copy_button)
        layout.addLayout(footer)
        self._raw_only = False
        self._copy_retry = False
        self._hotkey = "Strg+Leertaste"
        self.tray = QSystemTrayIcon(speaker, self)
        self.tray.setToolTip("Hooman Voice")
        self._tray_update = QTimer(self, singleShot=True)
        self._tray_update.timeout.connect(self._update_tray)
        tray_menu = QMenu(self)
        for label, slot in (("Öffnen", self.open_window), ("Einstellungen", self.settings.emit),
                            ("Beenden", self.quit.emit)):
            action = QAction(label, tray_menu)
            action.triggered.connect(slot)
            tray_menu.addAction(action)
        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(self._tray_open)
        self.update_meter(0, 0)
        self._update_actions()
        self._update_copy()

    def open_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_open(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.open_window()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:
            super().closeEvent(event)
        else:
            event.ignore()
            self.quit.emit()

    def shutdown(self) -> None:
        self._closing = True
        self.tray.hide()
        self.close()

    def set_hotkey(self, display: str, warning: str = "") -> None:
        self._hotkey = display
        self.warning.setText(warning)
        self.warning.setVisible(bool(warning))
        self._update_actions()

    def show_state(self, state: str, status: str, *, can_record: bool, setup_action: str = "") -> None:
        self._state = State(state)
        self._can_record = can_record
        self._setup_action = setup_action
        self.status.setText(status)
        indicator = self._idle
        if self._state == State.RECORDING:
            indicator = self._recording
        elif self._state in (State.TRANSCRIBING, State.REWRITING):
            indicator = self._working
        if self._indicator is not indicator:
            self._indicator = indicator
            self.setWindowIcon(indicator[0])
        self._update_actions()
        if self._state == State.STOPPING:
            # Paint before returning from the press, even when the next state is already queued.
            self.repaint()
        self._tray_update.start(0)

    def refresh_taskbar(self) -> None:
        _, color, description = self._indicator
        self.taskbar_status.emit(color, description)

    def _update_tray(self) -> None:
        icon = self.windowIcon()
        if self.tray.icon().cacheKey() != icon.cacheKey():
            self.tray.setIcon(icon)
            self.refresh_taskbar()
        self.tray.setToolTip(f"Hooman Voice · {self.status.text()}")

    def _update_actions(self) -> None:
        state = self._state
        processing = state in (State.STOPPING, State.TRANSCRIBING, State.REWRITING)
        self.stopped.setVisible(processing)
        if processing:
            text = "Aufnahme gestoppt" if state == State.STOPPING else "Modell verarbeitet"
            icon, style, enabled = self._processing_icon, _PROCESSING_STYLE, False
        elif self._setup_action:
            text = self._setup_action
            icon, style, enabled = self._empty_icon, "", True
        else:
            keys = f" ({self._hotkey})" if self._hotkey else ""
            if state == State.RECORDING:
                text = "&Stopp" + keys
                icon, style, enabled = self._stop_icon, _STOP_STYLE, True
            else:
                text = "&Start" + keys
                enabled = self._can_record
                icon, style = (self._start_icon, _START_STYLE) if enabled else (self._empty_icon, "")
        self.record.setText(text)
        self.record.setEnabled(enabled)
        if self.record.styleSheet() != style:
            self.record.setStyleSheet(style)
            self.record.setIcon(icon)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if watched is self.record and kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            mouse = cast(QMouseEvent, event)
            if (mouse.button() == Qt.MouseButton.LeftButton
                    and self.record.rect().contains(mouse.position().toPoint())):
                if self._state == State.RECORDING:
                    # Stop on press even if moving the pointer or a focus change prevents a click.
                    self.start_stop.emit()
                    return True
                if kind == QEvent.Type.MouseButtonDblClick:
                    # The other half of a double-click on Stop must not activate Start.
                    return True
        return super().eventFilter(watched, event)

    def _activate_record(self) -> None:
        if self._setup_action:
            self.setup.emit()
        else:
            self.start_stop.emit()

    def update_meter(self, elapsed: float, level: float) -> None:
        minutes, seconds = divmod(int(elapsed), 60)
        self.clock.setText(f"{minutes:02d}:{seconds:02d} / 30:00")
        self.level.setValue(round(100 * level))

    def _show_details(self, shown: bool) -> None:
        self.backends.setArrowType(Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)
        self.details.setVisible(shown)

    def show_result(self, raw: str, result: str) -> None:
        self._raw_only = not result
        self._copy_retry = False
        self.result.setPlainText(result or "Nicht überarbeitet")
        self.original.setPlainText(raw)
        self.tabs.setCurrentIndex(1 if self._raw_only else 0)
        self._update_copy()

    def copy_status(self, status: str) -> None:
        self.status.setText(status)
        self._copy_retry = "erneut kopieren" in status.casefold()
        self._update_copy()

    def _update_copy(self) -> None:
        raw_selected = self._raw_only or self.tabs.currentIndex() == 1
        self.copy_button.setEnabled(not (self.original if raw_selected else self.result).document().isEmpty())
        self.copy_button.setText("&Erneut kopieren" if self._copy_retry else (
            "&Rohtext kopieren" if raw_selected else "&Kopieren"
        ))

    def _copy(self) -> None:
        raw_selected = self._raw_only or self.tabs.currentIndex() == 1
        self.copy.emit((self.original if raw_selected else self.result).toPlainText())


class SettingsDialog(QDialog):
    def __init__(self, parent: Window, microphones: list[tuple[str, str]], *, microphone: str,
                 hotkey: str, mode: str, on_top: bool, model_path: str, model_state: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("Hooman Voice – Einstellungen")
        layout = QFormLayout(self)
        self.microphone = QComboBox()
        self.microphone.addItem("Windows-Standard", "")
        for label, value in microphones:
            self.microphone.addItem(label, value)
        if microphone and self.microphone.findData(microphone) < 0:
            self.microphone.addItem(f"{microphone} (nicht verfügbar)", microphone)
        self.microphone.setCurrentIndex(self.microphone.findData(microphone))
        layout.addRow("&Mikrofon:", self.microphone)
        self.hotkey = QKeySequenceEdit(QKeySequence.fromString(hotkey, QKeySequence.SequenceFormat.PortableText))
        self.hotkey.setMaximumSequenceLength(1)
        layout.addRow("&Hotkey:", self.hotkey)
        self.mode = QComboBox()
        self.mode.addItem("Automatisch", "auto")
        self.mode.addItem("Nur CPU", "cpu")
        self.mode.setCurrentIndex(self.mode.findData(mode))
        layout.addRow("&Verarbeitung:", self.mode)
        self.on_top = QCheckBox("Immer im Vorder&grund")
        self.on_top.setChecked(on_top)
        layout.addRow(self.on_top)
        path = QLabel(model_path)
        path.setWordWrap(True)
        path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addRow("Modellordner:", path)
        self.model_status = QLabel(model_state)
        self.model_status.setWordWrap(True)
        layout.addRow("Modelle:", self.model_status)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        layout.addRow(self.warning)
        self.recheck = QPushButton("Hardware erneut prüfen")
        layout.addRow(self.recheck)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.rejected.connect(self.reject)
        layout.addRow(self.buttons)
