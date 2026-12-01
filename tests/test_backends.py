"""Backends: provider registry, the coding-agent port against a fake CLI, routing."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from duplexagent.backends import OpenAICompatBackend, RoutedBackend, resolve_provider
from duplexagent.backends.agents import PROFILES, AgentBackend, AgentTask, CliAgent, CliProfile, agent_from_env, custom_profile, describe_tool, normalise, spoken_from
from duplexagent.harness.base import WorkerRequest

FAKE = str(Path(__file__).parent / "fixtures" / "fake_agent.py")


def fake_profile(*extra: str) -> CliProfile:
    return CliProfile(
        name="fake",
        bins=(sys.executable,),
        argv=(FAKE, "-p", "{prompt}", "{model_args}", "{extra}"),
        resume_argv=(FAKE, "-p", "{prompt}", "--resume", "{session}", "{model_args}", "{extra}"),
        model_args=("--model", "{model}"),
    )


def fake_agent(*extra: str, **kw) -> CliAgent:
    return CliAgent(fake_profile(), binary=sys.executable, extra_args=extra, **kw)


def agent_request(task_id="t1", version=1, objective="write a snake game", timeout_ms=20_000) -> WorkerRequest:
    return WorkerRequest(task_id=task_id, version=version, objective=objective, route="agent", timeout_ms=timeout_ms, messages=[{"role": "system", "content": "BRIEF"}, {"role": "user", "content": f"Task: {objective}"}])


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #
def test_provider_defaults_to_openrouter():
    r = resolve_provider(env={"OPENROUTER_API_KEY": "k"})
    assert r.provider.name == "openrouter" and r.api_key == "k" and r.usable


def test_provider_named_uses_its_own_key_and_url():
    r = resolve_provider(env={"DUPLEXAGENT_BACKEND_PROVIDER": "dashscope", "DASHSCOPE_API_KEY": "d", "OPENROUTER_API_KEY": "o", "DUPLEXAGENT_BACKEND_MODEL": "qwen-x"})
    assert r.base_url.startswith("https://dashscope.aliyuncs.com") and r.api_key == "d" and r.model == "qwen-x"


def test_provider_explicit_key_and_url_win():
    r = resolve_provider(env={"DUPLEXAGENT_BACKEND_BASE_URL": "http://h:1/v1/", "DUPLEXAGENT_BACKEND_API_KEY": "x", "OPENAI_API_KEY": "o"})
    assert r.provider.name == "custom" and r.base_url == "http://h:1/v1" and r.api_key == "x"


def test_local_provider_needs_no_key():
    r = resolve_provider("ollama", env={})
    assert r.usable and r.problem() == ""


def test_missing_key_is_named():
    r = resolve_provider("deepseek", env={})
    assert not r.usable and "DEEPSEEK_API_KEY" in r.problem()


def test_unknown_provider_is_an_error():
    with pytest.raises(ValueError):
        resolve_provider("nope", env={})


async def test_llm_backend_reports_missing_key_and_model(monkeypatch):
    for k in ("DUPLEXAGENT_BACKEND_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "DUPLEXAGENT_BACKEND_BASE_URL", "DUPLEXAGENT_BACKEND_PROVIDER", "DUPLEXAGENT_BACKEND_MODEL"):
        monkeypatch.delenv(k, raising=False)
    out = await OpenAICompatBackend().run(WorkerRequest(messages=[{"role": "user", "content": "hi"}]))
    assert out["error"] == "no_backend_api_key: set DUPLEXAGENT_BACKEND_API_KEY or OPENROUTER_API_KEY"
    out = await OpenAICompatBackend(provider="ollama").run(WorkerRequest(messages=[{"role": "user", "content": "hi"}]))
    assert out["error"].startswith("no_backend_model")
    assert "api_key" not in json.dumps(OpenAICompatBackend(api_key="secret-value").describe())
    assert "secret-value" not in json.dumps(OpenAICompatBackend(api_key="secret-value").describe())


# --------------------------------------------------------------------------- #
# event normalisation
# --------------------------------------------------------------------------- #
def kinds(obj):
    return [(e.kind, e.text) for e in normalise(obj)]


def test_normalise_codex():
    assert kinds({"type": "thread.started", "thread_id": "T"}) == [("session", "T")]
    assert kinds({"type": "item.started", "item": {"type": "command_execution", "command": "bash -lc ls"}}) == [("tool", "running bash -lc ls")]
    assert kinds({"type": "item.completed", "item": {"type": "command_execution", "command": "bash -lc ls"}}) == []
    assert kinds({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}) == [("message", "done")]
    assert kinds({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a/b.py"}]}}) == [("tool", "editing b.py")]
    assert kinds({"type": "turn.failed", "error": {"message": "quota"}}) == [("error", "quota")]


def test_normalise_claude_style():
    assert kinds({"type": "system", "subtype": "init", "session_id": "S"}) == [("session", "S")]
    evs = normalise({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}, {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}]}})
    assert [(e.kind, e.text) for e in evs] == [("message", "ok"), ("tool", "running pytest -q")]
    assert kinds({"type": "result", "subtype": "success", "result": "fin", "session_id": "S"}) == [("session", "S"), ("result", "fin")]
    assert kinds({"type": "result", "subtype": "error_max_turns", "is_error": True})[-1][0] == "error"


def test_normalise_cursor_gemini_opencode():
    assert kinds({"type": "tool_call", "subtype": "started", "tool_call": {"writeToolCall": {"args": {"path": "x/app.js"}}}}) == [("tool", "writing app.js")]
    assert kinds({"type": "tool_call", "subtype": "completed", "tool_call": {"writeToolCall": {"args": {"path": "x/app.js"}}}}) == []
    assert kinds({"type": "message", "role": "assistant", "content": "hel", "delta": True}) == [("message", "hel")]
    assert kinds({"type": "message", "role": "user", "content": "hi"}) == []
    assert kinds({"type": "tool_use", "tool_name": "read_file", "parameters": {"path": "a.md"}}) == [("tool", "reading a.md")]
    assert kinds({"type": "text", "sessionID": "O", "part": {"text": "hey"}}) == [("session", "O"), ("message", "hey")]
    assert kinds({"type": "tool_use", "sessionID": "O", "part": {"tool": "bash", "state": {"input": {"command": "ls"}}}}) == [("session", "O"), ("tool", "running ls")]


def test_normalise_unknown_shape_is_ignored():
    assert normalise({"type": "something.new", "x": 1}) == []
    assert normalise({}) == []


def test_describe_tool_never_leaks_long_commands():
    assert len(describe_tool("Bash", {"command": "x" * 500})) < 90


def test_spoken_line_and_fallback():
    assert spoken_from("Did things.\n\nSPOKEN: It is ready. Say start.") == "It is ready. Say start."
    assert spoken_from("first para\n\n**Done**: wrote `a.py`") == "Done: wrote a.py"
    assert spoken_from("") == ""


# --------------------------------------------------------------------------- #
# profiles
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", sorted(PROFILES))
def test_profile_argv_places_prompt_once_and_no_placeholder_leaks(name):
    agent = CliAgent(PROFILES[name], binary="/bin/echo", model="m1", access="workspace")
    task = AgentTask(task_id="t", version=1, prompt="PROMPT", system="SYS", workspace=Path("/tmp/ws"))
    for resume in (False, bool(PROFILES[name].resume_argv)):
        argv = agent.build_argv(AgentTask(**{**task.__dict__, "resume": "SID" if resume else ""}), resume=resume)
        joined = " ".join(argv)
        assert sum("PROMPT" in a for a in argv) == 1
        assert "{" not in joined.replace("SYS", "")
        assert ("m1" in argv) == bool(PROFILES[name].model_args)
        assert "SYS" in joined  # the brief reaches the agent, inline or as a system flag
        if resume:
            assert "SID" in argv


def test_access_modes_change_argv_and_are_validated():
    ro = CliAgent(PROFILES["codex"], binary="/bin/echo", access="read-only").build_argv(AgentTask("t", 1, "p"), resume=False)
    full = CliAgent(PROFILES["codex"], binary="/bin/echo", access="full").build_argv(AgentTask("t", 1, "p"), resume=False)
    assert "read-only" in ro and "danger-full-access" in full and "danger-full-access" not in ro
    with pytest.raises(ValueError):
        CliAgent(PROFILES["codex"], access="yolo")


def test_custom_profile_and_env_selection(tmp_path):
    profile, binary = custom_profile("mytool --json")
    assert binary == "mytool" and profile.argv == ("--json", "{prompt}")
    assert agent_from_env({"DUPLEXAGENT_AGENT": "off"}) is None
    a = agent_from_env({"DUPLEXAGENT_AGENT": "custom", "DUPLEXAGENT_AGENT_CMD": f"{sys.executable} {FAKE} -p {{prompt}}", "DUPLEXAGENT_AGENT_ACCESS": "read-only"})
    assert a is not None and a.available and a.access == "read-only"
    with pytest.raises(ValueError):
        agent_from_env({"DUPLEXAGENT_AGENT": "nope"})
    missing = agent_from_env({"DUPLEXAGENT_AGENT": "codex", "DUPLEXAGENT_AGENT_BIN": str(tmp_path / "absent")})
    assert missing is not None and not missing.available


# --------------------------------------------------------------------------- #
# running the fake CLI
# --------------------------------------------------------------------------- #
async def test_agent_run_events_files_and_spoken(tmp_path):
    backend = AgentBackend(fake_agent(log_dir=tmp_path / "logs"), workspace_root=tmp_path / "ws", progress_every_s=0)
    partials, events = [], []

    async def on_partial(text):
        partials.append(text)

    async def on_event(kind, **data):
        events.append((kind, data))

    raw = await backend.run(agent_request(), on_partial=on_partial, on_event=on_event)
    body = json.loads(raw["content"])
    assert body["spoken_answer"] == "The snake game is ready, pass 1. Say start to play."
    assert (tmp_path / "ws" / "t1" / "snake.py").exists()
    assert raw["agent"]["files"] == ["calls.log", "snake.py"] and raw["agent"]["session"].startswith("sess-")
    assert partials == ["writing snake.py"]
    assert [k for k, _ in events] == ["agent.window", "agent.session", "agent.message", "agent.tool", "agent.result"]
    assert raw["tool_calls"][0]["name"] == "Write"
    log = (tmp_path / "logs" / "t1.v1.jsonl").read_text()
    assert "not json at all" in log and json.loads(log.splitlines()[0])["cwd"].endswith("t1")
    call = json.loads((tmp_path / "ws" / "t1" / "calls.log").read_text().splitlines()[0])
    assert call["prompt"].startswith("BRIEF") and "Task: write a snake game" in call["prompt"]


async def test_refine_resumes_same_session_and_workspace(tmp_path):
    backend = AgentBackend(fake_agent(), workspace_root=tmp_path / "ws")
    first = await backend.run(agent_request(version=1))
    second = await backend.run(agent_request(version=2, objective="make the snake green"))
    assert second["agent"]["resumed"] and second["agent"]["session"] == first["agent"]["session"]
    assert "pass 2" in json.loads(second["content"])["spoken_answer"]
    calls = [json.loads(x) for x in (tmp_path / "ws" / "t1" / "calls.log").read_text().splitlines()]
    assert calls[1]["resume"] == first["agent"]["session"]
    other = await backend.run(agent_request(task_id="t2"))
    assert not other["agent"]["resumed"] and (tmp_path / "ws" / "t2" / "snake.py").exists()


async def test_refused_resume_falls_back_to_fresh_session(tmp_path):
    backend = AgentBackend(fake_agent("--refuse-resume"), workspace_root=tmp_path / "ws")
    await backend.run(agent_request(version=1))
    events = []

    async def on_event(kind, **data):
        events.append((kind, data.get("status")))

    second = await backend.run(agent_request(version=2), on_event=on_event)
    assert "error" not in second and "pass 2" in json.loads(second["content"])["spoken_answer"]
    assert ("agent.error", "resume_fallback") in events


async def test_codex_dialect_end_to_end(tmp_path):
    backend = AgentBackend(fake_agent(env={"FAKE_AGENT_DIALECT": "codex"}), workspace_root=tmp_path / "ws")
    raw = await backend.run(agent_request())
    assert json.loads(raw["content"])["spoken_answer"].startswith("The snake game is ready")
    assert [t["name"] for t in raw["tool_calls"]] == ["command", "file_change"]


async def test_agent_failure_is_reported_with_stderr(tmp_path):
    raw = await AgentBackend(fake_agent("--fail"), workspace_root=tmp_path / "ws").run(agent_request())
    assert raw["error"].startswith("agent_exit_3") and "the model refused" in raw["error"]


async def test_agent_timeout_kills_the_process(tmp_path):
    raw = await AgentBackend(fake_agent("--sleep", "30"), workspace_root=tmp_path / "ws").run(agent_request(timeout_ms=1000))
    assert raw["error"] == "agent_timeout"
    assert not (tmp_path / "ws" / "t1" / "snake.py").exists()


async def test_cancel_kills_the_process_group(tmp_path):
    agent = fake_agent("--sleep", "30")
    backend = AgentBackend(agent, workspace_root=tmp_path / "ws")
    job = asyncio.ensure_future(backend.run(agent_request()))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if agent._procs:
            break
    proc = next(iter(agent._procs.values()))
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert proc.returncode is not None and not agent._procs


async def test_missing_binary_is_a_clear_error(tmp_path):
    agent = CliAgent(PROFILES["codex"], binary=str(tmp_path / "absent"))
    raw = await AgentBackend(agent, workspace_root=tmp_path / "ws").run(agent_request())
    assert raw["error"].startswith("agent_not_installed:codex")


# --------------------------------------------------------------------------- #
# routing
# --------------------------------------------------------------------------- #
class StubLLM:
    name = "stub"

    def __init__(self):
        self.requests = []

    async def run(self, request, *, on_partial=None):
        self.requests.append(request)
        return {"content": json.dumps({"spoken_answer": "from the model"})}


async def test_routed_backend_dispatches_by_route(tmp_path):
    llm = StubLLM()
    routed = RoutedBackend(llm, AgentBackend(fake_agent(), workspace_root=tmp_path / "ws"))
    a = await routed.run(agent_request())
    b = await routed.run(WorkerRequest(task_id="t9", route="llm", messages=[{"role": "user", "content": "Task: 2+2"}]))
    assert a["route"] == "agent" and "snake" in a["content"] and b["route"] == "llm" and len(llm.requests) == 1
    d = routed.describe()
    assert d["agent"]["agent"] == "fake" and d["llm"] == {"name": "stub"}


async def test_no_agent_falls_back_to_the_model_and_says_so():
    llm = StubLLM()
    events = []

    async def on_event(kind, **data):
        events.append((kind, data))

    raw = await RoutedBackend(llm, None).run(agent_request(), on_event=on_event)
    assert raw["route"] == "llm" and raw["route_fallback"] == "no_agent_installed"
    sent = llm.requests[0]
    assert sent.route == "llm" and "no coding agent is installed" in sent.messages[0]["content"] and "BRIEF" not in sent.messages[0]["content"]
    assert sent.messages[1]["content"] == "Task: write a snake game"
    assert events == [("route.fallback", {"status": "no_agent_installed"})]


async def test_steer_is_declined_by_headless_agents(tmp_path):
    routed = RoutedBackend(StubLLM(), AgentBackend(fake_agent(), workspace_root=tmp_path / "ws"))
    assert await routed.steer("t1", agent_request(version=2)) is False


async def test_weather_geocodes_in_the_names_script_and_falls_back_to_wttr(monkeypatch):
    import httpx

    from duplexagent.backends import skills

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, dict(request.url.params)))
        if request.url.host == "geocoding-api.open-meteo.com":
            ok = request.url.params.get("language") == "zh"
            return httpx.Response(200, json={"results": [{"name": "上海", "country": "中国", "latitude": 31.2, "longitude": 121.5}] if ok else []})
        if request.url.host == "api.open-meteo.com":
            raise httpx.ConnectTimeout("down")
        return httpx.Response(200, json={"current_condition": [{"temp_C": "14", "weatherDesc": [{"value": "Light rain"}]}], "weather": [{"date": "2026-11-18", "maxtempC": "14", "mintempC": "9", "hourly": [{"chanceofrain": "80", "weatherDesc": [{"value": "Rain"}]}]}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(skills.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    skills._GEO_CACHE.clear()
    out = json.loads(await skills.get_weather({"city": "上海"}))
    assert out["city"] == "上海" and out["via"] == "wttr.in" and out["daily"][0]["rain_chance_pct"] == 80
    assert seen[0][1]["language"] == "zh"


async def test_search_sends_only_an_openrouter_key_to_openrouter(monkeypatch):
    import httpx

    from duplexagent.backends import skills

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(skills.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    for k in ("OPENROUTER_API_KEY", "DUPLEXAGENT_BACKEND_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_API_KEY", "sk-other-vendor")
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_PROVIDER", "deepseek")
    out = json.loads(await skills._search_openrouter("weather"))
    assert out["error"].startswith("search_unavailable:no_api_key") and seen == []
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_PROVIDER", "openrouter")
    out = json.loads(await skills._search_openrouter("weather"))
    assert out["answer"] == "ok" and seen == ["Bearer sk-other-vendor"]


def test_prompt_text_that_looks_like_a_placeholder_is_passed_verbatim(tmp_path):
    prompt = "Task: print {model} and {workspace} as literal text"
    argv = fake_agent(model="m1").build_argv(AgentTask(task_id="t", version=1, prompt=prompt, workspace=tmp_path), resume=False)
    assert argv[argv.index("-p") + 1] == prompt and argv[argv.index("--model") + 1] == "m1"


async def test_agent_process_does_not_inherit_the_dsh_bridge_token(tmp_path, monkeypatch):
    monkeypatch.setenv("DUPLEX_DSH_TOKEN", "bridge-secret")
    code = "import json, os; print(json.dumps({'type': 'result', 'result': os.environ.get('DUPLEX_DSH_TOKEN', 'absent')}))"
    agent = CliAgent(CliProfile(name="envcheck", bins=(sys.executable,), argv=("-c", code)), binary=sys.executable)
    result = await agent.run(AgentTask(task_id="t", version=1, prompt="", workspace=tmp_path))
    assert result.ok and result.text == "absent"


async def test_relative_workspace_reaches_the_agent_as_one_absolute_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code = "import json, os, sys; print(json.dumps({'type': 'result', 'result': str(os.path.isdir(sys.argv[1]) and os.path.samefile(sys.argv[1], os.getcwd()))}))"
    agent = CliAgent(CliProfile(name="wscheck", bins=(sys.executable,), argv=("-c", code, "{workspace}")), binary=sys.executable)
    result = await agent.run(AgentTask(task_id="t", version=1, prompt="", workspace=Path("runs/ws/t1")))
    assert result.ok and result.text == "True"
