from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from hooman_voice import hardware
from hooman_voice.hardware import GpuInfo, HardwareInfo, choose_execution, detect_hardware

GIB = 1 << 30
VULKAN_1_2 = (1 << 22) | (2 << 12)


def gpu(
    free: int | None,
    *,
    index: int = 0,
    vendor: int = 0x10DE,
    kind: str = "discrete",
    version: int = VULKAN_1_2,
    local: int = 16 * GIB,
) -> GpuInfo:
    return GpuInfo(index, f"uuid-{index}", f"GPU {index}", vendor, kind, version, local, free)


def info(*gpus: GpuInfo, available: int = 48 * GIB, cores: int = 24) -> HardwareInfo:
    return HardwareInfo(cores, available, 64 * GIB, gpus)


@pytest.mark.parametrize("vendor", [0x10DE, 0x1002, 0x8086])
def test_supported_vendor_can_run_both_models(vendor: int) -> None:
    plan = choose_execution(info(gpu(8 * GIB, index=3, vendor=vendor)))
    assert (plan.stt_device, plan.rewrite_device, plan.gpu_index, plan.threads) == (
        "vulkan", "vulkan", 3, 8
    )


@pytest.mark.parametrize(
    ("budget", "backends"),
    [
        (3 * GIB - 1, ("cpu", "cpu", None)),
        (3 * GIB, ("vulkan", "cpu", 0)),
        (6 * GIB - 1, ("vulkan", "cpu", 0)),
        (6 * GIB, ("vulkan", "vulkan", 0)),
    ],
)
def test_budget_thresholds_are_inclusive(budget: int, backends: tuple[str, str, int | None]) -> None:
    plan = choose_execution(info(gpu(budget)))
    assert (plan.stt_device, plan.rewrite_device, plan.gpu_index) == backends


def test_estimated_budget_uses_half_the_local_heap() -> None:
    plan = choose_execution(info(gpu(None, local=8 * GIB)))
    assert (plan.stt_device, plan.rewrite_device) == ("vulkan", "cpu")
    assert "geschätzt" in plan.reason


def test_integrated_memory_is_capped_and_not_presented_as_vram() -> None:
    integrated = gpu(9 * GIB, index=2, vendor=0x8086, kind="integrated")
    plan = choose_execution(info(integrated, available=7 * GIB))
    assert (plan.stt_device, plan.rewrite_device, plan.gpu_index) == ("vulkan", "cpu", 2)
    assert "gemeinsamer Speicher" in plan.reason
    assert "VRAM" not in plan.reason
    assert choose_execution(info(integrated, available=8 * GIB)).rewrite_device == "vulkan"
    assert choose_execution(info(integrated, available=5 * GIB - 1)).stt_device == "cpu"


def test_highest_eligible_effective_budget_wins() -> None:
    plan = choose_execution(
        info(
            gpu(12 * GIB, vendor=0x1234),
            gpu(16 * GIB, index=1, kind="cpu"),
            gpu(14 * GIB, index=2, version=VULKAN_1_2 - 1),
            gpu(10 * GIB, index=3, kind="integrated"),
            gpu(8 * GIB, index=5, vendor=0x1002),
            available=9 * GIB,
        )
    )
    assert (plan.stt_device, plan.rewrite_device, plan.gpu_index) == ("vulkan", "vulkan", 5)


def test_cpu_mode_ignores_gpu_and_reserves_one_core() -> None:
    plan = choose_execution(info(gpu(16 * GIB), cores=6), "cpu")
    assert (plan.stt_device, plan.rewrite_device, plan.gpu_index, plan.threads) == (
        "cpu", "cpu", None, 5
    )
    assert choose_execution(info(cores=1)).threads == 1


def test_probe_reads_device_identity_and_system_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    devices = [gpu(5 * GIB, index=1), gpu(None, index=4, vendor=0x1002)]

    def run(args: list[str], *, cwd: Path, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args == [str(tmp_path / "runtime" / "gpu-probe.exe")]
        assert cwd == tmp_path / "runtime"
        return subprocess.CompletedProcess(args, 0, json.dumps([asdict(device) for device in devices]))

    monkeypatch.setattr(hardware, "program_dir", lambda: tmp_path)
    monkeypatch.setattr(hardware.subprocess, "run", run)
    monkeypatch.setattr(hardware.psutil, "cpu_count", lambda *, logical: 6 if not logical else 12)
    monkeypatch.setattr(
        hardware.psutil, "virtual_memory", lambda: SimpleNamespace(available=6 * GIB, total=16 * GIB)
    )
    assert detect_hardware() == HardwareInfo(6, 6 * GIB, 16 * GIB, tuple(devices))


@pytest.mark.parametrize("failure", [FileNotFoundError(), "invalid JSON", '{"gpus": []}'])
def test_probe_failure_does_not_prevent_cpu_use(
    failure: OSError | str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if isinstance(failure, OSError):
            raise failure
        return subprocess.CompletedProcess(args, 0, failure)

    monkeypatch.setattr(hardware.subprocess, "run", run)
    system = detect_hardware(tmp_path)
    assert system.gpus == ()
    assert choose_execution(system).stt_device == "cpu"
