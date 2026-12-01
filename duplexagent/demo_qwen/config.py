"""Configuration of the demo and the front-desk voice.

Where things are, not how the harness behaves (that is the genome). Every field is
env-overridable:

  DUPLEXAGENT_FRONTEND            qwen | openai | stepfun | gemini   (duplexagent/frontends/providers.py)
  DUPLEXAGENT_QDEMO_MODEL         speech model id (default: the provider's)
  DUPLEXAGENT_QDEMO_VOICE         voice (default: the provider's)
  DUPLEXAGENT_QDEMO_GENOME        duplexagent/genomes/qwen_realtime
  DUPLEXAGENT_QDEMO_PORT          8789
  DUPLEXAGENT_QDEMO_SURFACE       ui | pet   (ui: browser dashboard. pet: desktop floating window)
  DUPLEXAGENT_QDEMO_GREETING      1 = the agent greets when the session opens (0 = silent start)
  DUPLEXAGENT_KEY_FILE            secrets/openrouter.key (the worker's text model)
  DUPLEXAGENT_BACKEND_MODEL       (empty: the genome's worker/config.json model wins)
  DUPLEXAGENT_DEMO_BOCHA_KEY      secrets/bocha.key (web search; optional)
  DUPLEXAGENT_QDEMO_WORKSPACE     runs/demo_qwen/workspaces
  DUPLEXAGENT_QDEMO_TRACES        runs/demo_qwen/traces
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from duplexagent.frontends.providers import Provider, get_provider
from duplexagent.live.config import LiveConfig

_PKG = Path(__file__).resolve().parent
_REPO = _PKG.parent.parent
_SECRETS = _REPO / "secrets"
_KEY_PARAM = re.compile(r"((?:[?&](?:api_)?key=)|(?:bearer\s+))[^\s&\"']+", re.IGNORECASE)


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default))


def _surface() -> str:
    raw = os.environ.get("DUPLEXAGENT_QDEMO_SURFACE", "ui").strip().lower()
    return raw if raw in {"ui", "pet"} else "ui"


@dataclass
class DemoQwenConfig:
    # the browser captures at the provider's input rate and plays its output rate, so the server
    # passes audio through without resampling
    live: LiveConfig = field(default_factory=LiveConfig)
    realtime_model: str = ""
    realtime_voice: str | None = None
    browser_in_rate: int = 16000
    browser_out_rate: int = 24000
    greeting: bool = field(default_factory=lambda: os.environ.get("DUPLEXAGENT_QDEMO_GREETING", "1") not in ("0", "false", "no"))
    greeting_instructions: str = (
        "会话刚打开。用一句短、友好的中英双语打招呼（先中文后英文，或一句里两种都有），告诉用户中文英文都可以说。不要罗列能力，不要调工具。"
        " / The session just opened. Greet in one short bilingual sentence (Chinese and English), and say they can speak either language. Do not list capabilities. Do not call tools."
    )
    # DashScope refuses response.create on an empty conversation; this user-role cue precedes the greeting
    greeting_cue: str = "[SESSION START] 用户刚加入通话，还没说话。 / The user has just joined the call and has not spoken yet."

    def provider(self) -> Provider:
        return get_provider(self.live.frontend)

    def interaction(self) -> str:
        return self.provider().name

    def __post_init__(self) -> None:
        p = self.provider()
        self.realtime_model = self.realtime_model or os.environ.get("DUPLEXAGENT_QDEMO_MODEL") or p.model_id()
        self.realtime_voice = self.realtime_voice or os.environ.get("DUPLEXAGENT_QDEMO_VOICE") or p.voice()
        self.browser_in_rate, self.browser_out_rate = p.in_rate, p.out_rate

    def speech_url(self) -> str:
        return self.provider().endpoint()

    def speech_key(self) -> str:
        return self.provider().api_key()

    def speech_key_hint(self) -> str:
        p = self.provider()
        return f"set {' or '.join(p.key_env)}, or put the key in secrets/{p.key_file}" + (f" (get one at {p.key_url})" if p.key_url else "")

    def redact(self, text: str) -> str:
        """Error text with every configured key masked, before it reaches a log, a trace or the browser.

        Gemini takes its key in the websocket URL, and some connection errors quote the URL."""
        out = _KEY_PARAM.sub(r"\1***", str(text))
        for secret in (self.speech_key(), self.live.api_key(), self.bocha_key()):
            if len(secret) >= 8:
                out = out.replace(secret, "***")
        return out

    # harness / UI
    genome: Path = field(default_factory=lambda: _env_path("DUPLEXAGENT_QDEMO_GENOME", str(_PKG.parent / "genomes" / "qwen_realtime")))
    static_dir: Path = field(default_factory=lambda: _PKG / "static")
    port: int = field(default_factory=lambda: int(os.environ.get("DUPLEXAGENT_QDEMO_PORT", "8789")))
    host: str = "0.0.0.0"
    # ui: the browser dashboard. pet: a frameless always-on-top window, not a browser tab.
    surface: str = field(default_factory=lambda: _surface())
    trace_root: Path = field(default_factory=lambda: _env_path("DUPLEXAGENT_QDEMO_TRACES", str(_REPO / "runs" / "demo_qwen" / "traces")))
    # session lifecycle: DashScope closes a session that produced no response for a while and on
    # any transport error; the bridge reopens one behind the same browser connection and re-injects
    # the harness memory's recovery text. A renewal is attempted at most this often.
    renew_min_interval_s: float = 3.0
    renew_max_attempts: int = 4
    # DashScope closes a session after about 180 s without a response (error
    # response_idle_timeout, then the socket closes some seconds later). The bridge renews
    # pre-emptively at this age when nothing is going on, so the user never meets the dead window.
    idle_renew_s: float = 165.0
    bocha_key_file: Path = field(default_factory=lambda: _env_path("DUPLEXAGENT_DEMO_BOCHA_KEY", str(_SECRETS / "bocha.key")))
    workspace_root: Path = field(default_factory=lambda: _env_path("DUPLEXAGENT_QDEMO_WORKSPACE", str(_REPO / "runs" / "demo_qwen" / "workspaces")))

    def bocha_key(self) -> str:
        k = os.environ.get("BOCHA_API_KEY")
        if k:
            return k
        return self.bocha_key_file.read_text(encoding="utf-8").strip() if self.bocha_key_file.exists() else ""

    def describe(self) -> dict[str, object]:
        return {
            "frontend": {**self.provider().describe(), "model": self.realtime_model, "voice": self.realtime_voice or "(default)"},
            "backend": {"base_url": self.live.backend_base_url, "model": self.live.backend_model or "(genome)", "key_present": bool(self.live.api_key())},
            "genome": str(self.genome),
            "port": self.port,
            "surface": self.surface,
            "bocha_key_present": bool(self.bocha_key()),
            "workspace_root": str(self.workspace_root),
            "trace_root": str(self.trace_root),
        }
