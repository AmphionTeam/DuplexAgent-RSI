"""Realtime speech-model providers: endpoint, model, key and audio format of each API.

One table, read by the demo, the front-desk voice, live scenarios and live RSI. Select a
provider with ``DUPLEXAGENT_FRONTEND``; every field has its own environment override.

    name     API                          default model                    audio in / out
    qwen     DashScope Qwen Realtime      qwen-audio-3.0-realtime-flash    16 / 24 kHz
    openai   OpenAI Realtime (GA, beta)   gpt-realtime                     24 / 24 kHz
    stepfun  StepFun Realtime             stepaudio-3-realtime-preview     24 / 24 kHz
    gemini   Google Gemini Live           gemini-3.8-live                  16 / 24 kHz

Keys come from the first environment variable that is set, else ``secrets/<key_file>``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from duplexagent.core.capabilities import GEMINI_LIVE, OPENAI_REALTIME, QWEN_REALTIME, STEPFUN_REALTIME, FrontendCapabilities

SECRETS = Path(__file__).resolve().parents[2] / "secrets"


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    dialect: str
    url: str
    model: str
    key_env: tuple[str, ...]
    key_file: str
    in_rate: int
    out_rate: int
    capabilities: FrontendCapabilities
    url_env: str = ""
    model_env: str = ""
    voice_env: str = ""
    key_url: str = ""

    def endpoint(self) -> str:
        return (os.environ.get(self.url_env) if self.url_env else "") or self.url

    def model_id(self) -> str:
        return (os.environ.get(self.model_env) if self.model_env else "") or self.model

    def voice(self) -> str | None:
        return ((os.environ.get(self.voice_env) if self.voice_env else "") or "").strip() or None

    def api_key(self) -> str:
        for name in self.key_env:
            if os.environ.get(name, "").strip():
                return os.environ[name].strip()
        path = Path(os.environ.get(f"DUPLEXAGENT_{self.name.upper()}_KEY_FILE", "") or SECRETS / self.key_file)
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "model": self.model_id(), "url": self.endpoint(), "in_rate": self.in_rate, "out_rate": self.out_rate, "key_present": bool(self.api_key())}


PROVIDERS: dict[str, Provider] = {
    p.name: p
    for p in (
        Provider(
            name="qwen",
            label="Qwen Realtime (DashScope)",
            dialect="qwen",
            url="wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
            model="qwen-audio-3.0-realtime-flash",
            key_env=("DASHSCOPE_API_KEY",),
            key_file="dashscope.key",
            in_rate=16000,
            out_rate=24000,
            capabilities=QWEN_REALTIME,
            url_env="DUPLEXAGENT_QWEN_URL",
            model_env="DUPLEXAGENT_QWEN_MODEL",
            voice_env="DUPLEXAGENT_QWEN_VOICE",
            key_url="https://bailian.console.aliyun.com/",
        ),
        Provider(
            name="openai",
            label="OpenAI Realtime",
            dialect="openai",
            url="wss://api.openai.com/v1/realtime",
            model="gpt-realtime",
            key_env=("OPENAI_API_KEY",),
            key_file="openai.key",
            in_rate=24000,
            out_rate=24000,
            capabilities=OPENAI_REALTIME,
            url_env="DUPLEXAGENT_OPENAI_REALTIME_URL",
            model_env="DUPLEXAGENT_OPENAI_REALTIME_MODEL",
            voice_env="DUPLEXAGENT_OPENAI_REALTIME_VOICE",
            key_url="https://platform.openai.com/api-keys",
        ),
        Provider(
            name="stepfun",
            label="StepFun Realtime",
            dialect="stepfun",
            url="wss://api.stepfun.com/v1/realtime",
            model="stepaudio-3-realtime-preview",
            key_env=("STEPFUN_API_KEY",),
            key_file="stepfun.key",
            in_rate=24000,
            out_rate=24000,
            capabilities=STEPFUN_REALTIME,
            url_env="DUPLEXAGENT_STEPFUN_URL",
            model_env="DUPLEXAGENT_STEPFUN_MODEL",
            voice_env="DUPLEXAGENT_STEPFUN_VOICE",
            key_url="https://platform.stepfun.com/",
        ),
        Provider(
            name="gemini",
            label="Google Gemini Live",
            dialect="gemini",
            url="wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
            model="gemini-3.8-live",
            key_env=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            key_file="gemini.key",
            in_rate=16000,
            out_rate=24000,
            capabilities=GEMINI_LIVE,
            url_env="DUPLEXAGENT_GEMINI_URL",
            model_env="DUPLEXAGENT_GEMINI_MODEL",
            voice_env="DUPLEXAGENT_GEMINI_VOICE",
            key_url="https://aistudio.google.com/apikey",
        ),
    )
}

_ALIASES = {"dashscope": "qwen", "gpt": "openai", "gpt-realtime": "openai", "step": "stepfun", "google": "gemini", "gemini-live": "gemini"}


def provider_name(raw: str | None = None) -> str:
    """The provider selected by ``raw`` or ``DUPLEXAGENT_FRONTEND`` (default ``qwen``)."""
    value = (raw if raw is not None else os.environ.get("DUPLEXAGENT_LIVE_FRONTEND") or os.environ.get("DUPLEXAGENT_FRONTEND") or "qwen").strip().lower()
    value = _ALIASES.get(value, value)
    if value not in PROVIDERS:
        raise ValueError(f"unknown frontend {value!r}; choose one of {', '.join(PROVIDERS)}")
    return value


def get_provider(name: str | None = None) -> Provider:
    return PROVIDERS[provider_name(name)]


def realtime_args(name: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Constructor arguments of ``RealtimeFrontend`` (or a subclass) for the provider;
    keyword arguments override the table."""
    p = get_provider(name)
    args: dict[str, Any] = {"dialect": p.dialect, "url": p.endpoint(), "api_key": p.api_key(), "model": p.model_id(), "voice": p.voice(), "capabilities": p.capabilities, "audio_rate": p.in_rate}
    args.update(kwargs)
    return args
