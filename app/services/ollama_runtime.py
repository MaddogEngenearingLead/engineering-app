"""Start the bundled Ollama runtime and prepare the local vision fallback."""
from __future__ import annotations

import atexit
import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from app.services.ollama_config import DEFAULT_OLLAMA_MODEL, normalize_ollama_model

logger = logging.getLogger(__name__)

OLLAMA_MODEL = DEFAULT_OLLAMA_MODEL
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_CONTEXT_LENGTH = 16384
_LOCK = threading.RLock()
_MODEL_LOCK = threading.Lock()
_PROCESS: subprocess.Popen | None = None
_PREPARING = False
_LAST_RESPONSE = threading.local()
_PROGRESS_CALLBACK = threading.local()


class OllamaHTTPError(RuntimeError):
    def __init__(self, path: str, status: int, detail: str, model: str | None = None):
        self.path = path
        self.status = status
        self.model = model or OLLAMA_MODEL
        self.category = _error_category(detail)
        super().__init__(f"Ollama {path} returned HTTP {status}" + (f": {detail}" if detail else "."))


class OllamaResponseError(RuntimeError):
    """Ollama answered but gave nothing usable; `code` is safe to include in reports."""

    def __init__(self, code: str, message: str, model: str | None = None):
        self.code = code
        self.model = model or OLLAMA_MODEL
        super().__init__(message)


def _error_category(detail: str) -> str:
    text = detail.lower()
    if "memory" in text or "out of memory" in text:
        return "memory"
    if "context" in text:
        return "context"
    if "vision" in text or "image" in text:
        return "image_or_vision"
    if "model" in text:
        return "model"
    return "other"


def selected_model() -> str:
    """Read the persisted model choice without making it a startup dependency."""
    try:
        from app.services.ai_review import load_settings
        return normalize_ollama_model(load_settings().get("ollama_model"))
    except (ImportError, OSError, ValueError):
        return OLLAMA_MODEL


def last_response_metadata() -> dict:
    """Return sanitized metadata for the most recent local response in this thread."""
    return dict(getattr(_LAST_RESPONSE, "value", {}))


def set_progress_callback(callback) -> None:
    _PROGRESS_CALLBACK.value = callback


def _report_progress(message: str) -> None:
    callback = getattr(_PROGRESS_CALLBACK, "value", None)
    if callback:
        callback(message, None, None)


def _record_response(path: str, model: str, response: dict) -> None:
    _LAST_RESPONSE.value = {
        "model": model,
        "endpoint": path,
        "tokens_used": sum(
            value for value in (response.get("prompt_eval_count"), response.get("eval_count"))
            if isinstance(value, int) and not isinstance(value, bool)
        ),
        "response_length": 0,
    }


def _data_dir() -> Path:
    if sys.platform.startswith("win"):
        root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = str(Path.home() / "Library" / "Application Support")
    else:
        root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(root) / "EngineeringApp" / "ollama"


def _bundled_executable() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    relative = "ollama.exe" if sys.platform.startswith("win") else "ollama"
    path = Path(getattr(sys, "_MEIPASS", "")) / "ollama-runtime" / relative
    return path if path.is_file() and (sys.platform.startswith("win") or os.access(path, os.X_OK)) else None


def ollama_executable() -> str | None:
    bundled = _bundled_executable()
    if bundled:
        return str(bundled)
    system = shutil.which("ollama")
    return system


def _request(path: str, payload: dict | None = None, timeout: float = 10) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        OLLAMA_URL + path, data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(8192))
            detail = body.get("error", "") if isinstance(body, dict) else ""
            if not isinstance(detail, str):
                detail = ""
        except (OSError, ValueError):
            detail = ""
        model = payload.get("model") if isinstance(payload, dict) else None
        raise OllamaHTTPError(path, exc.code, " ".join(detail.split())[:500], model) from exc
    except (OSError, TimeoutError, urllib.error.URLError, ValueError) as exc:
        raise RuntimeError(f"Ollama request failed: {exc}") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Ollama returned an invalid response.")
    if isinstance(payload, dict) and isinstance(payload.get("model"), str):
        _record_response(path, payload["model"], result)
    return result


