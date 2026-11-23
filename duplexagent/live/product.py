"""Everyday use, end to end: spoken requests into a real speech frontend, the default
genome, the real text model with its tools, and real coding agents in windows.

    duplexagent live                          the example scenarios below
    duplexagent live --scenarios FILE.jsonl   your own scenarios (one Scenario JSON per line)
    duplexagent live --only code_             scenarios whose id contains code_ (comma-separated: any of them)

The user's turns are synthesised (ElevenLabs when ``ELEVENLABS_API_KEY`` is set) and played
into the frontend in real time. Each scenario gets its own agent-window registry and
workspaces under the output directory, so runs do not touch the user's own windows.

The report is per scenario: what the user said, what the frontend called, what every
decision answered, where the work ran, what was spoken back, and how long each step took.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from duplexagent.sim.scenario import AudioSpec, Expectation, ExpectedTask, Scenario, UserTurn


def _sc(sid: str, family: str, lang: str, turns: list[tuple[int, str, str, str]], *, dynamics: list[str], tasks: int = 1, controls: list[str] | None = None) -> Scenario:
    return Scenario(
        scenario_id=sid,
        family=family,
        dynamics=dynamics,
        language=lang,
        turns=[UserTurn(t_ms=t, text=text, intent=intent, expects_handoff=True, handoff_tool=tool) for t, text, intent, tool in turns],
        expected=Expectation(path="DELEGATE", tasks=[ExpectedTask(label=f"t{i + 1}") for i in range(tasks)], controls=controls or []),
        audio=AudioSpec(persona="zh_f" if lang == "zh" else "us_m"),
        tags=["product"],
    )


# Examples only; a scenario file (--scenarios, one Scenario JSON per line) replaces them.
EXAMPLES: list[Scenario] = [
    _sc("info_weather_zh", "research", "zh", [(0, "明天上海天气怎么样？要不要带伞？", "delegate", "spawn_task")], dynamics=["single"]),
    _sc("info_calc_en", "compute", "en", [(0, "What is seventeen percent of two thousand three hundred and forty?", "delegate", "spawn_task")], dynamics=["single"]),
    _sc(
        "code_refine_zh",
        "action",
        "zh",
        [(0, "帮我用 Python 写一个命令行的猜数字小游戏。", "delegate", "spawn_task"), (9000, "对了，再加一个最多猜七次的限制，猜错的时候提示大了还是小了。", "refine", "refine_task")],
        dynamics=["refine"],
        controls=["refine"],
    ),
]


def load_scenarios(path: str | Path | None = None) -> list[Scenario]:
    """Scenarios from a JSONL file (``DUPLEXAGENT_LIVE_SCENARIOS`` when no path is given), else the examples."""
    import os

    path = path or os.environ.get("DUPLEXAGENT_LIVE_SCENARIOS", "")
    if not path:
        return list(EXAMPLES)
    return [Scenario.model_validate_json(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def product_backend(out_dir: Path):
    """A factory: per scenario, the text model with the default tools and every installed
    coding agent, with its own window registry and workspaces."""
    from duplexagent.backends import AgentBackend, OpenAICompatBackend, RoutedBackend
    from duplexagent.backends.agents.cli import agents_from_env
    from duplexagent.backends.skills import execute_tool

    from duplexagent.live.config import LiveConfig

    key_file = str(LiveConfig().key_file)

    def make(sc: Scenario) -> Any:
        llm = OpenAICompatBackend(tool_executor=execute_tool, retries=1, key_file=key_file)
        agents = agents_from_env(log_dir=out_dir / "agent")
        if not agents:
            return RoutedBackend(llm, None)
        root = out_dir / "work" / sc.scenario_id
        return RoutedBackend(llm, AgentBackend(agents, workspace_root=root / "workspaces", windows=root / "windows.json"))

    return make


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One scenario's trace as the facts a reader checks."""
    t_first = next((r["t_ms"] for r in rows if r.get("stream") == "sim" and r.get("kind") == "user_turn"), 0)
    rel = lambda t: round((t - t_first) / 1000, 1)  # noqa: E731
    out: dict[str, Any] = {"timeline": [], "decisions": [], "tasks": {}, "agent": [], "problems": []}
    for r in rows:
        s, k = r.get("stream"), r.get("kind")
        if s == "sim" and k == "user_turn":
            out["timeline"].append((rel(r["t_ms"]), "user(tts)", r.get("text", "")))
        elif s == "frontend" and k == "user_transcript" and r.get("final"):
            out["timeline"].append((rel(r["t_ms"]), "asr", r.get("text", "")))
        elif s == "frontend" and k in ("agent_transcript", "agent_text") and r.get("final"):
            out["timeline"].append((rel(r["t_ms"]), "agent said", r.get("text", "")))
        elif s == "frontend" and k == "agent_handoff":
            h = r.get("handoff") or {}
            out["timeline"].append((rel(r["t_ms"]), "tool call", f"{h.get('name')} {json.dumps(h.get('arguments'), ensure_ascii=False)[:160]}"))
        elif s == "command" and k == "handoff_result":
            p = r.get("payload") or {}
            out["timeline"].append((rel(r["t_ms"]), f"result<{r.get('origin')}>", json.dumps({x: p.get(x) for x in ("status", "spoken_answer", "window", "latest_step", "note") if p.get(x)}, ensure_ascii=False)[:220]))
        elif s == "command" and k == "inject_context":
            out["timeline"].append((rel(r["t_ms"]), f"inject<{r.get('origin')}>", str((r.get("payload") or {}).get("text") or r.get("text") or "")[:200]))
        elif s == "jev":
            out["decisions"].append({"t": rel(r["t_ms"]), "decision": r.get("decision"), "value": r.get("value"), "source": r.get("source"), "reason": r.get("reason"), "ms": r.get("latency_ms")})
        elif s == "task" and k == "accepted":
            out["tasks"].setdefault(r["task_id"], {})[f"v{r.get('version')}"] = {"t": rel(r["t_ms"]), "relation": r.get("relation"), "objective": (r.get("objective") or "")[:160]}
        elif s == "worker" and k == "request":
            out["tasks"].setdefault(r["task_id"], {}).setdefault("route", []).append(r.get("route"))
        elif s == "worker" and k == "event" and r.get("event") in ("agent.window", "agent.tool", "agent.error"):
            out["agent"].append((rel(r["t_ms"]), r.get("event", "")[6:], str(r.get("text") or "")[:120]))
        elif s == "worker" and k == "result":
            ag = r.get("agent") or {}
            out["tasks"].setdefault(r["task_id"], {})[f"result_v{r.get('version')}"] = {"t": rel(r["t_ms"]), "status": r.get("status"), "route": r.get("route"), "error": r.get("error"), "agent": ag.get("name"), "window": (ag.get("window") or {}).get("window"), "files": ag.get("files"), "agent_s": ag.get("seconds")}
        elif s == "module" and k in ("route_window", "cancel_repeat"):
            out["decisions"].append({"t": rel(r["t_ms"]), "decision": f"{r.get('module')}.{k}", "value": r.get("rule") or r.get("task_id"), "source": "rule", "reason": None, "ms": None})
        elif s == "guard":
            out["problems"].append(f"guard {k}: {json.dumps(r, ensure_ascii=False, default=str)[:200]}")
        elif s == "live" and k in ("timeout", "error"):
            out["problems"].append(f"live {k}")
    return out


