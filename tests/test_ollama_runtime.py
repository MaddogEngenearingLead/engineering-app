from __future__ import annotations

import io
import urllib.error

import pytest

from app.services import ollama_runtime


def test_external_runtime_never_starts_server(monkeypatch):
    def check():
        raise RuntimeError("offline")
    monkeypatch.setattr(ollama_runtime, "_check_server", check)
    with pytest.raises(RuntimeError, match="Install Ollama separately"):
        ollama_runtime.ensure_server()


def test_external_runtime_reuses_running_server(monkeypatch):
    monkeypatch.setattr(ollama_runtime, "_check_server", lambda: None)
    ollama_runtime.ensure_server()


def test_ollama_chat_sends_images_and_json_mode(monkeypatch):
    seen = {}
    monkeypatch.setattr(ollama_runtime, "ensure_model", lambda *_args: None)

    def request(path, payload, timeout):
        seen.update(path=path, payload=payload, timeout=timeout)
        return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setattr(ollama_runtime, "_request", request)
    assert ollama_runtime.chat("qwen3-vl:4b", "Review this drawing.", [b"image"]) == '{"ok": true}'
    message = seen["payload"]["messages"][0]
    assert seen["path"] == "/api/chat"
    assert message["images"] == ["aW1hZ2U="]
    assert seen["payload"]["format"] == "json" and seen["payload"]["stream"] is False
    assert seen["payload"]["options"]["num_ctx"] == 16384


def test_http_error_includes_ollama_detail_and_diagnostic_code(monkeypatch):
    def fail(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {},
                                     io.BytesIO(b'{"error":"model does not support images"}'))

    monkeypatch.setattr(ollama_runtime.urllib.request, "urlopen", fail)
    with pytest.raises(ollama_runtime.OllamaHTTPError, match="model does not support images") as error:
        ollama_runtime._request("/api/chat", {"model": "test"})
    assert error.value.status == 400
    assert error.value.path == "/api/chat"
    assert error.value.category == "image_or_vision"


def test_http_error_without_json_keeps_status(monkeypatch):
    def fail(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b"not json"))

    monkeypatch.setattr(ollama_runtime.urllib.request, "urlopen", fail)
    with pytest.raises(ollama_runtime.OllamaHTTPError, match="HTTP 400"):
        ollama_runtime._request("/api/chat", {})


def test_server_check_requires_ollama_version(monkeypatch):
    monkeypatch.setattr(ollama_runtime, "_request", lambda *args, **kwargs: {})
    with pytest.raises(RuntimeError, match="did not return an Ollama version"):
        ollama_runtime._check_server()
    monkeypatch.setattr(ollama_runtime, "_request", lambda *args, **kwargs: {"version": "0.40.15"})
    ollama_runtime._check_server()


def test_missing_model_does_not_trigger_download(monkeypatch):
    calls = []
    monkeypatch.setattr(ollama_runtime, "ensure_server", lambda: None)
    def request(path, payload=None, timeout=10):
        calls.append(path)
        return {"models": []}
    monkeypatch.setattr(ollama_runtime, "_request", request)
    with pytest.raises(RuntimeError, match="not installed"):
        ollama_runtime.ensure_model("qwen3-vl:4b")
    assert calls == ["/api/tags"]
    monkeypatch.setattr(ollama_runtime, "_request", lambda *args, **kwargs: {"models": [{"name": "qwen3-vl:4b"}]})
    ollama_runtime.ensure_model("qwen3-vl:4b")


def test_installed_models_and_progress_reporting(monkeypatch):
    seen = []
    events = [
        b'{"status":"downloading","total":100,"completed":50}\n',
        b'{"status":"success"}\n',
    ]
    monkeypatch.setattr(ollama_runtime, "ensure_server", lambda: None)
    monkeypatch.setattr(ollama_runtime, "_request", lambda *args, **kwargs: {
        "models": [{"name": "qwen3-vl:4b"}]})
    monkeypatch.setattr(ollama_runtime.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(b"".join(events)))

    assert ollama_runtime.installed_models() == ["qwen3-vl:4b"]
    ollama_runtime.install_model("qwen3-vl:4b",
                                 lambda model, complete, total: seen.append((model, complete, total)))
    assert seen == [("qwen3-vl:4b", 50, 100)]


def test_model_validation_requires_image_and_json_response(monkeypatch):
    seen = {}
    monkeypatch.setattr(ollama_runtime, "installed_models", lambda: ["gemma3:4b"])

    def chat(model, prompt, images, json_mode):
        seen.update(model=model, prompt=prompt, images=images, json_mode=json_mode)
        return '{"image_received":true,"description":"A box connected to a line."}'

    monkeypatch.setattr(ollama_runtime, "_chat_once", chat)
    assert "box connected" in ollama_runtime.validate_model("gemma3:4b")
    assert seen["model"] == "gemma3:4b" and seen["json_mode"] is True
    assert len(seen["images"]) == 1 and seen["images"][0].startswith(b"\x89PNG")