def _chat_once(model: str, prompt: str, images: list[bytes], json_mode: bool) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt,
                      "images": [base64.b64encode(image).decode("ascii") for image in images]}],
        "stream": False,
        "think": False,
        "options": {"num_ctx": OLLAMA_CONTEXT_LENGTH},
    }
    if json_mode:
        payload["format"] = "json"
    reply = _request("/api/chat", payload, timeout=900)
    message = reply.get("message")
    if not isinstance(message, dict):
        raise OllamaResponseError("invalid_message", "Ollama returned no message.")
    content = message.get("content")
    metadata = last_response_metadata()
    if metadata:
        metadata["response_length"] = len(content) if isinstance(content, str) else 0
        _LAST_RESPONSE.value = metadata
    if not isinstance(content, str) or not content.strip():
        code = "thinking_only" if message.get("thinking") else "empty_content"
        raise OllamaResponseError(code, "Ollama returned no text answer.", model)
    return content


def _generate_once(model: str, prompt: str, images: list[bytes], json_mode: bool) -> str:
    payload = {
        "model": model,
        "prompt": prompt,
        "images": [base64.b64encode(image).decode("ascii") for image in images],
        "stream": False,
        "think": False,
        "options": {"num_ctx": OLLAMA_CONTEXT_LENGTH},
    }
    if json_mode:
        payload["format"] = "json"
    reply = _request("/api/generate", payload, timeout=900)
    content = reply.get("response")
    metadata = last_response_metadata()
    if metadata:
        metadata["response_length"] = len(content) if isinstance(content, str) else 0
        _LAST_RESPONSE.value = metadata
    if not isinstance(content, str) or not content.strip():
        raise OllamaResponseError("empty_response", "Ollama returned no generated response.", model)
    return content


def chat(model: str, prompt: str, images: list[bytes]) -> str:
    model = normalize_ollama_model(model)
    _LAST_RESPONSE.value = {
        "model": model, "endpoint": "/api/chat", "tokens_used": 0, "response_length": 0,
    }
    ensure_model(model)
    # JSON mode can yield empty output on some vision models; retry without it.
    try:
        return _chat_once(model, prompt, images, json_mode=True)
    except OllamaResponseError as exc:
        logger.warning("Ollama chat returned %s; retrying without JSON mode.", exc.code)
        _report_progress("Ollama returned an empty answer; retrying without JSON mode")
    try:
        return _chat_once(model, prompt, images, json_mode=False)
    except OllamaResponseError as exc:
        logger.warning("Ollama chat returned %s; trying the generate endpoint.", exc.code)
        _report_progress("Ollama chat returned no answer; retrying with the generate endpoint")
    try:
        return _generate_once(model, prompt, images, json_mode=True)
    except OllamaResponseError as exc:
        logger.warning("Ollama generate returned %s; retrying without JSON mode.", exc.code)
        _report_progress("Ollama generate returned an empty answer; retrying without JSON mode")
        return _generate_once(model, prompt, images, json_mode=False)


