import stat
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import pytest

EXTRACTOR = Path(__file__).resolve().parents[1] / "scripts" / "extract-runtime.py"


def extract(archive: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXTRACTOR), str(archive), str(destination)],
                          capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize("name", ["../escape.dll", "pack/../../escape.dll", "C:/outside.dll",
                                  "/escape.dll", "pack\\escape.dll", "pack/aux.dll"])
def test_archive_rejects_unsafe_paths_before_writing(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "asset.zip"
    with ZipFile(archive, "w") as package:
        package.writestr("pack/llama-server.exe", b"server")
        entry = ZipInfo(name)
        entry.filename = name  # ZipInfo normalizes backslashes on Windows when constructed.
        package.writestr(entry, b"outside")
    dest = tmp_path / "runtime"
    result = extract(archive, dest)
    assert result.returncode != 0 and "Unsafe path" in result.stderr
    assert not dest.exists() and not (tmp_path / "escape.dll").exists()


def test_archive_rejects_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "asset.zip"
    link = ZipInfo("pack/link.dll")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with ZipFile(archive, "w") as package:
        package.writestr("pack/llama-server.exe", b"server")
        package.writestr(link, b"../outside.dll")
    dest = tmp_path / "runtime"
    assert extract(archive, dest).returncode != 0 and not dest.exists()


def test_extracts_server_and_its_app_local_dependencies(tmp_path: Path) -> None:
    archive = tmp_path / "asset.zip"
    with ZipFile(archive, "w") as package:
        package.writestr("pack/llama-server.exe", b"server")
        package.writestr("pack/ggml.dll", b"dependency")
        package.writestr("pack/other-tool.exe", b"tool")
    dest = tmp_path / "runtime"
    result = extract(archive, dest)
    assert result.returncode == 0, result.stderr
    assert (dest / "llama-server.exe").read_bytes() == b"server"
    assert (dest / "ggml.dll").read_bytes() == b"dependency"
    assert not (dest / "other-tool.exe").exists()
