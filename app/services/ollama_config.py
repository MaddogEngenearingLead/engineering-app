"""Supported Ollama vision models, hardware estimates, and compatibility defaults."""
from __future__ import annotations

# The model list is intentionally centralized so settings, UI and runtime stay aligned.
SUPPORTED_VISION_MODELS = (
    "qwen3-vl:4b",
    "qwen2.5-vl:7b",
    "llama3.2-vision:11b",
    "gemma3:4b",
    "qwen2.5-vl:32b",
    "d3:9b",
)
DEFAULT_OLLAMA_MODEL = "qwen3-vl:4b"
OLLAMA_MODEL = DEFAULT_OLLAMA_MODEL


def normalize_ollama_model(model: str | None) -> str:
    """Keep older settings and unknown values backward compatible."""
    return model if model in SUPPORTED_VISION_MODELS else DEFAULT_OLLAMA_MODEL


MODEL_PROFILES = {
    "qwen3-vl:4b": {
        "ram_gb": 8, "vram_gb": 0, "speed": "Fast", "accuracy": "Moderate",
        "best_for": "Laptops, field use, small projects",
    },
    "qwen2.5-vl:7b": {
        "ram_gb": 16, "vram_gb": 8, "speed": "Medium", "accuracy": "High",
        "best_for": "General drawing review and BOM checks",
    },
    "llama3.2-vision:11b": {
        "ram_gb": 24, "vram_gb": 12, "speed": "Medium", "accuracy": "High",
        "best_for": "Dense drawings and document interpretation",
    },
    "gemma3:4b": {
        "ram_gb": 8, "vram_gb": 0, "speed": "Fast", "accuracy": "Moderate",
        "best_for": "Laptops, field use, small projects",
    },
    "qwen2.5-vl:32b": {
        "ram_gb": 48, "vram_gb": 24, "speed": "Slow", "accuracy": "Very high",
        "best_for": "High-end workstations and complex drawing sets",
    },
    "d3:9b": {
        "ram_gb": 32, "vram_gb": 10, "speed": "Medium", "accuracy": "Experimental",
        "best_for": "Experimental visual decision/classification tasks",
    },
}


def model_capability(model: str, memory_gb: float, vram_gb: float = 0) -> str:
    """Return a conservative, advisory status based on approximate model needs."""
    profile = MODEL_PROFILES[model]
    required_ram = profile["ram_gb"]
    required_vram = profile["vram_gb"]
    if memory_gb < required_ram * 0.75:
        return "Insufficient Hardware"
    if required_vram and vram_gb >= required_vram:
        return "Recommended"
    if memory_gb >= required_ram * 1.5:
        return "Recommended"
    if memory_gb >= required_ram:
        return "Supported"
    return "Not Recommended"
