from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hooman_voice import models
from hooman_voice.models import ModelDownloadCancelled, ModelError, ModelStore

STT_NAME = "tiny-stt.bin"
REWRITE_NAME = "tiny-rewrite.gguf"
STT = b"speech model"
REWRITE = b"rewrite model"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelStore:
    manifest = {
        role: {
            "repository": f"test/{role}",
            "revision": "a" * 40,
            "filename": filename,
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        for role, filename, payload in (("stt", STT_NAME, STT), ("rewrite", REWRITE_NAME, REWRITE))
    }
    resources = tmp_path / "resources"
    resources.mkdir()
    (resources / "models.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(models, "resource_dir", lambda: resources)
    result = ModelStore(tmp_path)
    result.directory.mkdir()
    return result


def mocked_http(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    client = httpx.Client
    transport = httpx.MockTransport(handler)

    def create_client(**kwargs: Any) -> httpx.Client:
        return client(transport=transport, **kwargs)

    monkeypatch.setattr(models.httpx, "Client", create_client)


def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(**kwargs: object) -> httpx.Client:
        pytest.fail("Ein vollständig vorhandenes Modell darf keinen HTTP-Client öffnen.")

    monkeypatch.setattr(models.httpx, "Client", fail)


def ignore_progress(name: str, received: int, total: int) -> None:
    pass


class Stream(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks


def test_cancel_preserves_only_prefix_until_valid_resume(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    part = store.directory / f"{STT_NAME}.part"
    final = store.directory / STT_NAME
    cancel = Event()

    def first(request: httpx.Request) -> httpx.Response:
        assert "Range" not in request.headers
        return httpx.Response(200, stream=Stream(STT[:4], STT[4:]))

    def stop(name: str, received: int, total: int) -> None:
        assert name == STT_NAME
        assert total == len(STT)
        if received:
            cancel.set()

    with monkeypatch.context() as http:
        mocked_http(http, first)
        with pytest.raises(ModelDownloadCancelled):
            store.ensure(cancel, stop)
    assert part.read_bytes() == STT[:4]
    assert not final.exists()
    assert not store.ready()

    def resume(request: httpx.Request) -> httpx.Response:
        assert request.headers["Range"] == "bytes=4-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 4-{len(STT) - 1}/{len(STT)}"},
            content=STT[4:],
        )

    mocked_http(monkeypatch, resume)
    progress: list[tuple[str, int, int]] = []
    paths = store.ensure(Event(), lambda name, received, total: progress.append((name, received, total)))
    assert paths == {"stt": final, "rewrite": store.directory / REWRITE_NAME}
    assert paths["stt"].read_bytes() == STT
    assert not part.exists()
    assert progress == [(STT_NAME, 4, len(STT)), (STT_NAME, len(STT), len(STT))]


def test_range_request_with_full_response_starts_over(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    (store.directory / f"{STT_NAME}.part").write_bytes(b"old")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["Range"] == "bytes=3-"
        return httpx.Response(200, content=STT)

    mocked_http(monkeypatch, respond)
    progress: list[int] = []
    paths = store.ensure(Event(), lambda name, received, total: progress.append(received))
    assert paths["stt"].read_bytes() == STT
    assert progress == [0, len(STT)]


def test_incorrect_content_range_leaves_existing_prefix_untouched(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    part = store.directory / f"{STT_NAME}.part"
    part.write_bytes(STT[:4])
    mocked_http(
        monkeypatch,
        lambda request: httpx.Response(
            206, headers={"Content-Range": f"bytes 3-{len(STT) - 1}/{len(STT)}"}, content=STT[3:]
        ),
    )
    with pytest.raises(ModelError, match="Content-Range"):
        store.ensure(Event(), ignore_progress)
    assert part.read_bytes() == STT[:4]
    assert not (store.directory / STT_NAME).exists()


def test_short_response_keeps_prefix_only(store: ModelStore, monkeypatch: pytest.MonkeyPatch) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    mocked_http(monkeypatch, lambda request: httpx.Response(200, stream=Stream(STT[:4])))
    with pytest.raises(ModelError, match="unvollständig"):
        store.ensure(Event(), ignore_progress)
    assert (store.directory / f"{STT_NAME}.part").read_bytes() == STT[:4]
    assert not (store.directory / STT_NAME).exists()


def test_wrong_hash_discards_complete_part(store: ModelStore, monkeypatch: pytest.MonkeyPatch) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    mocked_http(monkeypatch, lambda request: httpx.Response(200, content=b"x" * len(STT)))
    with pytest.raises(ModelError, match="SHA-256"):
        store.ensure(Event(), ignore_progress)
    assert not (store.directory / STT_NAME).exists()
    assert not (store.directory / f"{STT_NAME}.part").exists()
    assert not store.ready()


def test_cancel_during_hash_keeps_complete_part_for_offline_retry(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    part = store.directory / f"{STT_NAME}.part"
    part.write_bytes(STT)
    cancel = Event()
    real_sha256 = hashlib.sha256
    offline(monkeypatch)

    class CancelOnSpeechHash:
        def __init__(self) -> None:
            self.digest = real_sha256()

        def update(self, data: memoryview) -> None:
            self.digest.update(data)
            if data == STT:
                cancel.set()

        def hexdigest(self) -> str:
            return self.digest.hexdigest()

    with monkeypatch.context() as hashing:
        hashing.setattr(models.hashlib, "sha256", CancelOnSpeechHash)
        with pytest.raises(ModelDownloadCancelled):
            store.ensure(cancel, ignore_progress)
    assert part.read_bytes() == STT
    assert not (store.directory / STT_NAME).exists()
    paths = store.ensure(Event(), ignore_progress)
    assert paths["stt"].read_bytes() == STT
    assert not part.exists()


def test_offline_restart_reuses_validated_hashes_until_model_changes(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    stt_path = store.directory / STT_NAME
    stt_path.write_bytes(STT)
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    offline(monkeypatch)
    assert store.ready()

    def no_hash() -> None:
        pytest.fail("Unveränderte Modelle müssen beim Neustart nicht erneut gelesen werden.")

    restarted = ModelStore(store.directory.parent)
    with monkeypatch.context() as hashing:
        hashing.setattr(models.hashlib, "sha256", no_hash)
        assert restarted.ensure(Event(), ignore_progress)["stt"] == stt_path

    before = stt_path.stat()
    stt_path.write_bytes(b"x" * len(STT))
    os.utime(stt_path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
    assert not restarted.ready()


def test_read_only_directory_has_actionable_error_before_http(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline(monkeypatch)

    # Deny only file creation inside this disposable fixture directory. The
    # directory itself can still be removed by pytest.
    subprocess.run(["icacls", str(store.directory), "/deny", "*S-1-1-0:(WD)"], check=True)
    with pytest.raises(ModelError, match="beschreibbaren Ordner"):
        store.ensure(Event(), ignore_progress)
    assert not (store.directory / STT_NAME).exists()


def test_valid_models_work_offline_without_permission_to_cache(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline(monkeypatch)
    (store.directory / STT_NAME).write_bytes(STT)
    (store.directory / REWRITE_NAME).write_bytes(REWRITE)
    subprocess.run(["icacls", str(store.directory), "/deny", "*S-1-1-0:(WD)"], check=True)
    assert store.ready()
    paths = store.ensure(Event(), ignore_progress)
    assert paths["stt"].read_bytes() == STT
    assert paths["rewrite"].read_bytes() == REWRITE
    assert not list(store.directory.glob("*.verified.json"))


def test_preflight_checks_total_remaining_bytes_for_both_models(
    store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline(monkeypatch)
    monkeypatch.setattr(
        models.shutil, "disk_usage", lambda path: SimpleNamespace(free=len(STT) + len(REWRITE) - 1)
    )
    with pytest.raises(ModelError, match="Zu wenig Speicherplatz"):
        store.ensure(Event(), ignore_progress)
    assert not (store.directory / STT_NAME).exists()
