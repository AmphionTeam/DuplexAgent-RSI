"""Trace reading and the command line: everything here runs offline."""

from __future__ import annotations

import json
import os

import pytest

from duplexagent import tracing
from duplexagent.backends import MockBackendScript
from duplexagent.cli import load_dotenv, main


async def recorded_session(rig_factory, tmp_path):
    """A refine while the first answer is still being worked on, written to a trace file."""
    rig = await rig_factory(answers={"preempt": "refine"}, scripts=[MockBackendScript(latency_ms=6000), MockBackendScript(latency_ms=1500)])
    await rig.say("find flights to Tokyo on Friday")
    await rig.call("spawn_task", objective="flights to Tokyo on Friday")
    await rig.advance(1500)
    await rig.say("actually make that Saturday")
    await rig.call("refine_task", objective="make that Saturday")
    await rig.advance(12_000)
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(r, default=str) for r in rig.trace.rows) + "\n", encoding="utf-8")
    return rig, path


async def test_summary_names_tasks_decisions_and_findings(rig_factory, tmp_path):
    rig, path = await recorded_session(rig_factory, tmp_path)
    rows = tracing.load(path)
    assert [r["seq"] for r in rows] == sorted(r["seq"] for r in rows)
    s = tracing.summary(rows)
    assert s["frontend"] and s["genome"] and s["decision_transport"] == "scripted"
    (tid, task), = s["tasks"].items()
    assert task["status"] == "delivered" and task["versions"] == 2 and task["routes"] == ["llm"]
    assert s["decisions"]["intake.preempt"]["values"] == {"refine": 1}
    text = tracing.render_summary(s)
    assert tid in text and "intake.preempt" in text


async def test_explain_task_joins_the_call_the_judgments_and_the_delivery(rig_factory, tmp_path):
    rig, path = await recorded_session(rig_factory, tmp_path)
    rows = tracing.load(path)
    tid = next(iter(tracing.tasks(rows)))
    lines = tracing.explain_task(rows, tid[:6])
    text = "\n".join(lines)
    assert "2 version(s)" in lines[0]
    for needle in ("user said: actually make that Saturday", "intake.preempt = 'refine'", "call refine_task(", "delivery_held", "worker.route", "deliver -> tool output", "delivered"):
        assert needle in text, needle
    # the rows are in trace order
    times = [int(line.split()[0]) for line in lines if line[:8].strip().isdigit()]
    assert times == sorted(times)
    assert tracing.explain_task(rows, "nope")[0].startswith("no task")


async def test_every_decision_row_names_what_it_was_asked_for(rig_factory, tmp_path):
    """A verdict must be joinable to its call, its task or the user turn that caused it."""
    rig, path = await recorded_session(rig_factory, tmp_path)
    dec = [r for r in tracing.load(path) if r["stream"] == "jev"]
    assert dec
    for row in dec:
        assert row.get("call_id") or row.get("task_id") or row.get("trigger") == "user_turn", row["decision"]
    calls = {r["handoff"]["call_id"] for r in rig.rows("frontend", "agent_handoff")}
    assert {r["call_id"] for r in dec if r["decision"] == "intake.kind"} <= calls


def test_findings_flag_a_model_answer_that_was_overruled():
    rows = [
        {"seq": 1, "t_ms": 5, "stream": "jev", "kind": "decision", "module": "intake", "decision": "intake.control", "value": "aside", "choice": "cancel", "confidence": 0.3, "source": "fallback", "reason": "below_gate>default", "state": "stop"},
        {"seq": 2, "t_ms": 6, "stream": "jev", "kind": "decision", "module": "intake", "decision": "intake.kind", "value": "answer", "choice": "", "source": "fallback", "reason": "empty>default", "state": "x"},
        {"seq": 3, "t_ms": 7, "stream": "guard", "kind": "violation", "error": "P2", "cmd": "interrupt", "origin": "conductor"},
        {"seq": 4, "t_ms": 9, "stream": "worker", "kind": "result", "task_id": "t1", "version": 1, "status": "ok", "route": "agent", "route_fallback": "no_agent_installed", "latency_ms": 10, "spoken_answer": "I can't build here."},
        {"seq": 5, "t_ms": 10, "stream": "jev", "kind": "decision", "module": "intake", "decision": "intake.kind", "value": "answer", "choice": "", "source": "fallback", "reason": "no_key>default", "state": "x"},
    ]
    found = tracing.findings(rows)
    assert [f["seq"] for f in found] == [1, 3, 4]
    assert [f["module"] for f in found] == ["intake", "engine", "worker"]


