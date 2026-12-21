from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeySequence, QMouseEvent
from PySide6.QtWidgets import QApplication

from hooman_voice.app import SingleInstance, hotkey_values
from hooman_voice.pipeline import State
from hooman_voice.ui import SettingsDialog, Window
from hooman_voice.windows import MOD_ALT, MOD_CONTROL, MOD_SHIFT


@pytest.mark.parametrize(("text", "expected"), [
    ("Ctrl+Space", (MOD_CONTROL, 0x20)),
    ("Alt+Shift+Q", (MOD_ALT | MOD_SHIFT, ord("Q"))),
    ("Ctrl+F12", (MOD_CONTROL, 0x7b)),
    ("Shift+A", None),
    ("Ctrl+A, B", None),
])
def test_only_supported_hotkey_chords_are_registered(text: str, expected: tuple[int, int] | None) -> None:
    assert hotkey_values(QKeySequence.fromString(text, QKeySequence.SequenceFormat.PortableText)) == expected


def test_second_launch_before_event_loop_reopens_primary_once(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    primary = SingleInstance()
    try:
        assert primary.primary
        secondary = SingleInstance()
        try:
            assert not secondary.primary
            assert secondary.notify_primary()
        finally:
            secondary.close()
        with qtbot.waitSignal(primary.requested, timeout=2000):
            pass
        with qtbot.assertNotEmitted(primary.requested, wait=50):
            pass
    finally:
        primary.close()


def test_setup_and_processing_buttons_follow_state(qtbot: Any) -> None:
    window = Window()
    qtbot.addWidget(window)
    window.show()
    window.show_state(State.SETUP, "Modelle einrichten", can_record=False,
                      setup_action="Modelle herunterladen")
    assert window.record.icon().isNull()
    with qtbot.waitSignal(window.setup):
        window.record.click()
    window.show_state(State.LOADING, "Modelle werden geladen …", can_record=False)
    assert not window.record.isEnabled()
    window.show_state(State.READY, "Bereit", can_record=True)
    start_icon = window.record.icon()
    assert "Start" in window.record.text() and not start_icon.isNull()
    with qtbot.waitSignal(window.start_stop):
        window.record.click()
    window.show_state(State.RECORDING, "Aufnahme läuft", can_record=False)
    stop_icon = window.record.icon()
    assert not stop_icon.isNull() and stop_icon.cacheKey() != start_icon.cacheKey()
    window.update_meter(62, .42)
    assert window.clock.text() == "01:02 / 30:00" and window.level.value() == 42
    assert "Stopp" in window.record.text() and window.record.isEnabled()
    with qtbot.waitSignal(window.start_stop):
        window.record.click()
    assert not window.stopped.isVisible()
    window.show_state(State.STOPPING, "Aufnahme gestoppt", can_record=False)
    assert window.stopped.isVisible()
    assert window.record.text() == "Aufnahme gestoppt" and not window.record.isEnabled()
    processing_icon = window.record.icon()
    assert not processing_icon.isNull()
    assert processing_icon.cacheKey() not in (start_icon.cacheKey(), stop_icon.cacheKey())
    for state in (State.TRANSCRIBING, State.REWRITING):
        window.show_state(state, "Textverarbeitung", can_record=False)
        assert window.record.text() == "Modell verarbeitet" and not window.record.isEnabled()
        assert window.record.icon().cacheKey() == processing_icon.cacheKey()
        assert window.stopped.isVisible()
    window.show_state(State.READY, "Ziel geändert – Text kopiert", can_record=True)
    assert "Start" in window.record.text() and window.record.isEnabled()
    assert not window.stopped.isVisible()
    window.show_state(State.RECORDING, "Aufnahme läuft", can_record=False)
    assert not window.stopped.isVisible()
    window.show_state(State.STOPPING, "Aufnahme gestoppt", can_record=False)
    assert window.stopped.isVisible()
    window.show_state(State.ERROR, "Mikrofonverbindung verloren", can_record=True)
    assert not window.stopped.isVisible()
    window.shutdown()


def test_stop_on_left_press_even_when_release_lands_outside(qtbot: Any) -> None:
    window = Window()
    qtbot.addWidget(window)
    window.show()
    window.show_state(State.RECORDING, "Aufnahme läuft", can_record=False)

    def stop() -> None:
        window.show_state(State.STOPPING, "Aufnahme gestoppt", can_record=False)

    window.start_stop.connect(stop)
    with qtbot.assertNotEmitted(window.start_stop):
        qtbot.mouseClick(window.record, Qt.MouseButton.RightButton)
    with qtbot.waitSignal(window.start_stop):
        qtbot.mousePress(window.record, Qt.MouseButton.LeftButton)
    assert window.record.text() == "Aufnahme gestoppt"
    window.show_state(State.READY, "Bereit", can_record=True)
    with qtbot.assertNotEmitted(window.start_stop):
        qtbot.mouseRelease(window.record, Qt.MouseButton.LeftButton, pos=QPoint(-5, -5))
    assert window.record.isEnabled()
    window.show_state(State.RECORDING, "Aufnahme läuft", can_record=False)
    point = window.record.rect().center()
    press = QMouseEvent(QEvent.Type.MouseButtonDblClick, QPointF(point),
                        QPointF(window.record.mapToGlobal(point)), Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    with qtbot.waitSignal(window.start_stop):
        QApplication.sendEvent(window.record, press)
    assert window.record.text() == "Aufnahme gestoppt"
    window.shutdown()


def test_double_click_on_stop_does_not_restart_short_recording(qtbot: Any) -> None:
    window = Window()
    qtbot.addWidget(window)
    window.show()
    window.show_state(State.RECORDING, "Aufnahme läuft", can_record=False)

    def stop() -> None:
        window.show_state(State.READY, "Keine Sprache erkannt", can_record=True)

    window.start_stop.connect(stop)
    with qtbot.waitSignal(window.start_stop):
        qtbot.mouseClick(window.record, Qt.MouseButton.LeftButton)
    point = window.record.rect().center()
    press = QMouseEvent(QEvent.Type.MouseButtonDblClick, QPointF(point),
                        QPointF(window.record.mapToGlobal(point)), Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    with qtbot.assertNotEmitted(window.start_stop):
        QApplication.sendEvent(window.record, press)
        qtbot.mouseRelease(window.record, Qt.MouseButton.LeftButton, pos=point)
    with qtbot.waitSignal(window.start_stop):
        qtbot.mouseClick(window.record, Qt.MouseButton.LeftButton)
    window.shutdown()


def test_copy_shows_selected_result_and_never_placeholder(qtbot: Any) -> None:
    window = Window()
    qtbot.addWidget(window)
    assert not window.copy_button.isEnabled()
    window.show_result("äh ich komme morgen nicht", "Ich komme morgen nicht.")
    with qtbot.waitSignal(window.copy, check_params_cb=lambda text: text == "Ich komme morgen nicht."):
        window.copy_button.click()
    window.tabs.setCurrentIndex(1)
    with qtbot.waitSignal(window.copy, check_params_cb=lambda text: text.startswith("äh")):
        window.copy_button.click()
    window.show_result("Rohtext ü", "")
    assert window.tabs.currentIndex() == 1 and "Rohtext" in window.copy_button.text()
    window.tabs.setCurrentIndex(0)
    window.copy_status("Zwischenablage gesperrt – erneut kopieren")
    assert "Erneut" in window.copy_button.text()
    with qtbot.waitSignal(window.copy, check_params_cb=lambda text: text == "Rohtext ü"):
        window.copy_button.click()
    window.shutdown()


def test_conflicting_hotkey_keeps_button_and_settings_keep_unavailable_mic(qtbot: Any) -> None:
    window = Window()
    qtbot.addWidget(window)
    window.show_state(State.READY, "Bereit", can_record=True)
    window.set_hotkey("", "Strg+Leertaste ist bereits belegt.")
    assert window.record.isEnabled() and "belegt" in window.warning.text()
    dialog = SettingsDialog(window, [], microphone="Getrenntes Mikrofon", hotkey="Ctrl+Space",
                            mode="cpu", on_top=True, model_path=r"C:\App\stt-model", model_state="Validiert")
    qtbot.addWidget(dialog)
    assert dialog.microphone.currentData() == "Getrenntes Mikrofon"
    assert "nicht verfügbar" in dialog.microphone.currentText()
    assert dialog.mode.currentText() == "Nur CPU" and dialog.on_top.isChecked()
    window.shutdown()
