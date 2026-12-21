from __future__ import annotations

import errno
import hashlib
import json
import re
import secrets
import shutil
import ssl
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from stat import S_ISREG
from threading import Event

import httpx

from .config import resource_dir

_CHUNK_SIZE = 1 << 20


class ModelError(RuntimeError):
    """A model is unavailable, invalid, or cannot be installed."""


class ModelDownloadCancelled(CancelledError):
    """Model installation was cancelled; any downloaded prefix is kept."""


@dataclass(frozen=True, slots=True)
class _Model:
    repository: str
    revision: str
    filename: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"


def _check_cancel(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ModelDownloadCancelled("Modelldownload abgebrochen")


def _fingerprint(metadata: stat_result) -> tuple[int, int]:
    return metadata.st_size, metadata.st_mtime_ns


def _verify(path: Path, model: _Model, before: stat_result, cancel: Event | None) -> bool:
    _check_cancel(cancel)
    if not S_ISREG(before.st_mode) or before.st_size != model.size:
        return False
    with path.open("rb", buffering=0) as file:
        digest = hashlib.sha256()
        buffer = memoryview(bytearray(_CHUNK_SIZE))
        while count := file.readinto(buffer):
            _check_cancel(cancel)
            digest.update(buffer[:count])
    _check_cancel(cancel)
    return digest.hexdigest() == model.sha256 and _fingerprint(path.stat()) == _fingerprint(before)


def _cache_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.verified.json")


def _cache_record(model: _Model, metadata: stat_result) -> dict[str, str | int]:
    return {"sha256": model.sha256, "size": metadata.st_size, "mtime_ns": metadata.st_mtime_ns}


@contextmanager
def _temporary_file(directory: Path, content: str = "") -> Iterator[Path]:
    # tempfile can retry ACL denials as name collisions on Windows. Use one
    # exclusive create so a read-only directory fails immediately.
    path = directory / f".hooman-{secrets.token_hex(16)}.tmp"
    file = path.open("x", encoding="utf-8")
    try:
        with file:
            file.write(content)
        yield path
    finally:
        path.unlink(missing_ok=True)


class ModelStore:
    def __init__(self, root: Path) -> None:
        self.directory = root / "stt-model"
        try:
            manifest = json.loads((resource_dir() / "models.json").read_text(encoding="utf-8"))
            self._models = {role: _Model(**manifest[role]) for role in ("stt", "rewrite")}
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ModelError("Die Modellliste konnte nicht gelesen werden.") from error
        self._validated: dict[Path, tuple[int, int]] = {}

    def _remember(self, path: Path, model: _Model, metadata: stat_result) -> None:
        self._validated[path] = _fingerprint(metadata)
        # Offline validation must still succeed if the models can be read but the cache cannot be written.
        with suppress(OSError):
            with _temporary_file(self.directory, json.dumps(_cache_record(model, metadata))) as temp:
                temp.replace(_cache_path(path))

    def _valid(self, path: Path, model: _Model, cancel: Event | None = None) -> bool:
        _check_cancel(cancel)
        try:
            before = path.stat()
        except FileNotFoundError:
            return False
        if not S_ISREG(before.st_mode) or before.st_size != model.size:
            return False
        fingerprint = _fingerprint(before)
        if self._validated.get(path) == fingerprint:
            return True
        try:
            cached = json.loads(_cache_path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if cached == _cache_record(model, before):
            self._validated[path] = fingerprint
            return True
        if not _verify(path, model, before, cancel):
            return False
        self._remember(path, model, before)
        return True

    def ready(self, cancel: Event | None = None) -> bool:
        """Check all final model files without contacting the network."""
        try:
            return all(
                self._valid(self.directory / model.filename, model, cancel)
                for model in self._models.values()
            )
        except OSError:
            return False

    def ensure(self, cancel: Event, progress: Callable[[str, int, int], None]) -> dict[str, Path]:
        paths = {role: self.directory / model.filename for role, model in self._models.items()}
        try:
            _check_cancel(cancel)
            missing = [
                role for role, path in paths.items() if not self._valid(path, self._models[role], cancel)
            ]
            _check_cancel(cancel)
            if not missing:
                return paths

            self.directory.mkdir(parents=True, exist_ok=True)
            with _temporary_file(self.directory):
                pass
            partials: dict[str, tuple[Path, int]] = {}
            remaining = 0
            for role in missing:
                _check_cancel(cancel)
                path, model = paths[role], self._models[role]
                # An invalid final file is unusable and its disk space may be needed for its replacement.
                path.unlink(missing_ok=True)
                part = path.with_name(f"{path.name}.part")
                try:
                    offset = part.stat().st_size
                except FileNotFoundError:
                    offset = 0
                if offset > model.size:
                    part.unlink()
                    offset = 0
                partials[role] = (part, offset)
                remaining += model.size - offset

            free = shutil.disk_usage(self.directory).free
            if free < remaining:
                raise ModelError(
                    f"Zu wenig Speicherplatz für die Modelle: {remaining:,} Bytes benötigt, "
                    f"{free:,} Bytes frei."
                )

            for role in missing:
                _check_cancel(cancel)
                path, model = paths[role], self._models[role]
                part, offset = partials[role]
                if offset < model.size:
                    _transfer(model, part, offset, cancel, progress)
                metadata = part.stat()
                if not _verify(part, model, metadata, cancel):
                    part.unlink()
                    raise ModelError(
                        f"{model.filename}: Modellprüfung fehlgeschlagen (Größe oder SHA-256)."
                    )
                _check_cancel(cancel)
                part.replace(path)
                self._remember(path, model, metadata)
            _check_cancel(cancel)
            return paths
        except PermissionError as error:
            raise ModelError(
                "Auf den Modellordner kann nicht wie benötigt zugegriffen werden. "
                "Verschiebe Hooman Voice in einen beschreibbaren Ordner."
            ) from error
        except OSError as error:
            if error.errno == errno.ENOSPC:
                raise ModelError("Zu wenig Speicherplatz für die Modelle.") from error
            raise ModelError(f"Dateifehler im Modellordner {self.directory}: {error}") from error


def _transfer(
    model: _Model,
    part: Path,
    offset: int,
    cancel: Event,
    progress: Callable[[str, int, int], None],
) -> None:
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    try:
        with (
            httpx.Client(follow_redirects=True, timeout=10.0, verify=ssl.create_default_context()) as client,
            client.stream("GET", model.url, headers=headers) as response,
        ):
            _check_cancel(cancel)
            response.raise_for_status()
            if response.status_code == 206 and offset:
                content_range = re.fullmatch(
                    r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", response.headers.get("Content-Range", "")
                )
                if content_range is None:
                    raise ModelError(f"{model.filename}: Ungültiger Content-Range beim Fortsetzen.")
                start, end, total = map(int, content_range.groups())
                if start != offset or not start <= end < total or total != model.size:
                    raise ModelError(f"{model.filename}: Ungültiger Content-Range beim Fortsetzen.")
                expected = end + 1
            elif response.status_code == 200:
                offset = 0
                expected = model.size
            else:
                raise ModelError(
                    f"{model.filename}: Unerwartete Downloadantwort (HTTP {response.status_code})."
                )

            encoding = response.headers.get("Content-Encoding", "identity").lower()
            length = response.headers.get("Content-Length")
            if encoding != "identity" or (
                length is not None and (not length.isdecimal() or int(length) != expected - offset)
            ):
                raise ModelError(f"{model.filename}: Ungültige Länge oder Kodierung der Downloadantwort.")

            received = offset
            progress(model.filename, received, model.size)
            _check_cancel(cancel)
            with part.open("ab" if offset else "wb") as file:
                for chunk in response.iter_bytes():
                    _check_cancel(cancel)
                    if received + len(chunk) > expected:
                        raise ModelError(f"{model.filename}: Download ist größer als angekündigt.")
                    file.write(chunk)
                    received += len(chunk)
                    progress(model.filename, received, model.size)
                    _check_cancel(cancel)
            if received != expected or received != model.size:
                raise ModelError(f"{model.filename}: Download unvollständig; er kann fortgesetzt werden.")
    except httpx.HTTPError as error:
        _check_cancel(cancel)
        raise ModelError(f"{model.filename}: Download fehlgeschlagen. Versuche es erneut.") from error