def test_load_skips_a_torn_last_line(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"seq": 2, "t_ms": 1, "stream": "task", "kind": "running"}\n{"seq": 1, "t_ms": 0, "stream": "session", "kind": "start"}\n{"seq": 3, "t_', encoding="utf-8")
    assert [r["seq"] for r in tracing.load(p)] == [1, 2]
    assert tracing.find_trace(tmp_path) == p
    with pytest.raises(FileNotFoundError):
        tracing.find_trace(tmp_path / "missing")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def test_dotenv_loads_names_and_never_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("DA_TEST_KEPT", "from-env")
    monkeypatch.delenv("DA_TEST_NEW", raising=False)
    env = tmp_path / ".env"
    env.write_text("# c\nDA_TEST_KEPT=from-file\nexport DA_TEST_NEW='v 1'\nDA_TEST_EMPTY=\nnot a line\n", encoding="utf-8")
    assert load_dotenv(env) == ["DA_TEST_NEW"]
    assert os.environ["DA_TEST_KEPT"] == "from-env" and os.environ["DA_TEST_NEW"] == "v 1"
    monkeypatch.delenv("DA_TEST_NEW")


def test_trace_command(tmp_path, capsys):
    p = tmp_path / "t.jsonl"
    p.write_text('{"seq": 1, "t_ms": 0, "stream": "session", "kind": "start", "frontend": "sim", "genome": "g0", "backend": {"name": "mock"}}\n', encoding="utf-8")
    assert main(["--env-file", str(tmp_path / "none"), "trace", str(p)]) == 0
    assert "frontend  sim" in capsys.readouterr().out
    assert main(["--env-file", str(tmp_path / "none"), "trace", str(p), "--timeline", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lines"]


def test_sim_and_decisions_commands(tmp_path, capsys):
    none = str(tmp_path / "none")
    assert main(["--env-file", none, "sim", "--filter", "refine", "-n", "12", "--profiles", "perfect", "--out", str(tmp_path / "out"), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert 0 < data["scenarios"] <= 12 and 0.0 <= data["objective"] <= 1.0 and "worker.route" in data["decisions"]
    assert list((tmp_path / "out" / "perfect" / "traces").glob("*.jsonl")) and (tmp_path / "out" / "sim.json").is_file()
    assert main(["--env-file", none, "decisions", "--json"]) == 0
    dec = json.loads(capsys.readouterr().out)
    assert dec["intake.control"]["declared"] and dec["intake.control"]["digest"]


def test_sim_is_deterministic(tmp_path, capsys):
    none = str(tmp_path / "none")
    outs = []
    for _ in range(2):
        main(["--env-file", none, "sim", "-n", "25", "--json"])
        data = json.loads(capsys.readouterr().out)
        outs.append((data["objective"], data["failing_runs"]))
    assert outs[0] == outs[1]


def test_doctor_reports_without_printing_secrets(tmp_path, capsys, monkeypatch):
    secret = "sk-test-DO-NOT-PRINT-123456"
    for name in ("OPENROUTER_API_KEY", "DASHSCOPE_API_KEY", "DUPLEXAGENT_BACKEND_API_KEY"):
        monkeypatch.setenv(name, secret)
    monkeypatch.setenv("DUPLEXAGENT_AGENT", "off")
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_PROVIDER", "deepseek")
    code = main(["--env-file", str(tmp_path / "none"), "doctor"])
    out = capsys.readouterr().out
    assert secret not in out
    assert "provider deepseek" in out and "set (DASHSCOPE_API_KEY)" in out and "11 decisions declared, all valid" in out
    assert code == 0 and "no problems found" in out
    main(["--env-file", str(tmp_path / "none"), "doctor", "--json"])
    raw = capsys.readouterr().out
    assert secret not in raw and json.loads(raw)["backend_llm"]["usable"] is True


def test_doctor_names_what_is_missing(tmp_path, capsys, monkeypatch):
    for name in ("OPENROUTER_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY", "DUPLEXAGENT_BACKEND_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_PROVIDER", "deepseek")
    monkeypatch.setenv("DUPLEXAGENT_LIVE_FRONTEND", "openai")
    monkeypatch.setenv("DUPLEXAGENT_AGENT", "codex")
    monkeypatch.setenv("PATH", str(tmp_path))  # no agent CLI anywhere
    code = main(["--env-file", str(tmp_path / "none"), "doctor"])
    out = capsys.readouterr().out
    assert code == 1
    assert "no_backend_api_key" in out and "codex" in out
    # a key file in the repository may satisfy the speech frontend; the missing agent is always reported
    assert "coding agent 'codex' was asked for and its program was not found" in out


def test_rsi_commands_end_to_end(tmp_path, capsys):
    none = str(tmp_path / "none")
    archive = str(tmp_path / "archive")
    assert main(["--env-file", none, "rsi", "init", "--archive", archive, "--per-cell", "1", "--pool-seed", "1"]) == 0
    assert main(["--env-file", none, "rsi", "round", "--archive", archive, "--profiles", "perfect,noisy", "--json"]) == 0
    out = capsys.readouterr().out
    rounds = json.loads(out[out.index("[") :])
    assert rounds[0]["level"] == "sim" and rounds[0]["verdict"]
    assert main(["--env-file", none, "rsi", "status", "--archive", archive]) == 0
    status = capsys.readouterr().out
    assert "HEAD" in status and "sim/lexical" in status
    assert main(["--env-file", none, "rsi", "rollback", "g0", "--archive", archive]) == 0
    assert "HEAD is now g0" in capsys.readouterr().out
    assert main(["--env-file", none, "rsi", "export", "g0", "--archive", archive, "--to", str(tmp_path / "exported")]) == 0
    assert (tmp_path / "exported" / "manifest.json").is_file()
    with pytest.raises(SystemExit):
        main(["--env-file", none, "rsi", "status", "--archive", str(tmp_path / "nothing")])


def test_an_open_local_proxy_port_is_used_when_none_is_set(monkeypatch):
    from duplexagent import netenv

    monkeypatch.setattr(netenv, "_proxy_port_open", lambda host, port: (host, port) == ("127.0.0.1", 7897))
    env: dict[str, str] = {}
    assert netenv.apply_proxy(env) == "http://127.0.0.1:7897"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7897" and ".aliyuncs.com" in env["NO_PROXY"]
    assert netenv.apply_proxy({"DUPLEXAGENT_PROXY": "off"}) == ""
    assert netenv.apply_proxy({"DUPLEXAGENT_PROXY": "http://127.0.0.1:1"}) == "http://127.0.0.1:1"


def test_voice_and_demo_get_their_own_flags(monkeypatch):
    from duplexagent.integrations import dsh_voice

    seen = []
    monkeypatch.setattr(dsh_voice, "main", lambda argv: seen.append(argv))
    assert main(["voice", "--surface", "ui", "--port", "8795"]) == 0
    assert seen == [["--surface", "ui", "--port", "8795"]]
