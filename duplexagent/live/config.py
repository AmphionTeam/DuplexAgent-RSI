"""Configuration of live runs: a real speech API, the real worker, synthesized user speech.

Where things are, not how the harness behaves (that is the genome). Every field can be set
in the environment:

  DUPLEXAGENT_FRONTEND          qwen | openai | stepfun | gemini   (see duplexagent/frontends/providers.py)
  DUPLEXAGENT_LIVE_CONCURRENCY  parallel speech sessions (default 4)
  DUPLEXAGENT_BACKEND_BASE_URL  https://openrouter.ai/api/v1
  DUPLEXAGENT_BACKEND_MODEL     (empty: the genome's worker/config.json model wins)
  DUPLEXAGENT_KEY_FILE          secrets/openrouter.key
  DUPLEXAGENT_EXP_ROOT          runs/
  DUPLEXAGENT_LIVE_GENOME       genomes/qwen_realtime on qwen, genomes/basic otherwise
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from duplexagent.frontends.providers import Provider, get_provider, provider_name

_PKG = Path(__file__).resolve().parent
_BUNDLE = _PKG.parent.parent  # repository root
_SECRETS = _BUNDLE / "secrets"


def frontend_name() -> str:
    return provider_name()


def _default_genome() -> str:
    """The Qwen-adapted genome on Qwen, the basic genome everywhere else."""
    name = "qwen_realtime" if frontend_name() == "qwen" else "basic"
    return str(_BUNDLE / "duplexagent" / "genomes" / name)


@dataclass
class LiveConfig:
    # the exam clock: synthesized user speech and recorded agent audio run at this rate; the
    # adapter resamples to the provider's input rate
    audio_rate: int = 24000
    backend_base_url: str = field(default_factory=lambda: os.environ.get("DUPLEXAGENT_BACKEND_BASE_URL", "https://openrouter.ai/api/v1"))
    backend_model: str | None = field(default_factory=lambda: os.environ.get("DUPLEXAGENT_BACKEND_MODEL") or None)
    key_file: Path = field(default_factory=lambda: Path(os.environ.get("DUPLEXAGENT_KEY_FILE", str(_SECRETS / "openrouter.key"))))
    exp_root: Path = field(default_factory=lambda: Path(os.environ.get("DUPLEXAGENT_EXP_ROOT", str(_BUNDLE / "runs"))))
    genome: Path = field(default_factory=lambda: Path(os.environ.get("DUPLEXAGENT_LIVE_GENOME") or _default_genome()))
    frontend: str = field(default_factory=frontend_name)
    concurrency: int = field(default_factory=lambda: int(os.environ.get("DUPLEXAGENT_LIVE_CONCURRENCY", "4")))
    # session timing (real clock)
    hangover_ms: int = 2500  # quiet time after the last activity before a session is considered finished
    reply_grace_ms: int = 8000  # after a result/failure output, wait this long for the frontend to start speaking
    # after the user's final transcript, wait this long for the frontend's first reaction (a call or
    # speech) before treating the turn as ignored; DashScope was measured at 0.1-9 s (cold start)
    turn_reply_grace_ms: int = field(default_factory=lambda: int(os.environ.get("DUPLEXAGENT_TURN_REPLY_GRACE_MS", "12000")))
    max_after_audio_ms: int = 120_000  # hard cap after the wav ends (slow backend, stuck frontend)
    # a session that never got going (handshake / HTTP error before any event, or the provider's VAD
    # never closed the user turn so nothing at all was transcribed or said) is re-run this many times
    dead_session_retries: int = field(default_factory=lambda: int(os.environ.get("DUPLEXAGENT_DEAD_SESSION_RETRIES", "1")))
    # live sim, adaptive schedule: a barge-in / backchannel turn waits for the agent to be speaking
    anchor_wait_ms: int = 20_000  # ... at most this long past its scripted slot, then plays anyway
    anchor_offset_ms: int = 600  # ... and starts this long after the agent's speech onset
    backend_timeout_ms: int = 60_000

    def api_key(self) -> str:
        key = os.environ.get("DUPLEXAGENT_BACKEND_API_KEY") or os.environ.get("OPENROUTER_API_KEY")
        if key:
            return key
        if self.key_file.exists():
            return self.key_file.read_text(encoding="utf-8").strip()
        return ""

    def provider(self) -> Provider:
        return get_provider(self.frontend)

    def describe(self) -> dict[str, str]:
        """Loggable view (never includes a key)."""
        p = self.provider()
        return {
            "frontend": self.frontend,
            "frontend_model": p.model_id(),
            "frontend_url": p.endpoint(),
            "frontend_key_present": str(bool(p.api_key())),
            "backend_base_url": self.backend_base_url,
            "backend_model": self.backend_model or "(genome)",
            "key_file": str(self.key_file),
            "key_present": str(bool(self.api_key())),
            "exp_root": str(self.exp_root),
            "genome": str(self.genome),
            "concurrency": str(self.concurrency),
        }

    def all_ws(self) -> list[str]:
        """One slot per parallel session; the live runners spread scenarios over them."""
        return [f"{self.provider().endpoint()}#slot{i}" for i in range(max(1, self.concurrency))]

    def for_ws(self, url: str) -> "LiveConfig":
        return self
