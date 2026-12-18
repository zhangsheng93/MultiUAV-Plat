import base64
import json
import logging
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
import requests

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import agent_api_service
from langchain_openai.chat_models import base as openai_chat_base
import uav_agent
from uav_agent import (
    ProviderTokenLoggingCallback,
    UAVControlAgent,
    build_user_message_content,
    get_model_capabilities,
    resolve_llm_api_key,
    resolve_llm_base_url,
    resolve_provider_llm_config,
)
from uav_api_client import UAVAPIClient


def _agent_without_init() -> UAVControlAgent:
    return UAVControlAgent.__new__(UAVControlAgent)


class FakeSessionClient:
    def get_current_session(self):
        return {"id": "session-qwen-1"}


class FakeAgentRuntime:
    def __init__(self, results):
        self.results = results if isinstance(results, list) else [results]
        self.invoke_calls = []
        self.invoke_count = 0

    def invoke(self, payload, config=None):
        self.invoke_calls.append(payload)
        result = self.results[min(self.invoke_count, len(self.results) - 1)]
        self.invoke_count += 1
        return result

    def stream(self, payload, config=None, stream_mode=None):
        self.invoke_calls.append(payload)
        result = self.results[min(self.invoke_count, len(self.results) - 1)]
        self.invoke_count += 1
        yield {"agent": {"messages": result.get("messages", [])}}


def _executable_qwen_agent(result, *, supports_vision: bool = True):
    agent = _agent_without_init()
    agent.client = FakeSessionClient()
    agent.llm_provider = "openai-compatible"
    agent.llm_model = "Qwen3.8-Flash-Next"
    agent.max_context_length = 262144
    agent.max_output_tokens = 65536
    agent.supports_vision = supports_vision
    agent.max_iterations = 150
    agent.max_empty_response_retries = 2
    agent.debug = False
    agent.share_blackboard_by_session = False
    agent.toolchain_json_recording = False
    agent._session_blackboards = {}
    agent._create_tools = lambda blackboard: []
    runtime = FakeAgentRuntime(result)
    agent._create_agent_runtime = lambda: runtime
    return agent, runtime


def test_example_settings_contains_sanitized_qwen38_flash_next_preset():
    example_path = project_root / "llm_settings.example.json"
    data = json.loads(example_path.read_text(encoding="utf-8"))
    preset = data["provider_configs"]["Qwen3.8 Flash Next"]

    assert preset["type"] == "openai-compatible"
    assert preset["base_url"] == ""
    assert preset["base_url_env"] == "QWEN_API_BASE_URL"
    assert preset["api_key"] == ""
    assert preset["api_key_env"] == "QWEN_API_KEY"
    assert preset["requires_api_key"] is True
    assert preset["default_model"] == "Qwen3.8-Flash-Next"
    assert "Qwen3.8-Flash-Next" in preset["default_models"]
    assert preset["max_context_length"] == 262144
    assert preset["max_output_tokens"] == 65536
    assert preset["supports_vision"] is True


def test_known_model_capabilities_resolve_qwen38_flash_next():
    caps = get_model_capabilities("Qwen3.8-Flash-Next")
    assert caps == {
        "max_context_length": 262144,
        "max_output_tokens": 65536,
        "supports_vision": True,
    }

    prefixed_caps = get_model_capabilities("qwen/Qwen3.8-Flash-Next")
    assert prefixed_caps == caps

    overridden = get_model_capabilities(
        "Qwen3.8-Flash-Next",
        {"max_output_tokens": 16384},
        supports_vision=False,
    )
    assert overridden == {
        "max_context_length": 262144,
        "max_output_tokens": 16384,
        "supports_vision": False,
    }


