"""Recorded DeepSeek Harness / Cursor CLI streams, and agent windows."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from duplexagent.backends.agents import AgentBackend, CliAgent, CliProfile, normalise
from duplexagent.backends.agents.cli import PROFILES, agents_from_env
from duplexagent.backends.agents.windows import WindowRegistry, _decode_dsh_dir
from duplexagent.harness.base import WorkerRequest

FIX = Path(__file__).parent / "fixtures" / "agents"


def events_of(name: str) -> list[tuple[str, str]]:
    out = []
    for line in (FIX / name).read_text().splitlines():
        for ev in normalise(json.loads(line)):
            out.append((ev.kind, ev.text))
    return out


def test_dsh_recorded_run():
    evs = events_of("dsh_run.jsonl")
    assert evs[0] == ("session", "session-7154ef9b-6daf-454e-b7e8-17cbdda8eeaa")
    assert ("tool", "writing hello.py") in evs and ("tool", "running python3 hello.py") in evs
    assert evs[-1][0] == "result" and evs[-1][1].startswith("SPOKEN: Created hello.py")
    assert not any(k == "error" for k, _ in evs)


def test_dsh_recorded_resume_keeps_the_session():
    evs = events_of("dsh_resume.jsonl")
    assert evs[0] == ("session", "session-7154ef9b-6daf-454e-b7e8-17cbdda8eeaa")
    assert "hello world" in evs[-1][1]


def test_dsh_turn_failure_is_an_error():
    assert [e.kind for e in normalise({"type": "status", "phase": "turn_end", "reason": {"kind": "aborted"}})] == ["error"]
    assert normalise({"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}}) == []


def test_cursor_recorded_stream():
    evs = events_of("cursor_stream.jsonl")
    assert evs[0] == ("session", "279b51b0-73fb-403b-b24b-a2935f2d7b0f")
    assert ("tool", "editing hello.py") in evs  # editToolCall, reported once (started)
    assert sum(1 for k, _ in evs if k == "tool") == 1
    assert evs[-1][0] == "result" and "SPOKEN: Created hello.py" in evs[-1][1]


def test_cursor_and_dsh_argv():
    cur = CliAgent(PROFILES["cursor"], binary="/bin/echo", model="grok-4.7-medium-fast")
    task = __import__("duplexagent.backends.agents.base", fromlist=["AgentTask"]).AgentTask("t", 2, "P", workspace=Path("/w"), resume="CID")
    argv = cur.build_argv(task, resume=True)
    assert argv[1:4] == ["-p", "--output-format", "stream-json"] and "--trust" in argv and "--force" in argv
    assert argv[argv.index("--resume") + 1] == "CID" and argv[argv.index("--workspace") + 1] == "/w" and argv[-1] == "P"
    dsh = CliAgent(PROFILES["dsh"], binary="/bin/echo").build_argv(task, resume=True)
    assert dsh[1:] == ["--profile", "headless", "--json", "--session-id", "CID", "P"]


def replay_agent(name: str, fixture: str) -> CliAgent:
    """A CLI that prints a recorded stream: the real event shapes through the real runner."""
    script = f"import sys; sys.stdout.write(open({str(FIX / fixture)!r}).read())"
    return CliAgent(CliProfile(name=name, bins=(), argv=("-c", script, "{prompt}"), resume_argv=("-c", script, "{session}", "{prompt}")), binary=sys.executable)


def req(task_id="t1", version=1, objective="make hello.py", **agent):
    return WorkerRequest(task_id=task_id, version=version, route="agent", objective=objective, agent=agent, messages=[{"role": "system", "content": "B"}, {"role": "user", "content": f"Task: {objective}"}], timeout_ms=20_000)


async def test_windows_route_new_named_and_continued_tasks(tmp_path):
    reg = tmp_path / "windows.json"
    backend = AgentBackend({"dsh": replay_agent("dsh", "dsh_run.jsonl"), "cursor": replay_agent("cursor", "cursor_stream.jsonl")}, workspace_root=tmp_path / "ws", windows=reg)
    a = await backend.run(req("t1", objective="write a snake game"))
    assert a["agent"]["window"]["window"] == "window 1" and a["agent"]["name"] == "dsh"
    assert json.loads(a["content"])["spoken_answer"].startswith("Created hello.py")
    b = await backend.run(req("t2", objective="build a todo page", agent="cursor"))
    assert b["agent"]["name"] == "cursor" and b["agent"]["window"]["n"] == 2 and not b["agent"]["resumed"]
    # by number, by words of its title, by agent name: each resumes that window's session
    c = await backend.run(req("t3", objective="add a score", window="窗口1"))
    assert c["agent"]["window"]["n"] == 1 and c["agent"]["resumed"] and c["agent"]["session"].startswith("session-7154")
    d = await backend.run(req("t4", objective="dark mode", window="the todo page one"))
    assert d["agent"]["window"]["n"] == 2 and d["agent"]["resumed"]
    e = await backend.run(req("t5", objective="more", window="cursor"))
    assert e["agent"]["window"]["n"] == 2
    f = await backend.run(req("t6", objective="and tests", **{"continue": True}))
    assert f["agent"]["window"]["n"] == 2  # the newest window
    g = await backend.run(req("t7", objective="a new thing", window="new"))
    assert g["agent"]["window"]["n"] == 3
    # a refine stays in its task's window whatever else is newer
    h = await backend.run(req("t1", version=2, objective="green snake"))
    assert h["agent"]["window"]["n"] == 1
    # the registry outlives the backend
    again = WindowRegistry(reg)
    assert [w.n for w in again.windows] == [1, 2, 3] and again.get(1).session.startswith("session-7154")
    assert again.for_task("t4").n == 2 and len(again.get(1).turns) == 3
    assert again.find("nothing like it") is None


async def test_window_of_an_agent_that_is_not_installed(tmp_path):
    reg = WindowRegistry(tmp_path / "w.json")
    reg.attach(agent="codex", session="X", workspace=tmp_path, name="old one")
    backend = AgentBackend(replay_agent("dsh", "dsh_run.jsonl"), workspace_root=tmp_path / "ws", windows=reg)
    raw = await backend.run(req(window="old one"))
    assert raw["error"] == "agent_not_available:codex"


async def test_a_network_failure_before_any_step_is_retried_once(tmp_path):
    count = tmp_path / "runs"
    script = (
        "import sys, pathlib; p = pathlib.Path(%r); n = int(p.read_text()) if p.exists() else 0; p.write_text(str(n + 1))\n"
        "if n == 0: sys.stderr.write('Error: [unavailable] read ETIMEDOUT\\n'); sys.exit(1)\n"
        "sys.stdout.write(open(%r).read())" % (str(count), str(FIX / "dsh_run.jsonl"))
    )
    flaky = CliAgent(CliProfile(name="dsh", bins=(), argv=("-c", script, "{prompt}"), resume_argv=("-c", script, "{session}", "{prompt}")), binary=sys.executable)
    events = []

    async def on_event(kind, **kw):
        events.append(kind)

    raw = await AgentBackend(flaky, workspace_root=tmp_path / "ws", windows=tmp_path / "w.json").run(req(), on_event=on_event)
    assert "error" not in raw and count.read_text() == "2" and "agent.retry" in events


def test_find_by_chinese_title_and_attach(tmp_path):
    reg = WindowRegistry(tmp_path / "w.json")
    reg.open(agent="dsh", workspace=tmp_path, title="写一个贪吃蛇游戏")
    reg.open(agent="dsh", workspace=tmp_path, title="整理会议纪要")
    assert reg.find("贪吃蛇那个").n == 1 and reg.find("第二个窗口").n == 2 and reg.find("2").n == 2
    w = reg.attach(agent="dsh", session="session-abc", workspace=tmp_path, name="作业")
    assert reg.find("作业") is w and reg.attach(agent="dsh", session="session-abc", workspace=tmp_path) is w
    assert w.origin == "dsh-attached" and [v["window"] for v in reg.list()][0] == "作业"


def test_decode_dsh_session_dir(tmp_path, monkeypatch):
    (tmp_path / "my-proj" / "sub").mkdir(parents=True)
    enc = "--" + str(tmp_path / "my-proj" / "sub").strip("/").replace("/", "-") + "--"
    assert _decode_dsh_dir(enc) == str(tmp_path / "my-proj" / "sub")
    assert _decode_dsh_dir("--no-such-place-here--") is None


# --------------------------------------------------------------------------- #
# by voice, through the whole harness
# --------------------------------------------------------------------------- #
FAKE = str(Path(__file__).parent / "fixtures" / "fake_agent.py")


def fake_backend(tmp_path, slow_s=30):
    import os

    from duplexagent.backends import RoutedBackend
    from duplexagent.backends.mock import MockBackend

    os.environ["FAKE_AGENT_SLOW_S"] = str(slow_s)
    profile = CliProfile(name="fake", bins=(sys.executable,), argv=(FAKE, "-p", "{prompt}"), resume_argv=(FAKE, "-p", "{prompt}", "--resume", "{session}"))
    agent = AgentBackend(CliAgent(profile, binary=sys.executable), workspace_root=tmp_path / "ws", progress_every_s=0, windows=tmp_path / "windows.json")
    return RoutedBackend(MockBackend(None, []), agent), agent


async def run_until(rig, cond, steps=300):
    import asyncio

    for _ in range(steps):
        await asyncio.sleep(0.02)
        await rig.advance(100)
        if cond():
            return True
    return False


def calls_in(ws: Path) -> list[dict]:
    return [json.loads(x) for x in (ws / "calls.log").read_text().splitlines()]


async def test_voice_adds_to_a_busy_window_then_stops_it(rig_factory, tmp_path):
    backend, agent = fake_backend(tmp_path)
    rig = await rig_factory(answers={"route": "agent"}, backend=backend)
    await rig.say("build a slow snake game")
    await rig.call("spawn_task", objective="build a slow snake game")
    first = rig.ledger.latest()
    assert await run_until(rig, lambda: agent.windows.get(1) is not None and agent.windows.get(1).session)
    # "tell window 1 to make it green" while it works: joins that task as a refine,
    # the running step is stopped and the same session continues with both instructions
    await rig.say("tell window 1 to make the snake green")
    await rig.call("spawn_task", objective="make the snake green", window="window 1")
    rec = rig.ledger.latest()
    assert rec.task_id == first.task_id and rec.version == 2 and "window_busy_joined" in rec.spec.repairs
    assert await run_until(rig, lambda: rec.status == "delivered")
    ws = Path(agent.windows.get(1).workspace)
    calls = calls_in(ws)
    assert len(calls) == 2 and calls[1]["resume"] == calls[0]["resume"] or calls[1]["resume"].startswith("sess-")
    assert "make the snake green" in calls[1]["prompt"] and "stopped" in calls[1]["prompt"]
    assert delivered_window(rig) == "window 1"
    # a second, slow job in the same window, stopped by naming the window
    await rig.say("in window 1, add a slow level editor")
    await rig.call("spawn_task", objective="add a slow level editor", window="window 1")
    third = rig.ledger.latest()
    assert third.task_id != first.task_id and await run_until(rig, lambda: agent.windows.get(1).state == "running")
    await rig.say("stop window 1")
    await rig.call("cancel_task", window="1")
    assert rig.ledger.get(third.task_id).status == "cancelled"
    assert "cancel_by_window" in rig.rows("module", "decision")[-1]["repairs"]
    # which windows are there?
    await rig.say("which agent windows do I have")
    await rig.call("task_status", list_windows=True)
    reply = rig.sent("handoff_result", origin="hold")[-1].payload
    assert reply["status"] == "windows" and reply["windows"][0]["window"] == "window 1"


def delivered_window(rig):
    out = rig.sent(origin="deliver")
    return out[-1].payload.get("window") if out else None


async def test_unnamed_follow_up_continues_the_window(rig_factory, tmp_path):
    backend, agent = fake_backend(tmp_path)
    rig = await rig_factory(answers={"route": "agent"}, backend=backend)
    await rig.say("write a snake game")
    await rig.call("spawn_task", objective="write a snake game")
    assert await run_until(rig, lambda: rig.ledger.latest().status == "delivered")
    # nothing runs now; "add a pause button" continues window 1 (fallback rule: "add a ")
    await rig.say("now add a pause button")
    await rig.call("spawn_task", objective="add a pause button")
    second = rig.ledger.latest()
    assert await run_until(rig, lambda: second.status == "delivered")
    assert len(agent.windows.windows) == 1
    calls = calls_in(Path(agent.windows.get(1).workspace))
    assert calls[1]["resume"] and "continues your earlier work" in calls[1]["prompt"]
    row = rig.decisions("worker.window")[-1]
    assert row["value"] == "continue" and row["source"] == "fallback"
    # a refine after the work has finished stays on that task, so the earlier requirements survive
    await rig.say("再加一个截止日期，按年月日写")
    await rig.call("refine_task", objective="再加一个截止日期，按年月日写")
    fourth = rig.ledger.latest()
    assert fourth.task_id == second.task_id and fourth.version == second.version + 1
    assert await run_until(rig, lambda: fourth.status == "delivered")
    assert "Earlier request, now corrected:" in calls_in(Path(agent.windows.get(1).workspace))[-1]["prompt"]
    assert len(agent.windows.windows) == 1
    # status of a window that is idle reports what it last did
    await rig.call("task_status", window="window 1")
    reply = rig.sent("handoff_result", origin="hold")[-1].payload
    assert reply.get("spoken_answer") or reply.get("window")
    # a named new window
    await rig.say("start a new project: a todo app")
    await rig.call("spawn_task", objective="start a new project: a todo app")
    third = rig.ledger.latest()
    assert await run_until(rig, lambda: third.status == "delivered")
    assert len(agent.windows.windows) == 2


def test_agents_from_env_names_each_installed_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    for b in ("dsh", "cursor-agent"):
        p = tmp_path / b
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
    env = {"DUPLEXAGENT_AGENT": "dsh", "DUPLEXAGENT_AGENT_MODEL_CURSOR": "grok-4.7-medium-fast", "PATH": str(tmp_path), "DUPLEX_DSH_BRIDGE_FILE": str(tmp_path / "none.json")}
    agents = agents_from_env(env)
    assert list(agents)[:2] == ["dsh", "cursor"] and agents["cursor"].model == "grok-4.7-medium-fast" and "dsh-app" not in agents
    assert list(agents_from_env({**env, "DUPLEXAGENT_AGENTS": "dsh"})) == ["dsh"]
    assert agents_from_env({"DUPLEXAGENT_AGENT": "off"}) == {}
    # the DSH desktop plugin is up: it can be named, and DUPLEXAGENT_AGENT=dsh-app makes it the default
    bridge = {**env, "DUPLEX_DSH_BRIDGE": "http://127.0.0.1:1", "DUPLEX_DSH_TOKEN": "t"}
    assert "dsh-app" in agents_from_env(bridge) and list(agents_from_env(bridge))[0] == "dsh"
    assert list(agents_from_env({**bridge, "DUPLEXAGENT_AGENT": "dsh-app"}))[0] == "dsh-app"


def fake_dsh_bridge(log: list):
    """The plugin's bridge as the agent sees it: one Session, a tool step, a final message."""
    import httpx

    state = {"polls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        body = json.loads(request.content) if request.content else {}
        log.append((request.method, request.url.path, body or dict(request.url.params)))
        if request.url.path == "/run":
            if body.get("mode") == "steer":
                return httpx.Response(200, json={"ok": True, "sessionId": body["sessionId"], "steered": True})
            return httpx.Response(200, json={"ok": True, "sessionId": body.get("sessionId") or "S1", "requestId": body["requestId"]})
        if request.url.path == "/cancel":
            return httpx.Response(200, json={"ok": True})
        state["polls"] += 1
        if state["polls"] == 1:
            return httpx.Response(200, json={"ok": True, "cursor": 2, "done": False, "events": [{"type": "tool", "name": "write", "arguments": {"path": "/w/snake.py"}}, {"type": "text", "text": "working"}]})
        return httpx.Response(200, json={"ok": True, "cursor": 3, "done": True, "events": [], "result": {"reason": "completed", "text": "Done.\nSPOKEN: 贪吃蛇写好了。"}})

    return handler


async def test_dsh_desktop_conversation_is_a_window(tmp_path, monkeypatch):
    import httpx

    from duplexagent.backends.agents import dsh_app

    log: list = []
    real = httpx.AsyncClient
    monkeypatch.setattr(dsh_app.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake_dsh_bridge(log)), **{k: v for k, v in kw.items() if k != "trust_env"}))
    agent = dsh_app.DshAppAgent(url="http://127.0.0.1:8791", token="tok")
    backend = AgentBackend(agent, workspace_root=tmp_path / "ws", windows=tmp_path / "w.json")
    events = []

    async def on_event(kind, **kw):
        events.append((kind, kw.get("text")))

    raw = await backend.run(req("t1", objective="写一个贪吃蛇"), on_event=on_event)
    assert json.loads(raw["content"])["spoken_answer"] == "贪吃蛇写好了。"
    assert raw["agent"]["session"] == "S1" and ("agent.tool", "writing snake.py") in events
    # the next task in that window prompts the same DSH conversation
    again = await backend.run(req("t2", objective="加个计分", window="1"))
    assert again["agent"]["resumed"] and [b for m, p, b in log if p == "/run"][-1]["sessionId"] == "S1"
    # nothing runs: a steer is declined, so the harness falls back to cancel-and-resume
    assert await agent.steer("t2", "改成绿色") is False
    agent._running["t9"] = "S1"
    assert await agent.steer("t9", "改成绿色") is True and log[-1][2]["mode"] == "steer"


def test_a_bridge_file_left_by_a_crashed_dsh_is_ignored(tmp_path):
    from duplexagent.backends.agents.dsh_app import bridge_config

    f = tmp_path / "bridge.json"
    f.write_text(json.dumps({"url": "http://127.0.0.1:8791", "token": "t", "pid": os.getpid()}))
    assert bridge_config({"DUPLEX_DSH_BRIDGE_FILE": str(f)}) == ("http://127.0.0.1:8791", "t")
    f.write_text(json.dumps({"url": "http://127.0.0.1:8791", "token": "t", "pid": 2**22 + 12345}))
    assert bridge_config({"DUPLEX_DSH_BRIDGE_FILE": str(f)}) == ("", "")


def test_an_installed_agent_is_routed_to_by_its_name_not_a_fixed_list():
    from duplexagent.harness.worker import _AGENT_CUES, _agent_name_cues

    assert not any(n in _AGENT_CUES for n in ("cursor", "codex", "dsh"))
    assert _agent_name_cues(["dsh-app", "cursor", "claude-code"]) == ["dsh-app", "dsh", "cursor", "claude-code", "claude"]
