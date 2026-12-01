"""The front-desk voice: a realtime speech model in front of the text model and agent windows.

It runs the Qwen realtime demo (desktop pet or browser page) with the ``qwen_realtime`` genome:
questions, lookups and sums stay on the text model, and software work goes to a coding
agent, each task in a numbered window the user can address by voice.

    duplexagent voice [--port 8792] [--surface pet|ui]
    python -m duplexagent.integrations.dsh_voice ...

The DeepSeek Harness plugin (``integrations/dsh-voice``) starts this process inside DSH and
passes its bridge address and token in the environment; the agent is then DSH itself
(``dsh-app``) and every window is a DSH conversation. Started on its own, the agent is
``DUPLEXAGENT_AGENT`` (default: the first coding-agent CLI installed, e.g. Cursor CLI or Codex),
or DSH when its plugin is running.

Settings are read from ``~/.duplexagent/dsh-voice.env`` and then the repo's ``.env``
(``DASHSCOPE_API_KEY`` / ``DUPLEXAGENT_QWEN_KEY_FILE``, ``OPENROUTER_API_KEY`` /
``DUPLEXAGENT_KEY_FILE``, ``DUPLEX_DSH_CWD``, ``DUPLEXAGENT_PROXY``, ...).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOME = Path("~/.duplexagent").expanduser()
SETTINGS = HOME / "dsh-voice.env"


def _dsh_running() -> bool:
    """The DSH plugin started this process, or its bridge answers on localhost."""
    if os.environ.get("DUPLEX_DSH_TOKEN"):
        return True
    from duplexagent.backends.agents.dsh_app import bridge_config

    url, _ = bridge_config()
    if not url:
        return False
    import httpx

    try:
        return httpx.get(f"{url}/health", timeout=0.5, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


def main(argv: list[str] | None = None) -> None:
    from duplexagent.cli import load_dotenv

    ap = argparse.ArgumentParser(prog="duplexagent voice", description="The front-desk voice: realtime speech in front of a text model and coding-agent windows")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DUPLEXAGENT_QDEMO_PORT", "8792")))
    ap.add_argument("--surface", choices=("pet", "ui"), default="pet" if sys.platform == "darwin" else "ui", help="pet: macOS floating window; ui: browser page")
    a = ap.parse_args(argv)
    load_dotenv(SETTINGS)
    load_dotenv(REPO / ".env")
    if not os.environ.get("DUPLEXAGENT_AGENT") and _dsh_running():
        os.environ["DUPLEXAGENT_AGENT"] = "dsh-app"
    data = HOME / "dsh-voice"
    os.environ.setdefault("DUPLEXAGENT_QDEMO_TRACES", str(data / "traces"))
    os.environ.setdefault("DUPLEXAGENT_QDEMO_WORKSPACE", str(data / "workspaces"))
    from duplexagent.demo_qwen import server

    # localhost only: this process can drive DSH, so it must not be reachable from the network
    sys.argv = [sys.argv[0], "--surface", a.surface, "--port", str(a.port), "--host", "127.0.0.1"]
    server.main()


if __name__ == "__main__":
    main()
