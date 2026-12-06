"""Hardware and supported-model recommendations for local Ollama management."""
from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess

from app.services.ollama_config import MODEL_PROFILES, SUPPORTED_VISION_MODELS, model_capability


def _run(arguments: list[str], timeout: float = 5) -> str:
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _memory_info() -> tuple[int | None, int | None]:
    if sys_platform := platform.system():
        if sys_platform == "Windows":
            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("length", ctypes.c_ulong),
                    ("memory_load", ctypes.c_ulong),
                    ("total_phys", ctypes.c_ulonglong),
                    ("avail_phys", ctypes.c_ulonglong),
                    ("total_page", ctypes.c_ulonglong),
                    ("avail_page", ctypes.c_ulonglong),
                    ("total_virtual", ctypes.c_ulonglong),
                    ("avail_virtual", ctypes.c_ulonglong),
                    ("avail_extended", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.total_phys), int(status.avail_phys)
        if sys_platform == "Darwin":
            value = _run(["sysctl", "-n", "hw.memsize"])
            total = int(value) if value.isdigit() else None
            page_size = _run(["sysctl", "-n", "hw.pagesize"])
            vm = _run(["vm_stat"])
            match = re.search(r"Pages free:\s+(\d+)", vm)
            available = int(match.group(1)) * int(page_size) if match and page_size.isdigit() else None
            return total, available
        if hasattr(os, "sysconf"):
            try:
                page_size = os.sysconf("SC_PAGE_SIZE")
                total = int(page_size * os.sysconf("SC_PHYS_PAGES"))
                available = int(page_size * os.sysconf("SC_AVPHYS_PAGES"))
                return total, available
            except (OSError, ValueError):
                pass
    return None, None


def _cpu_model() -> str:
    if platform.system() == "Linux":
        try:
            for line in open("/proc/cpuinfo", encoding="utf-8"):
                if line.lower().startswith(("model name", "hardware")):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    if platform.system() == "Darwin":
        return _run(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor() or "Unknown"
    if platform.system() == "Windows":
        match = re.search(r"Name=(.+)", _run(["wmic", "cpu", "get", "Name", "/format:list"]))
        if match:
            return match.group(1).strip()
        return (_run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                      "(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name)"])
                or platform.processor() or "Unknown")
    return platform.processor() or "Unknown"


def _cpu_counts() -> tuple[int, int]:
    logical = os.cpu_count() or 1
    system = platform.system()
    if system == "Darwin":
        physical = _run(["sysctl", "-n", "hw.physicalcpu"])
        logical_value = _run(["sysctl", "-n", "hw.logicalcpu"])
        return (int(physical) if physical.isdigit() else logical,
                int(logical_value) if logical_value.isdigit() else logical)
    if system == "Windows":
        output = _run(["wmic", "cpu", "get", "NumberOfCores,NumberOfLogicalProcessors", "/format:list"])
        cores = [int(value) for value in re.findall(r"NumberOfCores=(\d+)", output)]
        threads = [int(value) for value in re.findall(r"NumberOfLogicalProcessors=(\d+)", output)]
        if cores or threads:
            return sum(cores) or logical, sum(threads) or logical
        counts = _run([
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "$p=Get-CimInstance Win32_Processor; "
            "Write-Output ((($p | Measure-Object NumberOfCores -Sum).Sum).ToString() + ',' + "
            "(($p | Measure-Object NumberOfLogicalProcessors -Sum).Sum).ToString())",
        ])
        match = re.fullmatch(r"(\d+),(\d+)", counts)
        return (int(match.group(1)), int(match.group(2))) if match else (logical, logical)
    if system == "Linux":
        try:
            processors = []
            processor = {}
            with open("/proc/cpuinfo", encoding="utf-8") as cpuinfo:
                for line in cpuinfo:
                    if not line.strip():
                        if processor:
                            processors.append(processor)
                            processor = {}
                        continue
                    key, separator, value = line.partition(":")
                    if separator and key.strip() in ("physical id", "core id"):
                        processor[key.strip()] = value.strip()
                if processor:
                    processors.append(processor)
            cores = {(cpu.get("physical id", "0"), cpu["core id"])
                     for cpu in processors if "core id" in cpu}
            return len(cores) or logical, len(processors) or logical
        except OSError:
            pass
    return logical, logical


