from contextvars import ContextVar
from dataclasses import dataclass, field

import aiohttp

from llm.router import ModelRouter

from .. import config

from .base import ChatModelProvider
from .ollama import OllamaProvider
from .openai_compatible import OpenAICompatibleProvider


SUCODE_CONTEXT_SIZE = 12_288

job_ollama_url: ContextVar[str | None] = ContextVar("job_ollama_url", default=None)
selected_ollama_model: ContextVar[str | None] = ContextVar("selected_ollama_model", default=None)


@dataclass(frozen=True)
class DesktopChatProvider:
    base_url: str
    model: str
    api_key: str = field(repr=False)


desktop_chat_provider: ContextVar[DesktopChatProvider | None] = ContextVar(
    "desktop_chat_provider", default=None,
)


def build_provider(*, session: aiohttp.ClientSession | None = None) -> ChatModelProvider:
    name = config.AI_PROVIDER.casefold().replace("_", "-")
    job_url = job_ollama_url.get()
    desktop = desktop_chat_provider.get()
    if desktop is not None and job_url is None:
        return OpenAICompatibleProvider(
            desktop.base_url, desktop.model, desktop.api_key, config.AI_TEMPERATURE,
            session=session, allow_redirects=False,
        )
    if job_url is not None or name == "ollama":
        return OllamaProvider(
            job_url or config.AI_BASE_URL,
            selected_ollama_model.get() or config.AI_MODEL,
            config.AI_TEMPERATURE,
            session=session,
            context_size=SUCODE_CONTEXT_SIZE if job_url is not None else None,
        )
    if name in {"openai", "openai-compatible"}:
        if name == "openai" and not config.AI_API_KEY:
            raise ValueError("AI_API_KEY is required when AI_PROVIDER=openai")
        return OpenAICompatibleProvider(
            config.AI_BASE_URL,
            config.AI_MODEL,
            config.AI_API_KEY,
            config.AI_TEMPERATURE,
            session=session,
        )
    raise ValueError(
        f"unsupported AI_PROVIDER {config.AI_PROVIDER!r}; "
        "choose ollama, openai, or openai-compatible"
    )


def build_model_router(session: aiohttp.ClientSession) -> ModelRouter:
    """Bind the configured default provider once for an agent run."""
    return ModelRouter(build_provider(session=session))
