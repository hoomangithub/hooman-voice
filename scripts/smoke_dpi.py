"""Render die nativen Widgets für sechs Zustände bei drei Skalierungen."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from hooman_voice.pipeline import State
from hooman_voice.ui import Window


def show_on_primary(app: QApplication) -> Window:
    window = Window()
    window.winId()
    handle = window.windowHandle()
    assert handle is not None
    screen = app.primaryScreen()
    handle.setScreen(screen)
    window.move(screen.availableGeometry().topLeft() + QPoint(20, 20))
    window.show()
    app.processEvents()
    return window


def render(output: Path, scale: str) -> None:
    app = QApplication(["HoomanVoice"])
    app.setQuitOnLastWindowClosed(False)
    window = show_on_primary(app)
    states = {
        State.SETUP: "Modelle einrichten",
        State.READY: "Bereit",
        State.RECORDING: "Aufnahme läuft",
        State.STOPPING: "Aufnahme gestoppt",
        State.REWRITING: "Text wird überarbeitet …",
        State.ERROR: "Nicht überarbeitet – Rohtext kann kopiert werden.",
    }
    for state, status in states.items():
        window.show_state(state, status, can_record=state in (State.READY, State.ERROR),
                          setup_action="Modelle herunterladen" if state == State.SETUP else "")
        if state == State.READY:
            window.show_result("Ein rohes Diktat. " * 30, "Ein langes, überarbeitetes Diktat. " * 30)
            window.backends.setText("STT: CPU · Text: CPU")
        if state == State.RECORDING:
            window.update_meter(67, .75)
        if state == State.ERROR:
            window.show_result("Ein langes, nicht überarbeitetes Diktat. " * 30, "")
        app.processEvents()
        name = output / f"{scale}-{state.value}.png"
        pixmap = window.grab()
        assert abs(pixmap.devicePixelRatio() - int(scale) / 100) < 0.01, pixmap.devicePixelRatio()
        assert pixmap.save(str(name)), name
        print(f"{name}: {pixmap.width()}x{pixmap.height()}, DPR {pixmap.devicePixelRatio():.2f}")
    window.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--render", choices=("100", "150", "200"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.render:
        render(args.output, args.render)
    else:
        os.environ.pop("QT_SCALE_FACTOR", None)
        app = QApplication(["HoomanVoice"])
        app.setQuitOnLastWindowClosed(False)
        probe = show_on_primary(app)
        base_scale = probe.grab().devicePixelRatio()
        probe.shutdown()
        for scale in (100, 150, 200):
            subprocess.run([sys.executable, __file__, str(args.output), "--render", str(scale)],
                           env={**os.environ, "QT_SCALE_FACTOR": str(scale / 100 / base_scale)},
                           check=True, timeout=20)


if __name__ == "__main__":
    main()
