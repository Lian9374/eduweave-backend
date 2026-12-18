import io
import json

import pytest
from pydantic import ValidationError

from eduweave.agent_contracts import Practice, ProgressTask, TeachingTask
from eduweave.agent_models import ChatModel, ModelRefused, ModelTimeout
from eduweave.agent_registry import describe_registry
from eduweave.agent_tools import SearchArgs, SourceArgs


def test_registry_and_contracts_are_strict():
    specs = describe_registry()
    assert {s["role"] for s in specs.values()} == {
        "Teaching",
        "Evaluation",
        "Learning",
        "Management",
    }
    assert specs["management.progress"]["tools"] == ()
    assert specs["teaching.generate"]["input"]["additionalProperties"] is False
    with pytest.raises(ValidationError):
        TeachingTask(objective="example", actor_id="injected")
    with pytest.raises(ValidationError):
        SearchArgs(query="example", course_id="injected", version_ids=[])
    with pytest.raises(ValidationError):
        SourceArgs(chunk_id="abc:1:1")
    with pytest.raises(ValidationError):
        Practice(
            question="One?",
            options=["A", "B"],
            correct_index=2,
            explanation="Example",
            chunk_ids=[],
        )
    with pytest.raises(ValidationError):
        ProgressTask(window_start="2026-01-01", window_end="2026-01-02")


def test_chat_adapter_records_usage_and_provider_refusal(monkeypatch):
    from eduweave import agent_models

    adapter = ChatModel("https://model.example.invalid/chat/completions", "requested", "local-test")
    payload = {
        "model": "actual-model",
        "usage": {"prompt_tokens": 37, "completion_tokens": 9},
        "choices": [{"message": {"content": '{"result":{}}'}}],
    }

    def respond(request, timeout):
        assert timeout == 3
        assert json.loads(request.data)["response_format"] == {"type": "json_object"}
        assert request.headers["Authorization"] == "Bearer local-test"
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(agent_models, "urlopen", respond)
    reply = adapter.complete("test", [], 3)
    assert reply.model == "actual-model" and reply.usage.prompt_tokens == 37
    payload["choices"][0]["message"] = {"refusal": "refused"}
    with pytest.raises(ModelRefused):
        adapter.complete("test", [], 3)

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(agent_models, "urlopen", timeout)
    with pytest.raises(ModelTimeout):
        adapter.complete("test", [], 3)