def _gpu_info() -> tuple[str, str, float]:
    if shutil.which("nvidia-smi"):
        output = _run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
        if output:
            name, _, memory = output.splitlines()[0].partition(",")
            try:
                return name.strip(), "NVIDIA", float(memory.strip()) / 1024
            except ValueError:
                return name.strip(), "NVIDIA", 0
    system = platform.system()
    if system == "Darwin":
        output = _run(["system_profiler", "SPDisplaysDataType"], timeout=10)
        name = next((line.split(":", 1)[1].strip() for line in output.splitlines()
                     if line.strip().startswith("Chipset Model:")), "")
        memory = next((re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", line, re.I)
                       for line in output.splitlines() if "VRAM" in line), None)
        if memory:
            amount = float(memory.group(1))
            return name or "Unknown GPU", "Apple", amount if memory.group(2).upper() == "GB" else amount / 1024
    elif system == "Windows":
        output = _run(["wmic", "path", "win32_VideoController", "get", "Name,AdapterRAM", "/format:list"])
        match = re.search(r"Name=(.+)", output)
        name = match.group(1).strip() if match else ""
        memory = re.search(r"AdapterRAM=(\d+)", output)
        if memory and name:
            return name, _gpu_vendor(name), int(memory.group(1)) / (1024 ** 3)
        output = _run([
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_VideoController | Select-Object -First 1 Name,AdapterRAM | ConvertTo-Json -Compress",
        ])
        try:
            adapter = json.loads(output)
            name = adapter.get("Name") or ""
            memory_bytes = adapter.get("AdapterRAM") or 0
            if name:
                return name, _gpu_vendor(name), float(memory_bytes) / (1024 ** 3)
        except (TypeError, ValueError):
            pass
    else:
        output = _run(["lspci"])
        name = next((line.split(":", 2)[-1].strip() for line in output.splitlines()
                     if re.search(r"vga|3d controller|display controller", line, re.I)), "")
    if name:
        return name, _gpu_vendor(name), 0
    return "None detected (CPU-only)", "None", 0


def _gpu_vendor(name: str) -> str:
    lowered = name.lower()
    return next((label for key, label in (("nvidia", "NVIDIA"), ("amd", "AMD"), ("intel", "Intel"))
                 if key in lowered), "Unknown")


def analyze_hardware() -> dict:
    """Return local CPU, memory, and GPU information with graceful unknowns."""
    cpu = _cpu_model()
    cores, threads = _cpu_counts()
    total_bytes, available_bytes = _memory_info()
    total_gb = round(total_bytes / (1024 ** 3), 1) if total_bytes else 0
    available_gb = round(available_bytes / (1024 ** 3), 1) if available_bytes else 0
    gpu_name, gpu_vendor, vram_gb = _gpu_info()
    return {
        "cpu": cpu,
        "cores": cores,
        "threads": threads,
        "ram_gb": total_gb,
        "available_ram_gb": available_gb,
        "gpu": gpu_name,
        "gpu_vendor": gpu_vendor,
        "vram_gb": round(vram_gb, 1),
    }


def recommendations(hardware: dict) -> list[dict]:
    """List supported models with advisory capability and workload ratings."""
    ram = float(hardware.get("ram_gb") or 0)
    vram = float(hardware.get("vram_gb") or 0)
    return [
        {
            "model": model,
            "status": model_capability(model, ram, vram),
            **MODEL_PROFILES[model],
        }
        for model in SUPPORTED_VISION_MODELS
    ]