def test_resolve_provider_llm_config_uses_env_without_hardcoded_secrets(monkeypatch):
    monkeypatch.setenv("QWEN_API_BASE_URL", "https://qwen-gateway.example/v1")
    monkeypatch.setenv("QWEN_API_KEY", "dummy-qwen-key")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    example_path = project_root / "llm_settings.example.json"
    preset = json.loads(example_path.read_text(encoding="utf-8"))["provider_configs"]["Qwen3.8 Flash Next"]

    resolved = resolve_provider_llm_config("Qwen3.8 Flash Next", preset)

    assert resolved["llm_provider"] == "openai-compatible"
    assert resolved["llm_model"] == "Qwen3.8-Flash-Next"
    assert resolved["llm_base_url"] == "https://qwen-gateway.example/v1"
    assert resolved["llm_api_key"] == "dummy-qwen-key"
    assert resolved["max_context_length"] == 262144
    assert resolved["max_output_tokens"] == 65536
    assert resolved["supports_vision"] is True


def test_resolve_llm_base_url_and_api_key_fallbacks(monkeypatch):
    monkeypatch.delenv("QWEN_API_BASE_URL", raising=False)
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://fallback.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "fallback-key")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    cfg = {"base_url": "", "base_url_env": "QWEN_API_BASE_URL", "api_key": "", "api_key_env": "QWEN_API_KEY"}
    assert resolve_llm_base_url(cfg) == "https://fallback.example/v1"
    assert resolve_llm_api_key(cfg) == "fallback-key"
    assert resolve_llm_api_key({"api_key": ""}, allow_env_fallback=False) is None


def test_create_llm_passes_max_tokens_for_qwen38_flash_next(monkeypatch):
    captured = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(uav_agent, "ChatOpenAI", FakeChatOpenAI)

    agent = _agent_without_init()
    agent.debug = False
    agent.max_context_length = 262144
    agent.max_output_tokens = 65536
    agent.supports_vision = True

    agent._create_llm(
        llm_provider="openai-compatible",
        llm_model="Qwen3.8-Flash-Next",
        llm_api_key="dummy-key",
        llm_base_url="https://qwen.example/v1",
        temperature=0.1,
    )

    assert captured == {
        "model": "Qwen3.8-Flash-Next",
        "temperature": 0.1,
        "api_key": "dummy-key",
        "base_url": "https://qwen.example/v1",
        "max_tokens": 65536,
    }


def test_preserves_reasoning_field_variants_across_tool_calls():
    raw_message = {
        "role": "assistant",
        "content": "",
        "reasoning": "Checking obstacles before flying.",
        "tool_calls": [
            {
                "id": "call-2",
                "type": "function",
                "function": {"name": "list_drones", "arguments": "{}"},
            }
        ],
    }

    message = openai_chat_base._convert_dict_to_message(raw_message)
    payload = openai_chat_base._convert_message_to_dict(message)

    assert message.additional_kwargs["reasoning"] == raw_message["reasoning"]
    assert payload["reasoning"] == raw_message["reasoning"]


def test_preserves_reasoning_in_streaming_delta_chunks():
    from langchain_core.messages import AIMessageChunk

    chunk = openai_chat_base._convert_delta_to_message_chunk(
        {"role": "assistant", "content": "", "reasoning_content": "Planning route..."},
        AIMessageChunk,
    )
    assert chunk.additional_kwargs["reasoning_content"] == "Planning route..."


