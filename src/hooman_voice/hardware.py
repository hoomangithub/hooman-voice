from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psutil

from .config import program_dir

_GIB = 1 << 30
# Measured need: about 2.2 GiB for Whisper plus 3.3 GiB for Qwen with its context.
_STT_BUDGET = 3 * _GIB
_BOTH_BUDGET = 6 * _GIB
# An integrated GPU takes the models from system RAM, exactly as the CPU runtime would.
_SYSTEM_RESERVE = 2 * _GIB
_VULKAN_1_2 = (1 << 22) | (2 << 12)
_SUPPORTED_VENDORS = frozenset({0x10DE, 0x1002, 0x8086})


@dataclass(frozen=True, slots=True)
class GpuInfo:
    index: int
    uuid: str
    name: str
    vendor_id: int
    device_type: str
    api_version: int
    local_bytes: int
    free_bytes: int | None

    def budget_bytes(self, available_ram: int) -> int:
        budget = self.local_bytes // 2 if self.free_bytes is None else self.free_bytes
        if self.device_type == "integrated":
            budget = min(budget, max(0, available_ram - _SYSTEM_RESERVE))
        return budget

    @property
    def supported(self) -> bool:
        return (
            self.vendor_id in _SUPPORTED_VENDORS
            and self.device_type in {"discrete", "integrated"}
            and _VULKAN_1_2 <= self.api_version < (1 << 29)
        )


@dataclass(frozen=True, slots=True)
class HardwareInfo:
    physical_cores: int
    available_ram: int
    total_ram: int
    gpus: tuple[GpuInfo, ...]


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    stt_device: Literal["cpu", "vulkan"]
    rewrite_device: Literal["cpu", "vulkan"]
    gpu_index: int | None
    reason: str
    threads: int


def _probe_gpus(executable: Path) -> tuple[GpuInfo, ...]:
    try:
        result = subprocess.run(
            [str(executable)],
            cwd=executable.parent,
            capture_output=True,
            check=True,
            encoding="utf-8",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        devices = json.loads(result.stdout)
        if not isinstance(devices, list):
            return ()
        gpus = tuple(GpuInfo(**entry) for entry in devices)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        # Missing loader, broken drivers or an unreadable probe result cannot prevent CPU use.
        return ()

    for gpu in gpus:
        values = (gpu.index, gpu.vendor_id, gpu.api_version, gpu.local_bytes)
        if (
            any(type(value) is not int or value < 0 for value in values)
            or not all(isinstance(value, str) for value in (gpu.uuid, gpu.name, gpu.device_type))
            or (
                gpu.free_bytes is not None
                and (type(gpu.free_bytes) is not int or gpu.free_bytes < 0)
            )
        ):
            return ()
    return gpus


def detect_hardware(root: Path | None = None) -> HardwareInfo:
    if root is None:
        root = program_dir()
    ram = psutil.virtual_memory()
    return HardwareInfo(
        physical_cores=psutil.cpu_count(logical=False) or 1,
        available_ram=ram.available,
        total_ram=ram.total,
        gpus=_probe_gpus(root.resolve() / "runtime" / "gpu-probe.exe"),
    )


def choose_execution(info: HardwareInfo, mode: str = "auto") -> ExecutionPlan:
    threads = max(1, min(8, info.physical_cores - 1))
    if mode == "cpu":
        return ExecutionPlan("cpu", "cpu", None, "Nur CPU ausgewählt", threads)
    if mode != "auto":
        raise ValueError(f"Unbekannter Hardwaremodus: {mode}")

    gpu = max(
        (gpu for gpu in info.gpus if gpu.supported),
        key=lambda gpu: (gpu.budget_bytes(info.available_ram), -gpu.index),
        default=None,
    )
    if gpu is None:
        return ExecutionPlan("cpu", "cpu", None, "Keine unterstützte Vulkan-GPU erkannt", threads)

    budget = gpu.budget_bytes(info.available_ram)
    memory = "gemeinsamer Speicher" if gpu.device_type == "integrated" else "VRAM"
    estimate = " (geschätzt)" if gpu.free_bytes is None else ""
    details = f"{gpu.name}: {budget / _GIB:.1f} GiB {memory} verfügbar{estimate}"
    if budget < _STT_BUDGET:
        return ExecutionPlan("cpu", "cpu", None, f"GPU-Budget zu klein · {details}", threads)
    if budget < _BOTH_BUDGET:
        return ExecutionPlan("vulkan", "cpu", gpu.index, details, threads)
    return ExecutionPlan("vulkan", "vulkan", gpu.index, details, threads)
