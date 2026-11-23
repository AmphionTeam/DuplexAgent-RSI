"""Coding agents the worker can hand software work to."""

from duplexagent.backends.agents.base import AgentBackend, AgentEvent, AgentResult, AgentTask, CodingAgent, spoken_from
from duplexagent.backends.agents.cli import ACCESS_MODES, PROFILES, CliAgent, CliProfile, agent_from_env, custom_profile, describe_tool, installed, normalise

__all__ = [
    "ACCESS_MODES",
    "PROFILES",
    "AgentBackend",
    "AgentEvent",
    "AgentResult",
    "AgentTask",
    "CliAgent",
    "CliProfile",
    "CodingAgent",
    "agent_from_env",
    "custom_profile",
    "describe_tool",
    "installed",
    "normalise",
    "spoken_from",
]