def test_real_chat_openai_serializes_qwen38_max_tokens_and_vision_blocks():
    agent = _agent_without_init()
    agent.debug = False
    agent.max_context_length = 262144
    agent.max_output_tokens = 65536
    agent.supports_vision = True

    llm = agent._create_llm(
        llm_provider="openai-compatible",
        llm_model="Qwen3.8-Flash-Next",
        llm_api_key="dummy-key",
        llm_base_url="https://qwen.example/v1",
        temperature=0.1,
    )

    content = build_user_message_content(
        "Inspect target",
        images=["data:image/png;base64,AAAA"],
        supports_vision=True,
    )
    payload = llm._get_request_payload([{"role": "user", "content": content}])

    assert payload["model"] == "Qwen3.8-Flash-Next"
    assert (payload.get("max_completion_tokens") or payload.get("max_tokens")) == 65536
    assert payload["messages"][0]["content"] == [
        {"type": "text", "text": "Inspect target"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]


def test_build_user_message_content_for_vision_inputs(tmp_path):
    assert build_user_message_content("Check drones", images=None, supports_vision=False) == "Check drones"

    with pytest.raises(ValueError, match="does not support vision"):
        build_user_message_content(
            "Inspect map",
            images=["https://images.example/map.png"],
            supports_vision=False,
        )

    img_file = tmp_path / "scene.png"
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
    img_file.write_bytes(png_bytes)

    blocks = build_user_message_content(
        "Inspect scene",
        images=[
            str(img_file),
            {"url": "https://images.example/overhead.jpg", "detail": "high"},
            "data:image/jpeg;base64,AAAA",
        ],
        supports_vision=True,
        allow_local_files=True,
    )

    expected_data_uri = f"data:image/png;base64,{base64.b64encode(png_bytes).decode('ascii')}"
    assert blocks == [
        {"type": "text", "text": "Inspect scene"},
        {"type": "image_url", "image_url": {"url": expected_data_uri}},
        {"type": "image_url", "image_url": {"url": "https://images.example/overhead.jpg", "detail": "high"}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
    ]

    with pytest.raises(ValueError, match="Local image file paths are not allowed"):
        build_user_message_content(
            "Inspect scene",
            images=[str(img_file)],
            supports_vision=True,
            allow_local_files=False,
        )


def test_execute_sends_multimodal_blocks_and_preserves_images_on_retry():
    agent, runtime = _executable_qwen_agent(
        [
            {"messages": [SimpleNamespace(content="", tool_calls=[])]},
            {"messages": [SimpleNamespace(content="Inspected image [TASK DONE]", tool_calls=[])]},
        ],
        supports_vision=True,
    )

    result = agent.execute("Inspect the scene", images=["data:image/png;base64,AAAA"])

    assert result["success"] is True
    assert result["output"] == "Inspected image [TASK DONE]"
    assert len(runtime.invoke_calls) == 2
    first_content = runtime.invoke_calls[0]["messages"][0]["content"]
    second_content = runtime.invoke_calls[1]["messages"][0]["content"]
    assert first_content == [
        {"type": "text", "text": "Inspect the scene"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]
    assert second_content[0]["type"] == "text"
    assert "Continue the UAV mission" in second_content[0]["text"]
    assert second_content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


def test_execute_streams_multimodal_blocks_with_step_callback():
    agent, runtime = _executable_qwen_agent(
        {"messages": [SimpleNamespace(content="Streamed [TASK DONE]", tool_calls=[])]},
        supports_vision=True,
    )
    updates = []

    result = agent.execute(
        "Check target from photo",
        step_callback=lambda steps: updates.append(steps),
        images=["https://images.example/target.png"],
    )

    assert result["success"] is True
    assert runtime.invoke_calls[0]["messages"][0]["content"] == [
        {"type": "text", "text": "Check target from photo"},
        {"type": "image_url", "image_url": {"url": "https://images.example/target.png"}},
    ]


def test_provider_token_callback_warns_near_context_limit(caplog):
    caplog.set_level(logging.INFO)
    callback = ProviderTokenLoggingCallback(
        command_id="cmd-qwen",
        provider="openai-compatible",
        model="Qwen3.8-Flash-Next",
        max_context_length=262144,
    )
    response = SimpleNamespace(
        llm_output={
            "token_usage": {
                "prompt_tokens": 230000,
                "completion_tokens": 500,
                "total_tokens": 230500,
            }
        },
        generations=[],
    )

    callback.on_llm_end(response)

    assert "nearing context limit" in caplog.text
    assert "max_context_length=262144" in caplog.text


def test_api_service_initializes_qwen38_preset_from_env(monkeypatch):
    captured = {}
    example_settings = json.loads((project_root / "llm_settings.example.json").read_text(encoding="utf-8"))
    example_settings["selected_provider"] = "Qwen3.8 Flash Next"

    class FakeUAVControlAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setenv("QWEN_API_BASE_URL", "https://qwen-service.example/v1")
    monkeypatch.setenv("QWEN_API_KEY", "dummy-service-key")
    monkeypatch.delenv("UAV_API_URL", raising=False)
    monkeypatch.delenv("UAV_API_KEY", raising=False)
    monkeypatch.setattr("agent_api_service.load_llm_settings", lambda _: example_settings)
    monkeypatch.setattr("agent_api_service.UAVControlAgent", FakeUAVControlAgent)

    agent_api_service.initialize_agent_from_settings()

    assert captured["llm_provider"] == "openai-compatible"
    assert captured["llm_model"] == "Qwen3.8-Flash-Next"
    assert captured["llm_base_url"] == "https://qwen-service.example/v1"
    assert captured["llm_api_key"] == "dummy-service-key"
    assert captured["max_context_length"] == 262144
    assert captured["max_output_tokens"] == 65536
    assert captured["supports_vision"] is True


def test_api_service_requires_base_url_for_qwen38_when_unset(monkeypatch):
    example_settings = json.loads((project_root / "llm_settings.example.json").read_text(encoding="utf-8"))
    example_settings["selected_provider"] = "Qwen3.8 Flash Next"

    for env_var in ("QWEN_API_BASE_URL", "LLM_BASE_URL", "OPENAI_BASE_URL", "OPENAI_API_BASE"):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("QWEN_API_KEY", "dummy-service-key")
    monkeypatch.setattr("agent_api_service.load_llm_settings", lambda _: example_settings)

    with pytest.raises(RuntimeError, match="requires a base_url"):
        agent_api_service.initialize_agent_from_settings()


def test_api_service_health_and_vision_command_validation(monkeypatch):
    executed = {}

    class FakeVisionAgent:
        llm_model = "Qwen3.8-Flash-Next"
        max_context_length = 262144
        max_output_tokens = 65536
        supports_vision = True

        def execute(self, command, callbacks=None, images=None, allow_local_files=True):
            executed.update(
                {
                    "command": command,
                    "images": images,
                    "allow_local_files": allow_local_files,
                }
            )
            return {"success": True, "output": "OK [TASK DONE]", "intermediate_steps": []}

    monkeypatch.setattr(agent_api_service, "agent_instance", FakeVisionAgent())
    client = TestClient(agent_api_service.app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {
        "status": "active",
        "agent_initialized": True,
        "model": "Qwen3.8-Flash-Next",
        "provider": "configured",
        "max_context_length": 262144,
        "max_output_tokens": 65536,
        "supports_vision": True,
    }

    ok_resp = client.post(
        "/agent/command",
        json={"command": "Inspect map", "images": ["data:image/png;base64,AAAA"]},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["success"] is True
    assert executed == {
        "command": "Inspect map",
        "images": ["data:image/png;base64,AAAA"],
        "allow_local_files": False,
    }

    local_path_resp = client.post(
        "/agent/command",
        json={"command": "Inspect map", "images": ["/etc/passwd"]},
    )
    assert local_path_resp.status_code == 400
    assert "Local image file paths are not allowed" in local_path_resp.json()["detail"]

    FakeVisionAgent.supports_vision = False
    no_vision_resp = client.post(
        "/agent/command",
        json={"command": "Inspect map", "images": ["data:image/png;base64,AAAA"]},
    )
    assert no_vision_resp.status_code == 400
    assert "does not support vision" in no_vision_resp.json()["detail"]


def test_uav_api_client_screenshot_helper_avoids_logging_binary_or_keys(monkeypatch, caplog):
    raw_png = b"\x89PNG\r\n\x1a\nsample-screenshot"

    class FakeBinaryResponse:
        status_code = 200
        content = raw_png
        headers = {"content-type": "image/png"}

        def raise_for_status(self):
            return None

    monkeypatch.setattr(requests, "request", lambda *args, **kwargs: FakeBinaryResponse())
    caplog.set_level(logging.INFO, logger="uav_api_client")

    client = UAVAPIClient("http://multi-uav.test", api_key="secret-uav-key")
    client.start_api_call_recording()
    data_url = client.get_current_session_screenshot_data_url(image_format="png", width=640, height=480)
    records = client.stop_api_call_recording()

    assert data_url == f"data:image/png;base64,{base64.b64encode(raw_png).decode('ascii')}"
    assert records[0]["response"] == {"content_type": "image/png", "bytes": len(raw_png)}
    assert "secret-uav-key" not in caplog.text
    assert "sample-screenshot" not in caplog.text
