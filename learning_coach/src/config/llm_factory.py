"""One place to choose the chat model. Agents call get_llm() and never build models themselves."""

import os
from contextvars import ContextVar
from dataclasses import dataclass

from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))


@dataclass(frozen=True)
class Provider:
    label: str
    base_url: str
    key_var: str
    model_var: str
    default_model: str


PROVIDERS = {
    "groq": Provider(
        "Groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "openai/gpt-oss-120b",
    ),
    "deepseek": Provider(
        "DeepSeek",
        os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip(),
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_MODEL",
        "deepseek-chat",
    ),
    # Any OpenAI-compatible endpoint, entered in the UI or set via CUSTOM_LLM_* env vars.
    "custom": Provider(
        "Custom",
        os.getenv("CUSTOM_LLM_BASE_URL", "").strip(),
        "CUSTOM_LLM_API_KEY",
        "CUSTOM_LLM_MODEL",
        "",
    ),
}

# Order shown in the picker; the first one with a key is the default.
PICKER_ORDER = ["groq", "deepseek"]


def default_model(provider: str) -> str:
    p = PROVIDERS[provider]
    return os.getenv(p.model_var, p.default_model)


def has_key(provider: str) -> bool:
    p = PROVIDERS[provider]
    if provider == "custom":
        return bool(p.base_url and default_model(provider))
    return bool(os.getenv(p.key_var, "").strip())


@dataclass(frozen=True)
class ModelChoice:
    provider: str
    model: str
    base_url: str = ""  # only for a custom endpoint typed into the UI

    @property
    def label(self) -> str:
        return f"{PROVIDERS[self.provider].label} · {self.model}"


def model_choices() -> list[ModelChoice]:
    """Models offered in the picker: every provider that has an API key."""
    ready = [ModelChoice(p, default_model(p)) for p in PICKER_ORDER if has_key(p)]
    return ready or [ModelChoice("groq", default_model("groq"))]


def default_choice() -> ModelChoice:
    return model_choices()[0]


_selected: ContextVar[ModelChoice | None] = ContextVar("selected_model", default=None)


def use_model(choice: ModelChoice | None) -> None:
    """Select the model for this chat session; None means the default."""
    _selected.set(choice)


def current_choice() -> ModelChoice:
    return _selected.get() or default_choice()


def get_model_name() -> str:
    return current_choice().model


def _build(choice: ModelChoice, temperature: float, json_mode: bool) -> ChatOpenAI:
    p = PROVIDERS[choice.provider]
    return ChatOpenAI(
        model=choice.model or default_model(choice.provider),
        base_url=choice.base_url or p.base_url,
        api_key=SecretStr(os.getenv(p.key_var) or "not-needed"),
        temperature=temperature,
        max_retries=5,
        timeout=TIMEOUT_SECONDS,
        model_kwargs={"response_format": {"type": "json_object"}} if json_mode else {},
    )


def _fallbacks_for(chosen: ModelChoice) -> list[ModelChoice]:
    """Same provider's default model first, then the other providers that have a key."""
    options = []
    if chosen.provider != "custom":
        options.append(ModelChoice(chosen.provider, default_model(chosen.provider)))
    options += [
        ModelChoice(p, default_model(p))
        for p in PICKER_ORDER
        if p != chosen.provider and has_key(p)
    ]
    return [c for c in options if c != chosen]


def get_llm(
    temperature: float = 0.1,
    json_mode: bool = False,
    tools=None,
    name: str | None = None,
):
    """Chat model for the selected choice, with fallbacks. `name` becomes the Langfuse run name."""

    def ready(choice: ModelChoice, is_fallback: bool):
        llm = _build(choice, temperature, json_mode)
        if tools:
            llm = llm.bind_tools(tools)
        config: dict = {"metadata": {"llm_fallback": is_fallback}}
        if name:
            config["run_name"] = name
        return llm.with_config(**config)

    chosen = current_choice()
    primary = ready(chosen, is_fallback=False)
    backups = [ready(c, is_fallback=True) for c in _fallbacks_for(chosen)]
    return primary.with_fallbacks(backups) if backups else primary


class FallbackWatcher(BaseCallbackHandler):
    """Records which fallback model answered, so the UI can say so."""

    def __init__(self):
        self.used: set[str] = set()

    def on_chat_model_start(self, serialized, messages, *, metadata=None, **kwargs):
        if (metadata or {}).get("llm_fallback"):
            params = kwargs.get("invocation_params") or {}
            self.used.add(params.get("model") or params.get("model_name") or "fallback model")