def test_settings_choose_supported_local_model_and_keep_legacy_default(tmp_path, monkeypatch):
    from app.services import ai_review

    monkeypatch.setenv("AI_SETTINGS_FILE", str(tmp_path / "settings.json"))
    assert ai_review.load_settings()["ollama_model"] == "qwen3-vl:4b"
    ai_review.save_settings({"ollama_model": "qwen2.5-vl:7b"})
    assert ai_review.load_settings()["ollama_model"] == "qwen2.5-vl:7b"
    assert ai_review.OllamaProvider().model == "qwen2.5-vl:7b"
    ai_review.save_settings({"ollama_model": "unknown:model"})
    assert ai_review.load_settings()["ollama_model"] == "qwen3-vl:4b"


def test_hardware_recommendations_include_all_supported_models(monkeypatch):
    from app.services import ollama_management
    from app.services.ollama_config import DEFAULT_OLLAMA_MODEL, MODEL_PROFILES, SUPPORTED_VISION_MODELS

    hardware = {"ram_gb": 64, "vram_gb": 24}
    rows = ollama_management.recommendations(hardware)
    assert {row["model"] for row in rows} == set(SUPPORTED_VISION_MODELS)
    assert DEFAULT_OLLAMA_MODEL == "qwen3-vl:4b"
    assert MODEL_PROFILES["d3:9b"]["accuracy"] == "Experimental"
    assert all(row["status"] in {
        "Recommended", "Supported", "Not Recommended", "Insufficient Hardware"
    } for row in rows)


def test_chat_retries_without_json_mode_on_empty_content(monkeypatch):
    from app.services import ollama_runtime as rt

    calls = []

    def fake_request(path, payload=None, timeout=10):
        calls.append(payload)
        content = "" if "format" in payload else '{"ok": true}'
        return {"message": {"content": content}}

    monkeypatch.setattr(rt, "ensure_model", lambda *_args: None)
    monkeypatch.setattr(rt, "_request", fake_request)
    assert rt.chat("m", "p", []) == '{"ok": true}'
    assert len(calls) == 2 and "format" not in calls[1]


def test_chat_reports_response_error_code(monkeypatch):
    from app.services import ollama_runtime as rt

    monkeypatch.setattr(rt, "ensure_model", lambda *_args: None)

    def request(path, *args, **kwargs):
        if path == "/api/chat":
            return {"message": {"content": "", "thinking": "x"}}
        return {"response": ""}

    monkeypatch.setattr(rt, "_request", request)
    with pytest.raises(rt.OllamaResponseError) as info:
        rt.chat("m", "p", [])
    assert info.value.code == "empty_response"


def test_chat_falls_back_to_generate_when_chat_has_thinking_only(monkeypatch):
    from app.services import ollama_runtime as rt

    monkeypatch.setattr(rt, "ensure_model", lambda *_args: None)
    calls = []

    def request(path, payload=None, timeout=10):
        calls.append((path, payload))
        if path == "/api/chat":
            return {"message": {"content": "", "thinking": "x"}}
        return {"response": '{"ok": true}'}

    monkeypatch.setattr(rt, "_request", request)
    assert rt.chat("m", "p", [b"img"]) == '{"ok": true}'
    assert [path for path, _ in calls] == ["/api/chat", "/api/chat", "/api/generate"]
    assert calls[2][1]["images"] == ["aW1n"]
    assert calls[2][1]["prompt"] == "p"
    assert calls[2][1]["format"] == "json"
    assert calls[2][1]["think"] is False


def test_generate_retries_without_json_and_fails_after_four_attempts(monkeypatch):
    calls = []
    monkeypatch.setattr(ollama_runtime, "ensure_model", lambda *_args: None)

    def request(path, payload=None, timeout=10):
        calls.append((path, payload))
        return {"message": {"content": ""}} if path == "/api/chat" else {"response": ""}

    monkeypatch.setattr(ollama_runtime, "_request", request)
    with pytest.raises(ollama_runtime.OllamaResponseError, match="no generated response") as error:
        ollama_runtime.chat("m", "p", [b"img"])
    assert error.value.code == "empty_response"
    assert [path for path, _ in calls] == ["/api/chat", "/api/chat", "/api/generate", "/api/generate"]
    assert "format" not in calls[-1][1]
    assert calls[-1][1]["images"] == ["aW1n"]


def test_chat_does_not_retry_http_errors(monkeypatch):
    calls = []
    monkeypatch.setattr(ollama_runtime, "ensure_model", lambda *_args: None)

    def request(path, payload=None, timeout=10):
        calls.append(path)
        raise ollama_runtime.OllamaHTTPError(path, 400, "model does not support images")

    monkeypatch.setattr(ollama_runtime, "_request", request)
    with pytest.raises(ollama_runtime.OllamaHTTPError):
        ollama_runtime.chat("m", "p", [b"img"])
    assert calls == ["/api/chat"]