def ensure_server(timeout: float = 60) -> None:
    global _PROCESS
    with _LOCK:
        try:
            _check_server()
            return
        except RuntimeError:
            pass
        executable = ollama_executable()
        if not executable:
            raise RuntimeError("The bundled Ollama runtime is unavailable.")
        env = os.environ.copy()
        env["OLLAMA_HOST"] = "127.0.0.1:11434"
        env["OLLAMA_MODELS"] = str(_data_dir() / "models")
        try:
            _PROCESS = subprocess.Popen(
                [executable, "serve"], cwd=str(Path(executable).parent), env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise RuntimeError(f"Could not start Ollama: {exc}") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                _check_server()
                return
            except RuntimeError:
                if _PROCESS.poll() is not None:
                    raise RuntimeError("The Ollama server stopped during startup; "
                                       "port 11434 may be occupied or unavailable.")
                time.sleep(0.5)
        if _PROCESS.poll() is None:
            _PROCESS.terminate()
        raise RuntimeError("Timed out waiting for the local Ollama server.")


def _check_server() -> None:
    response = _request("/api/version")
    if not isinstance(response.get("version"), str) or not response["version"].strip():
        raise RuntimeError("The service on port 11434 did not return an Ollama version.")


def installed_models() -> list[str]:
    ensure_server()
    models = _request("/api/tags", timeout=30).get("models", [])
    if not isinstance(models, list):
        raise RuntimeError("Ollama returned an invalid model list.")
    return sorted({name for model in models if isinstance(model, dict)
                   for name in (model.get("name"), model.get("model"))
                   if isinstance(name, str) and name})


def ensure_model(model: str | None = None) -> None:
    model = normalize_ollama_model(model or selected_model())
    with _MODEL_LOCK:
        ensure_server()
        tags = _request("/api/tags", timeout=30).get("models", [])
        if not isinstance(tags, list):
            raise RuntimeError("Ollama returned an invalid model list.")
        if any(tag.get("name") == model or tag.get("model") == model
               for tag in tags if isinstance(tag, dict)):
            return
        result = _request("/api/pull", {"name": model, "stream": False}, timeout=3600)
        if result.get("status") != "success":
            raise RuntimeError("Ollama did not confirm the vision model download succeeded.")


def install_model(model: str, progress_callback=None) -> None:
    """Pull a supported model and report actual Ollama download progress."""
    with _MODEL_LOCK:
        _install_model_stream(model, progress_callback)


def _install_model_stream(model: str, progress_callback=None) -> None:
    model = normalize_ollama_model(model)
    ensure_server()
    request = urllib.request.Request(
        OLLAMA_URL + "/api/pull",
        data=json.dumps({"name": model, "stream": True}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=3600) as response:
            for line in response:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError as exc:
                    raise RuntimeError("Ollama returned invalid model download progress.") from exc
                if not isinstance(event, dict):
                    raise RuntimeError("Ollama returned invalid model download progress.")
                if event.get("error"):
                    raise RuntimeError(f"Ollama model download failed: {str(event['error'])[:300]}")
                total = event.get("total")
                completed = event.get("completed")
                if progress_callback and isinstance(total, int) and isinstance(completed, int) and total > 0:
                    progress_callback(model, min(completed, total), total)
                if event.get("status") == "success":
                    return
    except urllib.error.HTTPError as exc:
        raise OllamaHTTPError("/api/pull", exc.code, exc.reason, model) from exc
    except (OSError, TimeoutError, urllib.error.URLError) as exc:
        raise RuntimeError(f"Ollama model download failed: {exc}") from exc
    raise RuntimeError("Ollama did not confirm the vision model download succeeded.")


def validate_model(model: str) -> str:
    """Check that an already-installed model accepts an image and returns JSON text."""
    model = normalize_ollama_model(model)
    if model not in installed_models():
        raise RuntimeError(f"{model} is not installed.")
    try:
        from PIL import Image, ImageDraw
        from io import BytesIO

        image = Image.new("RGB", (256, 160), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 30, 110, 110), outline="black", width=4)
        draw.line((110, 70, 220, 70), fill="black", width=4)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        prompt = ('Inspect the simple test diagram and return JSON only in this exact shape: '
                  '{"image_received":true,"description":"short description"}.')
        response = _chat_once(model, prompt, [buffer.getvalue()], json_mode=True)
        parsed = json.loads(response)
    except OllamaHTTPError:
        raise
    except (ImportError, OSError, ValueError, OllamaResponseError) as exc:
        raise RuntimeError(f"Model validation failed: {exc}") from exc
    if not isinstance(parsed, dict) or parsed.get("image_received") is not True:
        raise RuntimeError("Model validation failed: response did not confirm image processing.")
    if not isinstance(parsed.get("description"), str) or not parsed["description"].strip():
        raise RuntimeError("Model validation failed: response did not include a description.")
    return parsed["description"].strip()


def prepare_local_fallback() -> None:
    """Run on application startup; keep model download and server startup off the UI thread."""
    global _PREPARING
    with _LOCK:
        if _PREPARING:
            return
        _PREPARING = True

    def prepare():
        try:
            ensure_model()
            logger.info("Local Ollama fallback is ready (%s).", selected_model())
        except Exception:
            logger.exception("Could not prepare the local Ollama fallback.")
        finally:
            global _PREPARING
            with _LOCK:
                _PREPARING = False

    threading.Thread(target=prepare, name="ollama-startup", daemon=True).start()


def stop_owned_server() -> None:
    if _PROCESS is not None and _PROCESS.poll() is None:
        _PROCESS.terminate()
        try:
            _PROCESS.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _PROCESS.kill()
            _PROCESS.wait()


atexit.register(stop_owned_server)
