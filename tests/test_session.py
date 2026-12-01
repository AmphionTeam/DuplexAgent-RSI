"""The protected engine with the default genome: delegation, control, versions, steer, trace."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

from duplexagent.backends import RoutedBackend
from duplexagent.backends.agents import AgentBackend, CliAgent, CliProfile
from duplexagent.backends.mock import MockBackend, MockBackendScript

FAKE = str(Path(__file__).parent / "fixtures" / "fake_agent.py")


def statuses(rig):
    return [(r.task_id[:4], r.version, r.status) for r in rig.ledger.all_records()] if hasattr(rig.ledger, "all_records") else None


def delivered(rig):
    return [c for c in rig.sent(origin="deliver")]


async def test_delegate_receipt_result_delivered_once(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=2000, answer="It is 12 degrees in Paris.")])
    await rig.say("what is the weather in Paris")
    call_id = await rig.call("spawn_task", objective="weather in Paris")
    receipt = rig.sent("handoff_result", origin="hold")
    assert len(receipt) == 1 and receipt[0].call_id == call_id and receipt[0].payload["status"] == "accepted"
    assert not delivered(rig)  # P3: the receipt does not wait for the worker
    await rig.advance(3000)
    out = delivered(rig)
    assert len(out) == 1 and out[0].payload["spoken_answer"] == "It is 12 degrees in Paris."
    await rig.advance(60_000)
    assert len(delivered(rig)) == 1  # P5: exactly once
    task = rig.ledger.latest()
    assert task.status == "delivered"
    rows = rig.decisions()
    assert {r["decision"] for r in rows} >= {"intake.kind", "worker.route", "worker.skill"}
    assert all(r.get("task_id") == task.task_id for r in rows if r["module"] == "worker")
    assert all(r["digest"] and r["source"] in {"jev", "cache", "fallback", "none"} for r in rows)


async def test_model_verdict_replace_cancels_the_running_task(rig_factory):
    rig = await rig_factory(answers={"control": "replace"}, scripts=[MockBackendScript(latency_ms=5000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    first = rig.ledger.latest()
    await rig.advance(1000)
    await rig.say("forget that, what is the capital of Peru")
    await rig.call("spawn_task", objective="forget that, what is the capital of Peru")
    assert rig.ledger.get(first.task_id).status == "cancelled"
    second = rig.ledger.latest_active()
    assert second.task_id != first.task_id and second.spec.relation.kind == "replace"
    assert second.spec.objective == "what is the capital of Peru"  # the lead-in is not part of the new request
    row = rig.decisions("intake.control")[-1]
    assert row["source"] == "jev" and row["value"] == "replace" and row["kept"] and row["call_id"] == "call_2"
    await rig.advance(20_000)
    assert [c.payload.get("task_id") for c in delivered(rig)] == [second.task_id]  # P4: the withdrawn task never speaks


async def test_low_confidence_answer_falls_back_to_the_declared_rule(rig_factory):
    rig = await rig_factory(answers={"control": {"choice": "aside", "confidence": 0.2}}, scripts=[MockBackendScript(latency_ms=5000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    await rig.advance(500)
    await rig.say("actually make it Osaka")
    await rig.call("spawn_task", objective="actually make it Osaka")
    row = rig.decisions("intake.control")[-1]
    assert row["source"] == "fallback" and row["reason"].startswith("below_gate>rule:") and row["choice"] == "aside" and not row["kept"]
    assert row["value"] == "refine"
    assert rig.ledger.latest_active().version == 2


async def test_explicit_replace_tool(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=5000)])
    await rig.say("book a table for two")
    await rig.call("spawn_task", objective="book a table for two")
    first = rig.ledger.latest()
    await rig.advance(500)
    await rig.say("scrap that, play some jazz")
    await rig.call("replace_task", objective="play some jazz", task_id="not-a-real-id")
    assert rig.ledger.get(first.task_id).status == "cancelled"
    new = rig.ledger.latest_active()
    assert new.spec.relation.kind == "replace" and new.spec.relation.rationale == "explicit_replace_tool" and new.spec.objective == "play some jazz"


async def test_replace_tool_with_nothing_running_is_a_new_task(rig_factory):
    rig = await rig_factory()
    await rig.say("play some jazz")
    await rig.call("replace_task", objective="play some jazz")
    rec = rig.ledger.latest_active()
    assert rec.spec.relation.kind == "new" and "replace_without_target_treated_as_new" in rec.spec.repairs


async def test_user_cancel_without_a_tool_call_stops_the_task(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    await rig.advance(1000)
    await rig.say("never mind, cancel that")
    await rig.advance(200)
    row = rig.decisions("intake.preempt")[-1]
    assert row["value"] == "cancel" and row["source"] == "fallback" and "rule:" in row["reason"]
    task = rig.ledger.latest()
    assert task.status == "running" and task.delivery_hold  # held at once; cancelled only if no call settles it
    await rig.advance(3000)
    assert task.status == "cancelled" and rig.rows("task", "preempt_cancel")
    await rig.advance(20_000)
    assert not delivered(rig)


async def test_unsettled_correction_hold_is_released_not_stranded(rig_factory):
    """The user sounds like they are correcting the task, but the frontend never calls.
    The worker is not killed and the result is not lost: it waits, then it is delivered."""
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=3000, answer="Flights to Tokyo start at 400 dollars.")])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    await rig.advance(1000)
    await rig.say("no, I'm fine, thanks")
    task = rig.ledger.latest()
    assert task.delivery_hold and rig.decisions("intake.preempt")[-1]["value"] == "refine"
    await rig.advance(4000)
    assert task.status == "completed" and not delivered(rig)
    assert rig.rows("task", "delivery_waiting")[0]["reason"] == "user_correction_pending"
    await rig.advance(6000)
    released = rig.rows("task", "hold_released")
    assert released and released[0]["held_for"] == "refine" and released[0]["reason"] == "no_followup_call"
    assert task.status == "delivered" and len(delivered(rig)) == 1
    await rig.advance(15_000)
    assert rig.session.idle()  # nothing left running or waiting on this task


async def test_a_dismissal_followed_by_a_new_request_is_a_replace(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    await rig.advance(500)
    await rig.say("never mind, what is the capital of Peru")
    assert rig.decisions("intake.preempt")[-1]["value"] == "replace"


async def test_refine_supersedes_and_only_the_new_version_speaks(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=3000)])
    await rig.say("weather in Paris tomorrow")
    await rig.call("spawn_task", objective="weather in Paris tomorrow")
    await rig.advance(1000)
    await rig.say("actually make it London")
    await rig.call("refine_task", objective="make it London")
    task = rig.ledger.latest_active()
    assert task.version == 2 and "London" in task.spec.objective and "Paris" in task.spec.objective
    await rig.advance(20_000)
    out = delivered(rig)
    assert len(out) == 1 and "London" in out[0].payload["spoken_answer"]
    commits = [(r["version"], r["verdict"]) for r in rig.rows("task", "commit")]
    assert commits == [(2, "committed")]  # v1 was cancelled before it could commit


async def test_trace_rows_are_totally_ordered(rig_factory):
    rig = await rig_factory()
    await rig.say("what is 17 times 23")
    await rig.call("spawn_task", objective="17 times 23")
    await rig.advance(5000)
    seqs = [r["seq"] for r in rig.trace.rows]
    assert seqs == list(range(len(seqs)))
    assert rig.rows("session", "start")[0]["decisions"]["transport"] == "scripted"


class SlowTransport:
    """A networked decision model: answers in a worker thread after a real delay."""

    name = "slow"
    blocking = True

    def __init__(self, delay_s: float = 0.05) -> None:
        self.delay_s = delay_s
        self.threads: set[str] = set()

    def ask(self, state, questions, *, timeout_s=None):
        self.threads.add(threading.current_thread().name)
        time.sleep(self.delay_s)
        return {name: ({"noul": 0.02} if spec.get("type") == "noul" else {"choice": "research" if "research" in (spec.get("criteria") or {}) else "llm", "confidence": 0.9}) for name, spec in questions.items()}


async def test_parse_runs_off_the_lock_and_reparses_when_the_ledger_moved(rig_factory):
    transport = SlowTransport()
    rig = await rig_factory(transport=transport, scripts=[MockBackendScript(latency_ms=4000)])
    await rig.say("weather in Paris")
    from duplexagent.core.events import FrontendEvent, HandoffSignal

    a = FrontendEvent.handoff_event(rig.now, HandoffSignal(call_id="a", name="spawn_task", arguments={"objective": "weather in Paris"}))
    b = FrontendEvent.handoff_event(rig.now, HandoffSignal(call_id="b", name="spawn_task", arguments={"objective": "weather in Paris"}))
    await asyncio.gather(rig.session.on_event(a), rig.session.on_event(b))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if rig.rows("worker", "request"):
            break
    assert "MainThread" not in transport.threads  # the model call never blocks the event loop
    assert len(rig.rows("module", "reparse")) == 1
    assert len(rig.ledger.active_tasks()) == 1  # one request, one task: the second parse saw the first
    reasons = [r.get("reason") for r in rig.rows("module", "decision") if r.get("module") == "intake"]
    assert "duplicate_handoff" in reasons


class SteerableBackend(MockBackend):
    """A backend whose running execution can take a correction."""

    accepts_events = True

    def __init__(self, clock, *, accept=True):
        super().__init__(clock, [MockBackendScript(latency_ms=4000)])
        self.accept = accept
        self.steers = []

    async def steer(self, task_id, request):
        self.steers.append((task_id, request.version, request.objective))
        return self.accept

    async def run(self, request, *, on_partial=None, on_event=None):
        if on_event is not None:
            await on_event("agent.tool", name="Write", text="writing game.py")
        raw = await super().run(request, on_partial=on_partial)
        if self.steers and self.accept:
            raw["content"] = json.dumps({"spoken_answer": "Done, with the correction applied."})
        return raw


async def test_refine_is_steered_into_the_running_execution(rig_factory):
    from duplexagent.core.clock import VirtualClock  # noqa: F401 - documents the clock in use

    rig = await rig_factory()
    backend = SteerableBackend(rig.clock)
    rig.session.backend = backend
    await rig.say("build a snake game")
    await rig.call("spawn_task", objective="build a snake game")
    await rig.advance(1000)
    await rig.say("actually make the snake green")
    await rig.call("refine_task", objective="make the snake green")
    assert backend.steers and backend.steers[0][1] == 2
    assert len(backend.calls) == 1  # no restart: the first execution keeps going
    steer_rows = rig.rows("worker", "steer")
    assert steer_rows and steer_rows[0]["taken"] and steer_rows[0]["from_version"] == 1
    await rig.advance(10_000)
    out = delivered(rig)
    assert len(out) == 1 and out[0].payload["spoken_answer"] == "Done, with the correction applied."
    assert [(r["version"], r["verdict"]) for r in rig.rows("task", "commit")] == [(2, "committed")]
    assert rig.rows("worker", "event")[0]["event"] == "agent.tool"


async def test_declined_steer_restarts_the_worker(rig_factory):
    rig = await rig_factory()
    backend = SteerableBackend(rig.clock, accept=False)
    rig.session.backend = backend
    await rig.say("build a snake game")
    await rig.call("spawn_task", objective="build a snake game")
    await rig.advance(1000)
    await rig.say("actually make the snake green")
    await rig.call("refine_task", objective="make the snake green")
    await rig.advance(10_000)
    assert len(backend.calls) == 2 and not rig.rows("worker", "steer")[0]["taken"]
    assert [(r["version"], r["verdict"]) for r in rig.rows("task", "commit")] == [(2, "committed")]


async def test_software_request_runs_on_the_coding_agent(rig_factory, tmp_path):
    rig = await rig_factory(answers={"route": "agent"})
    profile = CliProfile(name="fake", bins=(sys.executable,), argv=(FAKE, "-p", "{prompt}"), resume_argv=(FAKE, "-p", "{prompt}", "--resume", "{session}"))
    agent = AgentBackend(CliAgent(profile, binary=sys.executable), workspace_root=tmp_path / "ws", progress_every_s=0)
    llm = MockBackend(rig.clock, [MockBackendScript(latency_ms=100)])
    rig.session.backend = RoutedBackend(llm, agent)
    await rig.say("write me a snake game in python")
    await rig.call("spawn_task", objective="write a snake game in python")
    task = rig.ledger.latest()
    for _ in range(200):
        await asyncio.sleep(0.02)
        await rig.advance(100)
        if task.status == "delivered":
            break
    assert task.status == "delivered" and not llm.calls
    assert (tmp_path / "ws" / task.task_id / "snake.py").exists()
    assert delivered(rig)[0].payload["spoken_answer"] == "The snake game is ready, pass 1. Say start to play."
    req = rig.rows("worker", "request")[0]
    res = rig.rows("worker", "result")[0]
    assert req["route"] == "agent" and res["route"] == "agent" and res["agent"]["files"] == ["calls.log", "snake.py"]
    events = [r["event"] for r in rig.rows("worker", "event")]
    assert events == ["agent.window", "agent.session", "agent.message", "agent.tool", "agent.result"]
    assert rig.rows("worker", "partial")[0]["text"] == "writing snake.py"
    prompt = json.loads((tmp_path / "ws" / task.task_id / "calls.log").read_text().splitlines()[0])["prompt"]
    assert "Task: write a snake game in python" in prompt and "SPOKEN:" in prompt
    assert "User's exact words" in prompt and "write me a snake game in python" in prompt


async def test_status_question_through_the_wrong_tool_is_not_a_new_task(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="flights to Tokyo")
    await rig.advance(1000)
    await rig.say("how's that coming along?")
    await rig.call("spawn_task", objective="how's that coming along?")
    assert len(rig.ledger.active_tasks()) == 1
    row = [r for r in rig.rows("module", "decision") if r.get("module") == "intake"][-1]
    assert row["control"] == "status" and "status_inferred" in row["repairs"]


async def test_dismissal_after_the_work_is_over_does_not_become_a_task(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=1000)])
    await rig.say("what is 17 times 23")
    await rig.call("spawn_task", objective="17 times 23")
    await rig.advance(15_000)
    assert rig.ledger.latest().status == "delivered"
    await rig.say("never mind, forget it")
    await rig.call("spawn_task", objective="never mind, forget it")
    assert not rig.ledger.active_tasks()
    assert rig.decisions("intake.idle")[-1]["value"] == "cancel"
    # a short real request with nothing running is still a task
    await rig.say("and 12 times 12?")
    await rig.call("spawn_task", objective="and 12 times 12?")
    assert len(rig.ledger.active_tasks()) == 1


async def test_cancel_call_stands_when_the_user_names_no_other_task(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("what is the weather in Shenzhen tomorrow")
    await rig.call("spawn_task", objective="weather in Shenzhen tomorrow")
    task = rig.ledger.latest()
    await rig.advance(500)
    await rig.say("actually stop, I don't need that anymore")
    await rig.call("cancel_task", task_id=task.task_id)
    assert task.status == "cancelled"
    assert rig.rows("module", "structural_fallback")[-1]["rule"] == "no_subject_named"


async def test_a_repeated_cancel_is_not_told_there_was_nothing_to_cancel(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("write me a todo app")
    await rig.call("spawn_task", objective="write me a todo app")
    task = rig.ledger.latest()
    await rig.say("never mind, stop")
    await rig.call("cancel_task", task_id=task.task_id)
    assert task.status == "cancelled"
    await rig.advance(1000)
    await rig.call("cancel_task", task_id=task.task_id)
    reply = rig.sent("handoff_result", origin="hold")[-1].payload
    assert reply["status"] == "cancelled" and "Already cancelled" in reply["note"]
    await rig.advance(30_000)
    await rig.call("cancel_task")
    assert rig.sent("handoff_result", origin="hold")[-1].payload["status"] == "idle"


async def test_cumulative_partials_do_not_double_the_users_words(rig_factory):
    from duplexagent.core.events import FrontendEvent

    rig = await rig_factory()
    for text, final in (("Actually", False), ("Actually stop, I", False), ("Actually stop, I don't need that.", True)):
        await rig.session.on_event(FrontendEvent.user_transcript(rig.now, text, final=final))
    assert rig.session.memory.settled_user_text(rig.now) == "Actually stop, I don't need that."
    # segment-style partials are still joined
    for text, final in (("what is the", False), ("weather in Paris", True)):
        await rig.session.on_event(FrontendEvent.user_transcript(rig.now, text, final=final))
    assert rig.session.memory.settled_user_text(rig.now) == "what is the weather in Paris"


async def test_a_call_before_its_transcript_is_not_given_the_previous_request(rig_factory):
    """Qwen realtime calls spawn_task before the turn's transcript lands. The earlier final
    transcript must not stand in for the new request, and the new task is what this
    utterance asked for: the user's "never mind" holds only the older task, and that one,
    dismissed and never re-requested, is not spoken later."""
    from duplexagent.core.events import FrontendEvent

    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=6000, answer="Flights start at 400 dollars."), MockBackendScript(latency_ms=1500, answer="Playing jazz.")])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="find flights to Tokyo")
    await rig.advance(1000)
    flights = rig.ledger.latest()
    await rig.session.on_event(FrontendEvent(type="user_speech_started", t_ms=rig.now))
    await rig.advance(600)
    await rig.session.on_event(FrontendEvent(type="user_speech_stopped", t_ms=rig.now))
    await rig.call("spawn_task", objective="play some jazz")
    jazz = rig.ledger.latest()
    assert jazz.task_id != flights.task_id and jazz.spec.objective == "play some jazz"
    await rig.session.on_event(FrontendEvent.user_transcript(rig.now, "never mind, play some jazz"))
    await rig.advance(200)
    assert flights.delivery_hold and not jazz.delivery_hold
    await rig.advance(12_000)
    assert jazz.status == "delivered" and flights.status == "cancelled" and rig.rows("task", "preempt_dropped")
    assert [d["task_id"] for d in rig.rows("task", "delivered")] == [jazz.task_id]


async def test_status_names_the_request_and_knows_it_was_already_told(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=500, answer="Flights start at 400 dollars.")])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="find flights to Tokyo")
    await rig.advance(3000)
    assert rig.ledger.latest().status == "delivered"
    await rig.say("is it done?")
    await rig.call("task_status")
    reply = [c for c in rig.session.commands if c.type == "handoff_result"][-1].payload
    assert reply["objective"] == "find flights to Tokyo" and "already told" in reply["note"]


async def test_a_status_reply_tells_untold_results_once(rig_factory):
    """Two results finished while the user was talking; the status call that followed told both,
    and Deliver does not announce them again afterwards."""
    from duplexagent.core.events import FrontendEvent

    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=500, answer="Flights start at 400 dollars.", match="flights"), MockBackendScript(latency_ms=500, answer="Hotels start at 90 dollars.", match="hotels")])
    started = []
    for objective in ("find flights to Tokyo", "find hotels in Tokyo"):
        await rig.say(objective)
        await rig.call("spawn_task", objective=objective)
        started.append(rig.ledger.latest())
    flights, hotels = started
    await rig.session.on_event(FrontendEvent(type="user_speech_started", t_ms=rig.now))
    await rig.advance(3000)
    assert flights.status == hotels.status == "completed"
    await rig.call("task_status", task_id=flights.task_id)
    reply = rig.sent("handoff_result", origin="hold")[-1].payload
    assert reply["spoken_answer"] == "Flights start at 400 dollars." and "_told" not in reply
    assert [r["result"] for r in reply["also_finished"]] == ["Hotels start at 90 dollars."]
    assert flights.status == hotels.status == "delivered"
    await rig.session.on_event(FrontendEvent(type="user_speech_stopped", t_ms=rig.now))
    await rig.advance(8000)
    assert not rig.sent("inject_context", origin="deliver")


def test_a_new_utterance_without_its_transcript_has_no_settled_text():
    from duplexagent.core.events import FrontendEvent
    from duplexagent.harness.base import Genome
    from duplexagent.harness.memory import Memory

    mem = Memory(Genome(Path(__file__).resolve().parents[1] / "duplexagent" / "genomes" / "basic"))
    mem.observe(FrontendEvent(type="user_speech_started", t_ms=0))
    mem.observe(FrontendEvent.user_transcript(500, "find flights to Tokyo"))
    assert mem.settled_user_text(600) == "find flights to Tokyo"
    mem.observe(FrontendEvent(type="user_speech_started", t_ms=5000))
    mem.observe(FrontendEvent(type="user_speech_stopped", t_ms=5600))
    assert mem.settled_user_text(5700) == ""
    mem.observe(FrontendEvent.user_transcript(6000, "play some jazz"))
    assert mem.settled_user_text(6100) == "play some jazz"


async def test_a_change_of_mind_the_frontend_did_not_hand_on_is_asked_for(rig_factory):
    """ "Never mind, play some jazz" while the frontend was busy speaking and made no call:
    the old task is dropped, and the frontend is asked to hand the new request on."""
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=8000)])
    await rig.say("find flights to Tokyo")
    await rig.call("spawn_task", objective="find flights to Tokyo")
    await rig.advance(1000)
    await rig.say("never mind, play some jazz")
    await rig.advance(5000)
    assert rig.ledger.latest().status == "cancelled" and rig.rows("task", "replace_nudged")
    nudge = [c for c in rig.session.commands if c.type == "request_response"][-1]
    assert "play some jazz" in nudge.instructions and "spawn_task" in nudge.instructions
    await rig.advance(10_000)
    assert not delivered(rig)


def test_a_chinese_rephrasing_of_the_running_request_is_recognised():
    import importlib.util

    p = Path(__file__).resolve().parents[1] / "duplexagent" / "genomes" / "qwen_realtime" / "code" / "intake.py"
    spec = importlib.util.spec_from_file_location("demo_intake", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    a, b = "帮我推导一下斐波那契数列的通项公式，用 agent 做。", "用 agent 推导斐波那契数列的通项公式。"
    assert mod._similar_text(a, b, 0.5) and not mod._similar_text(a, "帮我写一个贪吃蛇的游戏代码。", 0.5)


async def test_a_call_cut_off_mid_sentence_takes_the_whole_utterance(rig_factory):
    """Qwen's response was cut by the user's next words and reported '{"objective": "在2048'.
    The call waits for the utterance, which the recogniser split in two, and carries all of it."""
    from duplexagent.core.events import FrontendEvent, HandoffSignal

    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=500)])
    s = rig.session
    await s.on_event(FrontendEvent(type="user_speech_started", t_ms=rig.now))
    await rig.advance(800)
    cut = HandoffSignal(call_id="cut1", name="spawn_task", arguments={}, channel="function_call", raw={"cut_off": True, "partial_arguments": '{"objective": "在2048'})
    await s.on_event(FrontendEvent.handoff_event(rig.now, cut))
    await s.on_event(FrontendEvent(type="user_speech_stopped", t_ms=rig.now))
    await s.on_event(FrontendEvent.user_transcript(rig.now, "在2048那个窗口里，再加一个"))
    await rig.advance(600)
    await s.on_event(FrontendEvent(type="user_speech_started", t_ms=rig.now))
    await rig.advance(1000)
    await s.on_event(FrontendEvent(type="user_speech_stopped", t_ms=rig.now))
    await rig.advance(300)
    assert rig.ledger.latest() is None  # measured: the last stretch's transcript lands after the stop
    await s.on_event(FrontendEvent.user_transcript(rig.now, "加一个最高分记录。"))
    await rig.advance(2000)
    rec = rig.ledger.latest()
    assert rec is not None and "在2048那个窗口里" in rec.spec.objective and "最高分记录" in rec.spec.objective
    assert rig.rows("module", "cut_call_settled")[0]["call_id"] == "cut1"
    # the frontend calls again on the final transcript: its own call stands, the cut one is dropped
    await s.on_event(FrontendEvent(type="user_speech_started", t_ms=rig.now))
    await rig.advance(500)
    await s.on_event(FrontendEvent.handoff_event(rig.now, cut.model_copy(update={"call_id": "cut2"})))
    await s.on_event(FrontendEvent(type="user_speech_stopped", t_ms=rig.now))
    await s.on_event(FrontendEvent.user_transcript(rig.now, "再帮我查一下明天的天气"))
    await rig.call("spawn_task", objective="再帮我查一下明天的天气")
    await rig.advance(3000)
    assert rig.rows("module", "cut_call_settled")[-1]["dropped"] == "called_again"
    assert sum(1 for r in rig.ledger.all_records() if "天气" in r.spec.objective) == 1


async def test_a_task_the_fairness_cap_retires_stops_its_worker(rig_factory):
    rig = await rig_factory(answers={"control": "aside"}, scripts=[MockBackendScript(latency_ms=8000)])
    first = None
    for objective in ("weather in Paris", "flights to Tokyo", "price of gold", "news about Mars"):
        await rig.say(objective)
        await rig.call("spawn_task", objective=objective)
        first = first or rig.ledger.latest()
        await rig.advance(200)
    assert rig.ledger.get(first.task_id).status == "superseded" and len(rig.ledger.active_tasks()) == 3
    assert not [t for t in rig.session._bg if t.get_name() == f"worker:{first.task_id}v1" and not t.done()]
    await rig.advance(20_000)
    assert not [r for r in rig.rows("task", "commit") if r["task_id"] == first.task_id]
    assert len(delivered(rig)) == 3


async def test_a_hold_placed_while_a_result_waits_out_the_delivery_gap_keeps_it_unspoken(rig_factory):
    rig = await rig_factory(answers={"control": "aside"}, scripts=[MockBackendScript(latency_ms=2000)])
    session = rig.session
    plan = rig.harness.deliver.plan

    def plan_and_hold_on_replan(ctx, rec, *, waited_ms):
        # the re-plan after the gap runs with the delivery lock held; the user corrects the task then
        if session._delivery_lock.locked() and session._last_delivery_ms is not None and rec.status == "completed":
            rec.delivery_hold = True
        return plan(ctx, rec, waited_ms=waited_ms)

    rig.harness.deliver.plan = plan_and_hold_on_replan
    await rig.say("weather in Paris")
    await rig.call("spawn_task", objective="weather in Paris")
    await rig.call("spawn_task", objective="price of gold")
    await rig.advance(3000)
    held = [r for r in rig.ledger.all_records() if r.delivery_hold]
    assert len(held) == 1 and held[0].status == "completed"
    assert len(delivered(rig)) == 1 and rig.rows("task", "delivery_waiting")


async def test_a_request_builder_that_raises_fails_the_task_instead_of_stranding_it(rig_factory):
    rig = await rig_factory()

    def boom(ctx, spec):
        raise RuntimeError("bad skill card")

    rig.harness.worker.build_request = boom
    await rig.say("what is 17 times 23")
    await rig.call("spawn_task", objective="17 times 23")
    await rig.advance(5000)
    rec = rig.ledger.latest()
    assert rec.status == "failed" and rec.result.error.startswith("build_request_exception:RuntimeError")
    assert [c.payload.get("status") for c in delivered(rig)] == ["failed"]


async def test_an_exception_in_a_background_task_is_traced(rig_factory):
    rig = await rig_factory(scripts=[MockBackendScript(latency_ms=500)])

    def boom(ctx, rec, *, waited_ms):
        raise RuntimeError("deliver override bug")

    rig.harness.deliver.plan = boom
    await rig.say("what is 17 times 23")
    await rig.call("spawn_task", objective="17 times 23")
    await rig.advance(2000)
    rows = rig.rows("session", "background_error")
    assert rows and rows[0]["task"].startswith("deliver:") and "deliver override bug" in rows[0]["error"]


def test_a_backend_answer_without_content_is_an_error_not_the_word_none():
    from duplexagent.core.task import TaskSpec
    from duplexagent.harness import DEFAULT_GENOME, load_harness

    worker = load_harness(DEFAULT_GENOME).worker
    spec = TaskSpec(objective="weather in Paris")
    for content in (None, {"answer": "nothing speakable"}):
        result = worker.parse_response(spec, {"content": content}, 10)
        assert result.status == "error" and result.error == "empty_backend_answer" and result.spoken_answer == ""


def test_guard_refuses_a_payload_that_is_not_json():
    import pytest

    from duplexagent.core.capabilities import SIM
    from duplexagent.core.events import FrontendCommand
    from duplexagent.harness.guard import Guard, GuardViolation

    with pytest.raises(GuardViolation, match="JSON"):
        Guard(SIM).check(FrontendCommand.handoff_result("c1", {"spoken_answer": object()}, origin="deliver"))


def test_an_unvoiced_failure_is_re_injected_as_a_failure_not_an_empty_result():
    from types import SimpleNamespace

    from duplexagent.core.task import TaskRecord, TaskSpec, WorkerResult
    from duplexagent.harness import QWEN_REALTIME_GENOME
    from duplexagent.harness.base import Genome
    from duplexagent.harness.conductor import Conductor

    ctx = SimpleNamespace(capabilities=SimpleNamespace(response_request=True, mid_session_context_injection=True))
    spec = TaskSpec(task_id="t1", version=1, objective="做一个 2048 小游戏")
    failed = TaskRecord(spec=spec, status="failed", result=WorkerResult(task_id="t1", version=1, status="error", error="agent_exit_1"))
    (cmd,) = Conductor(Genome(QWEN_REALTIME_GENOME)).on_delivery_silent(ctx, failed, 9000)
    assert cmd.text.startswith("[TASK FAILED]") and "2048" in cmd.text

    done = TaskRecord(spec=spec, status="delivered", result=WorkerResult(task_id="t1", version=1, spoken_answer="做好了。"))
    (cmd,) = Conductor(Genome(QWEN_REALTIME_GENOME)).on_delivery_silent(ctx, done, 9000)
    assert cmd.text == "[TASK RESULT] 做好了。"
