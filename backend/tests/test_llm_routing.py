"""
Per-task LLM routing (rag/llm.py): which provider each task uses, and the
OpenAI fallback when the local Ollama model fails.
"""
import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from rag import llm as llm_mod
from rag.config import rag_settings
from rag.llm import TASKS, get_chat_model, provider_for


@pytest.fixture(autouse=True)
def openai_everywhere(monkeypatch):
    """Start every test from the default: all tasks on OpenAI, fallback on."""
    monkeypatch.setattr(rag_settings, "llm_provider", "openai")
    for task in TASKS:
        monkeypatch.setattr(rag_settings, f"llm_provider_{task}", "")
    monkeypatch.setattr(rag_settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(rag_settings, "llm_fallback_to_openai", True)


def test_default_is_openai_for_every_task():
    assert {provider_for(t) for t in TASKS} == {"openai"}


def test_one_task_can_move_to_ollama(monkeypatch):
    monkeypatch.setattr(rag_settings, "llm_provider_triage", "ollama")
    assert provider_for("triage") == "ollama"
    assert provider_for("diagnosis") == "openai"


def test_local_mode_with_a_task_kept_on_openai(monkeypatch):
    monkeypatch.setattr(rag_settings, "llm_provider", "ollama")
    monkeypatch.setattr(rag_settings, "llm_provider_diagnosis", "OpenAI ")
    assert provider_for("triage") == "ollama"
    assert provider_for("diagnosis") == "openai"


def test_unknown_provider_falls_back_to_openai(monkeypatch):
    monkeypatch.setattr(rag_settings, "llm_provider_triage", "claude-local")
    assert provider_for("triage") == "openai"


def test_unknown_task_is_an_error():
    with pytest.raises(ValueError):
        provider_for("summarise")


def test_openai_task_builds_chatopenai():
    from langchain_openai import ChatOpenAI
    model = get_chat_model("diagnosis", max_tokens=50, timeout=7)
    assert isinstance(model, ChatOpenAI)
    assert model.model_name == rag_settings.llm_model
    assert model.max_tokens == 50 and model.request_timeout == 7


def test_ollama_task_uses_json_mode_and_openai_fallback(monkeypatch):
    from langchain_ollama import ChatOllama
    from langchain_openai import ChatOpenAI
    monkeypatch.setattr(rag_settings, "llm_provider_triage", "ollama")
    model = get_chat_model("triage", json_mode=True)
    assert isinstance(model.runnable, ChatOllama)
    assert model.runnable.model == rag_settings.ollama_llm_model
    assert model.runnable.format == "json"
    assert isinstance(model.fallbacks[0], ChatOpenAI)


def test_ollama_without_openai_key_has_no_fallback(monkeypatch):
    from langchain_ollama import ChatOllama
    monkeypatch.setattr(rag_settings, "llm_provider_runbook", "ollama")
    monkeypatch.setattr(rag_settings, "openai_api_key", "")
    model = get_chat_model("runbook")
    assert isinstance(model, ChatOllama)
    assert model.format is None


@pytest.mark.asyncio
async def test_failed_ollama_call_is_answered_by_openai(monkeypatch):
    monkeypatch.setattr(rag_settings, "llm_provider_triage", "ollama")

    def ollama_down(_):
        raise ConnectionError("ollama is not running")

    monkeypatch.setattr(llm_mod, "_ollama", lambda *a, **k: RunnableLambda(ollama_down))
    monkeypatch.setattr(llm_mod, "_openai",
                        lambda *a, **k: RunnableLambda(lambda _: AIMessage(content='{"priority": "high"}')))

    reply = await get_chat_model("triage", json_mode=True).ainvoke("ticket text")
    assert reply.content == '{"priority": "high"}'
