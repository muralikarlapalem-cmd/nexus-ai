"""
NEXUS AI · rag/llm.py
Builds the chat model for each task, so each task can use OpenAI or the
local Ollama model.

Every LLM call names its task. The provider for a task comes from .env:

  LLM_PROVIDER=openai              default for every task
                                   (ollama = local mode: every call goes to Ollama)
  LLM_PROVIDER_TRIAGE=ollama       override for one task; empty = use LLM_PROVIDER

  Tasks: answer (AI Knowledge Query), web_check (the yes/no "is this an IT
  question" check), triage, diagnosis, security, runbook.

Ollama calls use OLLAMA_LLM_MODEL (default nexus-it, the fine-tuned
Llama-3.2-3B). With LLM_FALLBACK_TO_OPENAI=true and an OpenAI key set, an
Ollama call that fails or times out is sent to OpenAI instead, so a slow or
stopped local model never blocks a ticket.
"""

from langchain_core.runnables import Runnable
from loguru import logger

from rag.config import rag_settings

TASKS = ("answer", "web_check", "triage", "diagnosis", "security", "runbook")
PROVIDERS = ("openai", "ollama")


def provider_for(task: str) -> str:
    """The provider configured for a task: its own setting, else LLM_PROVIDER."""
    if task not in TASKS:
        raise ValueError(f"Unknown LLM task '{task}'. Known tasks: {', '.join(TASKS)}")
    override = (getattr(rag_settings, f"llm_provider_{task}", "") or "").strip().lower()
    provider = override or (rag_settings.llm_provider or "openai").strip().lower()
    if provider not in PROVIDERS:
        logger.warning(f"Unknown LLM provider '{provider}' for task '{task}'; using openai")
        provider = "openai"
    return provider


def _openai(temperature: float, max_tokens: int | None, streaming: bool,
            timeout: float | None):
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(
        model=rag_settings.llm_model,
        temperature=temperature,
        max_tokens=max_tokens,
        api_key=rag_settings.openai_api_key,
        streaming=streaming,
        timeout=timeout or rag_settings.llm_timeout_seconds,
        max_retries=rag_settings.llm_max_retries,
    )


def _ollama(temperature: float, max_tokens: int | None, json_mode: bool):
    from langchain_ollama import ChatOllama
    return ChatOllama(
        model=rag_settings.ollama_llm_model,
        base_url=rag_settings.ollama_base_url,
        temperature=temperature,
        num_predict=max_tokens,
        num_ctx=rag_settings.ollama_num_ctx,
        # JSON mode makes a small model return valid JSON for the agents' schemas
        format="json" if json_mode else None,
        keep_alive=rag_settings.ollama_keep_alive,
        client_kwargs={"timeout": rag_settings.ollama_timeout_seconds},
    )


def get_chat_model(
    task: str,
    *,
    temperature: float = 0.0,
    max_tokens: int | None = None,
    json_mode: bool = False,
    streaming: bool = False,
    timeout: float | None = None,
) -> Runnable:
    """
    The chat model for a task. Call it with .ainvoke() or .astream() as usual;
    the reply's .content is the text either way.

    json_mode: the task expects a JSON object (used by Ollama; the OpenAI
               prompts already ask for JSON).
    timeout:   seconds for an OpenAI call (default LLM_TIMEOUT_SECONDS).
    """
    provider = provider_for(task)
    if provider == "openai":
        return _openai(temperature, max_tokens, streaming, timeout)

    local = _ollama(temperature, max_tokens, json_mode)
    logger.debug(f"LLM task '{task}' → Ollama model {rag_settings.ollama_llm_model}")
    if rag_settings.llm_fallback_to_openai and rag_settings.openai_api_key:
        return local.with_fallbacks([_openai(temperature, max_tokens, streaming, timeout)])
    return local
