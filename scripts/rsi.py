"""One RSI round on the live frontend and the real worker.

A thin wrapper around ``duplexagent rsi round --level live``. User speech is rendered with
ElevenLabs when ``ELEVENLABS_API_KEY`` is set, else OpenRouter ``x-ai/grok-voice-tts-1.0``
(``DUPLEXAGENT_TTS`` picks one), and played into the speech API selected by
``DUPLEXAGENT_FRONTEND`` (qwen, openai, stepfun, gemini); the worker calls the configured
text model. A new archive starts from the basic genome (``DUPLEXAGENT_RSI_GENOME`` = a
genome directory or ``qwen`` to start elsewhere). A candidate is installed only when
both gates pass. This costs money: every scenario is a real speech session.

    python scripts/rsi.py                      # one round, heuristic editor
    python scripts/rsi.py --editor codex       # a coding agent writes the patch

``DUPLEXAGENT_RSI_POOL`` is how many conversations a round runs (default 1).

For a round that needs no keys:  duplexagent rsi round --archive runs/rsi/sim
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DUPLEXAGENT_LIVE_CONCURRENCY", "1")

from duplexagent.cli import load_dotenv, main  # noqa: E402
from duplexagent.live.config import LiveConfig  # noqa: E402


def run() -> int:
    load_dotenv(ROOT / ".env")
    cfg = LiveConfig()
    prov = cfg.provider()
    if not prov.api_key():
        raise SystemExit(f"{prov.label} needs {' or '.join(prov.key_env)} or secrets/{prov.key_file}")
    if not cfg.api_key():
        raise SystemExit(f"worker needs DUPLEXAGENT_BACKEND_API_KEY or OPENROUTER_API_KEY or {cfg.key_file}")
    archive = ROOT / "runs" / "rsi" / "archive"
    pool = os.environ.get("DUPLEXAGENT_RSI_POOL", "1")
    if not (archive / "genomes").is_dir():
        main(["rsi", "init", "--archive", str(archive), "--genome", os.environ.get("DUPLEXAGENT_RSI_GENOME", "basic")])
    return main(["rsi", "round", "--archive", str(archive), "--level", "live", "--candidates", "1", "--pool-size", pool, "--protect-size", str(min(2, int(pool))), *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(run())
