"""Programmdateien und benutzerbezogene Einstellungen bleiben getrennt."""

import os
import sys
from pathlib import Path
from typing import cast

from PySide6.QtCore import QByteArray, QSettings


def program_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", program_dir())) / "resources"


class Settings:
    def __init__(self, directory: Path | None = None) -> None:
        directory = directory or Path(os.environ["LOCALAPPDATA"]) / "HoomanVoice"
        self.store = QSettings(str(directory / "settings.ini"), QSettings.Format.IniFormat)

    def mode(self) -> str:
        return "cpu" if self.store.value("device/mode") == "cpu" else "auto"

    def microphone(self) -> str:
        return cast(str, self.store.value("device/microphone", "", type=str))

    def hotkey(self) -> str:
        return cast(str, self.store.value("window/hotkey", "Ctrl+Space", type=str))

    def on_top(self) -> bool:
        return cast(bool, self.store.value("window/on_top", False, type=bool))

    def geometry(self) -> QByteArray:
        return cast(QByteArray, self.store.value("window/geometry", QByteArray()))
