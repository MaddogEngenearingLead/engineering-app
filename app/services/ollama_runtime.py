"""Connect only to an independently started local Ollama server."""
from __future__ import annotations

import base64
import json
import logging
import threading
import urllib.error
import urllib.request

from app.services.ollama_config import DEFAULT_OLLAMA_MODEL, normalize_ollama_model

logger = logging.getLogger(__name__)

OLLAMA_MODEL = DEFAULT_OLLAMA_MODEL
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_CONTEXT_LENGTH = 16384
_MODEL_LOCK = threading.Lock()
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


def ensure_server() -> None:
    """Check the external server; never launch or install an executable."""
    try:
        _check_server()
    except RuntimeError as exc:
        raise RuntimeError(
            "Ollama is not available at 127.0.0.1:11434. Install Ollama separately "
            "from https://ollama.com/download and start it yourself before using local AI."
        ) from exc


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
    if model not in installed_models():
        raise RuntimeError(
            f"{model} is not installed. Install it explicitly in AI settings or with Ollama, then retry."
        )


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
