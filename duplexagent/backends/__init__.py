"""Worker backends.

``default_backend()`` is what a deployment gets when it configures nothing else: a
text model from the provider registry plus the first coding-agent CLI found on PATH.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from duplexagent.backends.agents import AgentBackend, CliAgent, agent_from_env
from duplexagent.backends.base import Backend, EventCallback, PartialCallback
from duplexagent.backends.mock import MockBackend, MockBackendScript
from duplexagent.backends.openai_compat import OpenAICompatBackend
from duplexagent.backends.providers import PROVIDERS, Provider, resolve_provider
from duplexagent.backends.routed import RoutedBackend


def default_backend(
    *,
    run_dir: str | Path | None = None,
    llm: Any | None = None,
    agent: CliAgent | dict[str, CliAgent] | None | str = "env",
    cwd: str | Path | None = None,
    windows: str | Path | None = None,
    **llm_kwargs: Any,
) -> RoutedBackend:
    """One text model and the coding agents behind the worker.

    ``run_dir``   where task workspaces and the agents' raw event logs go
                  (``<run_dir>/workspaces``, ``<run_dir>/agent``)
    ``agent``     a ``CliAgent``, a name -> agent mapping, None for no agent, or ``"env"``:
                  ``DUPLEXAGENT_AGENT*`` picks the default and every other installed agent
                  can be named by voice
    ``cwd``       start every new agent window in this existing directory instead of a
                  workspace per task (also ``DUPLEXAGENT_AGENT_CWD``)
    ``windows``   the agent-window registry (default ``~/.duplexagent/agent_windows.json``)
    """
    import os

    from duplexagent.backends.agents.cli import agents_from_env
    from duplexagent.backends.agents.windows import default_windows_path

    root = Path(run_dir) if run_dir else Path("runs")
    if agent == "env":
        agent = agents_from_env(log_dir=root / "agent") or None
    cwd = cwd or os.environ.get("DUPLEXAGENT_AGENT_CWD", "").strip() or None
    wrapped = AgentBackend(agent, workspace_root=root / "workspaces", cwd=cwd, windows=windows or default_windows_path()) if agent else None
    return RoutedBackend(llm or OpenAICompatBackend(**llm_kwargs), wrapped)


__all__ = [
    "PROVIDERS",
    "AgentBackend",
    "Backend",
    "CliAgent",
    "EventCallback",
    "MockBackend",
    "MockBackendScript",
    "OpenAICompatBackend",
    "PartialCallback",
    "Provider",
    "RoutedBackend",
    "agent_from_env",
    "default_backend",
    "resolve_provider",
]