def render(sid: str, info: dict[str, Any], wall_s: float, error: str) -> str:
    lines = [f"## {sid}  ({wall_s:.0f} s{', ' + error if error else ''})"]
    for t, who, text in info["timeline"]:
        lines.append(f"  {t:>6}s  {who:<16} {text}")
    for tid, t in info["tasks"].items():
        lines.append(f"  task {tid[:8]}: {json.dumps(t, ensure_ascii=False)[:600]}")
    if info["agent"]:
        lines.append("  agent steps: " + "; ".join(f"{t}s {k} {x}" for t, k, x in info["agent"][:14]))
    dec = [f"{d['decision']}={d['value']}({d['source']}{'/' + str(d['reason']) if d['reason'] not in ('kept', None) else ''}{', %sms' % int(d['ms']) if d.get('ms') else ''})" for d in info["decisions"]]
    if dec:
        lines.append("  decisions: " + ", ".join(dec))
    for p in info["problems"]:
        lines.append(f"  PROBLEM {p}")
    return "\n".join(lines)


async def run(out_dir: Path, *, only: str = "", genome: Path | None = None, scenarios: list[Scenario] | None = None, max_after_s: int = 300, log=print) -> list[dict[str, Any]]:
    from duplexagent.live.config import LiveConfig
    from duplexagent.live.scenario_runner import run_scenarios_live

    cfg = LiveConfig()
    cfg.max_after_audio_ms = max_after_s * 1000
    wanted = [w.strip() for w in only.split(",") if w.strip()] or [""]
    picked = [s for s in (scenarios if scenarios is not None else load_scenarios()) if any(w in s.scenario_id for w in wanted)]
    root = Path(__file__).resolve().parents[1] / "genomes" / "basic"
    t0 = time.monotonic()
    runs = await run_scenarios_live(picked, cfg, out_dir=out_dir, genome=genome or root, concurrency=1, backend_factory=product_backend(out_dir), log=log)
    report, rows = [f"# live product run  ({time.strftime('%Y-%m-%d %H:%M')}, {time.monotonic() - t0:.0f} s, frontend {cfg.frontend} {cfg.provider().model_id()})"], []
    for r in runs:
        info = summarize(r.trace_rows)
        report.append(render(r.scenario.scenario_id, info, r.wall_s, r.error))
        rows.append({"id": r.scenario.scenario_id, "wall_s": round(r.wall_s, 1), "error": r.error, **info})
    (out_dir / "REPORT.md").write_text("\n\n".join(report) + "\n", encoding="utf-8")
    (out_dir / "product.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    log("\n\n".join(report))
    return rows
