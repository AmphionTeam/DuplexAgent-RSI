"""Network environment: ``DUPLEXAGENT_PROXY``.

Some services (OpenRouter's JEV and several of its models) refuse some regions, and some
(DashScope realtime audio, DeepSeek) are best reached directly. ``DUPLEXAGENT_PROXY``
names one HTTP proxy for everything else: it becomes ``HTTPS_PROXY`` / ``HTTP_PROXY``
when those are unset, and the direct hosts go into ``NO_PROXY``. httpx, urllib and the
coding-agent CLIs the harness starts all read these variables.

When the variable is unset and ``127.0.0.1:7897`` accepts a connection (a local
HTTP proxy), that proxy is used automatically. ``DUPLEXAGENT_PROXY=off`` stays direct.
"""

from __future__ import annotations

import os
import socket

DIRECT_HOSTS = ("localhost", "127.0.0.1", ".aliyuncs.com", "dashscope.aliyuncs.com", "api.deepseek.com", ".deepseek.com")
_LOCAL_PROXY = "http://127.0.0.1:7897"
_OFF = {"0", "off", "direct", "none"}


def _proxy_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), 0.2):
            return True
    except OSError:
        return False


def apply_proxy(env: dict[str, str] | None = None) -> str:
    """Apply ``DUPLEXAGENT_PROXY`` to ``env`` (default ``os.environ``). Returns the proxy in
    effect, or "". An explicit ``HTTPS_PROXY`` is never overwritten."""
    env = os.environ if env is None else env
    proxy = env.get("DUPLEXAGENT_PROXY", "").strip()
    if proxy.lower() in _OFF:
        return ""
    if not proxy and _proxy_port_open("127.0.0.1", 7897):
        proxy = _LOCAL_PROXY
        env["DUPLEXAGENT_PROXY"] = proxy
    if not proxy:
        return env.get("HTTPS_PROXY", "") or env.get("https_proxy", "")
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        if not env.get(name):
            env[name] = proxy
    have = [h.strip() for h in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",") if h.strip()]
    merged = ",".join(dict.fromkeys(have + list(DIRECT_HOSTS)))
    env["NO_PROXY"] = env["no_proxy"] = merged
    return env.get("HTTPS_PROXY", proxy)
