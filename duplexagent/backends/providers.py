"""Text-model providers for the worker.

Every provider here speaks the OpenAI chat-completions protocol, so one backend
(``OpenAICompatBackend``) serves all of them; a provider is only a base URL, the
environment variables its key may live in, and a default model where the project has
one it was actually run with.

    DUPLEXAGENT_BACKEND_PROVIDER   a name below, or ``custom`` (default: ``openrouter``,
                                   or ``custom`` when DUPLEXAGENT_BACKEND_BASE_URL is set)
    DUPLEXAGENT_BACKEND_BASE_URL   overrides the provider's URL (required for ``custom``)
    DUPLEXAGENT_BACKEND_API_KEY    overrides the provider's key variable
    DUPLEXAGENT_BACKEND_MODEL      overrides the genome's ``worker/config.json`` model

Model ids change faster than this file. Only ``openrouter`` carries a default; for the
others set ``DUPLEXAGENT_BACKEND_MODEL`` (or ``model`` in the genome) to an id your
account serves.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    key_env: tuple[str, ...] = ()
    default_model: str = ""
    needs_key: bool = True
    json_mode: bool = True  # sends response_format={"type": "json_object"}; the backend retries without it on a 400
    note: str = ""


PROVIDERS: dict[str, Provider] = {
    p.name: p
    for p in (
        Provider("openrouter", "https://openrouter.ai/api/v1", ("OPENROUTER_API_KEY",), default_model="deepseek/deepseek-v4.1-flash", note="one key for many vendors; also serves JEV"),
        Provider("openai", "https://api.openai.com/v1", ("OPENAI_API_KEY",)),
        Provider("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1", ("DASHSCOPE_API_KEY",), note="Qwen text models; the same key serves Qwen realtime"),
        Provider("dashscope-intl", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", ("DASHSCOPE_API_KEY",)),
        Provider("deepseek", "https://api.deepseek.com/v1", ("DEEPSEEK_API_KEY",)),
        Provider("anthropic", "https://api.anthropic.com/v1", ("ANTHROPIC_API_KEY",), json_mode=False, note="Anthropic's OpenAI-compatible endpoint"),
        Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", ("GEMINI_API_KEY", "GOOGLE_API_KEY"), note="Google's OpenAI-compatible endpoint"),
        Provider("moonshot", "https://api.moonshot.cn/v1", ("MOONSHOT_API_KEY",)),
        Provider("xai", "https://api.x.ai/v1", ("XAI_API_KEY",)),
        Provider("siliconflow", "https://api.siliconflow.cn/v1", ("SILICONFLOW_API_KEY",)),
        Provider("ollama", "http://127.0.0.1:11434/v1", (), needs_key=False, note="local; no key"),
        Provider("vllm", "http://127.0.0.1:8000/v1", (), needs_key=False, note="local vLLM / llama.cpp / LM Studio server; set the URL if it differs"),
        Provider("custom", "", (), needs_key=False, note="any OpenAI-compatible endpoint: set DUPLEXAGENT_BACKEND_BASE_URL"),
    )
}


@dataclass(frozen=True)
class ResolvedProvider:
    provider: Provider
    base_url: str
    api_key: str
    model: str  # "" = take the genome's model

    @property
    def usable(self) -> bool:
        return bool(self.base_url) and (bool(self.api_key) or not self.provider.needs_key)

    def problem(self) -> str:
        if not self.base_url:
            return "no_backend_base_url"
        if self.provider.needs_key and not self.api_key:
            wanted = " or ".join(("DUPLEXAGENT_BACKEND_API_KEY",) + self.provider.key_env)
            return f"no_backend_api_key: set {wanted}"
        return ""


def resolve_provider(name: str | None = None, *, base_url: str | None = None, api_key: str | None = None, model: str | None = None, key_file: str | None = None, env: dict[str, str] | None = None) -> ResolvedProvider:
    """Explicit arguments win, then ``DUPLEXAGENT_BACKEND_*``, then the provider's own defaults."""
    env = os.environ if env is None else env
    url_override = base_url or env.get("DUPLEXAGENT_BACKEND_BASE_URL", "").strip()
    chosen = (name or env.get("DUPLEXAGENT_BACKEND_PROVIDER", "").strip() or ("custom" if url_override else "openrouter")).lower()
    if chosen not in PROVIDERS:
        raise ValueError(f"unknown backend provider {chosen!r}; known: {', '.join(sorted(PROVIDERS))}")
    provider = PROVIDERS[chosen]
    key = api_key or env.get("DUPLEXAGENT_BACKEND_API_KEY", "").strip()
    if not key:
        key = next((env[k].strip() for k in provider.key_env if env.get(k, "").strip()), "")
    if not key and chosen == "custom":
        # an explicit URL with no provider name keeps the earlier behaviour: any of the common keys
        key = next((env[k].strip() for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY") if env.get(k, "").strip()), "")
    if not key and key_file and os.path.exists(key_file):
        with open(key_file, encoding="utf-8") as fh:
            key = fh.read().strip()
    return ResolvedProvider(
        provider=provider,
        base_url=(url_override or provider.base_url).rstrip("/"),
        api_key=key,
        model=model or env.get("DUPLEXAGENT_BACKEND_MODEL", "").strip() or "",
    )
