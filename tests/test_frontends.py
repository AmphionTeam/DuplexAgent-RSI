"""Realtime adapter: wire events -> FrontendEvent, and the session each dialect sends."""

from __future__ import annotations

import json

import pytest

from duplexagent.core.events import FrontendCommand
from duplexagent.frontends.realtime import RealtimeFrontend, ga_session


class FakeSocket:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def close(self):
        pass


def frontend(dialect="openai", **kw) -> RealtimeFrontend:
    fe = RealtimeFrontend(dialect=dialect, api_key="k", **kw)
    fe._ws = FakeSocket()
    return fe


def types(events):
    return [e.type for e in events]


def test_user_turn_events():
    fe = frontend()
    assert types(fe.translate({"type": "input_audio_buffer.speech_started"}, 10)) == ["user_speech_started"]
    part = fe.translate({"type": "conversation.item.input_audio_transcription.delta", "delta": "what is "}, 20)
    assert part[0].type == "user_transcript" and not part[0].final and part[0].text == "what is "
    assert types(fe.translate({"type": "input_audio_buffer.speech_stopped"}, 30)) == ["user_speech_stopped"]
    done = fe.translate({"type": "conversation.item.input_audio_transcription.completed", "transcript": "what is the weather"}, 40)
    assert done[0].final and done[0].text == "what is the weather"


@pytest.mark.parametrize("prefix", ["response.output_audio_transcript", "response.audio_transcript"])
def test_agent_speech_in_ga_and_beta_event_names(prefix):
    fe = frontend()
    fe.translate({"type": "response.created"}, 0)
    first = fe.translate({"type": f"{prefix}.delta", "delta": "On "}, 10)
    assert types(first) == ["agent_speech_started", "agent_transcript"]
    fe.translate({"type": f"{prefix}.delta", "delta": "it."}, 20)
    done = fe.translate({"type": f"{prefix}.done", "transcript": "On it."}, 30)
    assert done[0].final and done[0].text == "On it."
    end = fe.translate({"type": "response.done", "response": {"status": "completed"}}, 40)
    assert [(e.type, e.reason) for e in end] == [("agent_speech_stopped", "completed"), ("agent_response_done", "completed")]


def test_barge_in_is_an_interrupted_stop():
    fe = frontend()
    fe.translate({"type": "response.output_audio_transcript.delta", "delta": "The answer"}, 10)
    end = fe.translate({"type": "response.done", "response": {"status": "cancelled"}}, 20)
    assert end[0].type == "agent_speech_stopped" and end[0].reason == "interrupted"


def test_function_call_named_on_done():
    fe = frontend()
    out = fe.translate({"type": "response.function_call_arguments.done", "call_id": "c1", "name": "spawn_task", "arguments": "{\"objective\": \"x\"}"}, 5)
    assert types(out) == ["agent_handoff"] and out[0].handoff.name == "spawn_task" and out[0].handoff.call_id == "c1"
    # the same call reported again at response.done is not a second handoff
    again = fe.translate({"type": "response.done", "response": {"status": "completed", "output": [{"type": "function_call", "call_id": "c1", "name": "spawn_task", "arguments": "{}"}]}}, 9)
    assert "agent_handoff" not in types(again)


def test_function_call_name_recovered_when_done_omits_it():
    """The beta interface sends the name only on the item that opens the call."""
    fe = frontend(api="beta")
    opened = fe.translate({"type": "response.output_item.added", "item": {"type": "function_call", "id": "item_1", "call_id": "c2", "name": "refine_task", "arguments": ""}}, 1)
    assert types(opened) == ["agent_handoff_partial"]
    fe.translate({"type": "response.function_call_arguments.delta", "call_id": "c2", "delta": "{\"objective\":"}, 2)
    out = fe.translate({"type": "response.function_call_arguments.done", "call_id": "c2", "item_id": "item_1", "arguments": "{\"objective\": \"make it London\"}"}, 3)
    assert out[0].type == "agent_handoff" and out[0].handoff.name == "refine_task"


def test_nameless_call_waits_for_the_whole_item():
    fe = frontend()
    assert fe.translate({"type": "response.function_call_arguments.done", "call_id": "c3", "arguments": "{}"}, 1) == []
    out = fe.translate({"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "c3", "name": "cancel_task", "arguments": "{}"}}, 2)
    assert out[0].type == "agent_handoff" and out[0].handoff.name == "cancel_task"


def test_error_and_unknown_events():
    fe = frontend()
    assert types(fe.translate({"type": "error", "error": {"message": "bad"}}, 1)) == ["session_error"]
    assert fe.translate({"type": "rate_limits.updated"}, 2) == []
    assert types(fe.translate({"type": "session.updated"}, 3)) == ["session_ready"]


def test_ga_session_shape():
    flat = {"instructions": "I", "tools": [{"type": "function", "name": "spawn_task"}], "tool_choice": "auto", "modalities": ["text", "audio"], "input_audio_format": "pcm16", "output_audio_format": "pcm16", "input_audio_transcription": {"model": "t"}, "turn_detection": {"type": "semantic_vad", "eagerness": "low"}, "voice": "marin"}
    ga = ga_session(flat, model="gpt-realtime")
    assert ga["type"] == "realtime" and ga["model"] == "gpt-realtime" and ga["output_modalities"] == ["audio"]
    assert ga["audio"]["input"] == {"format": {"type": "audio/pcm", "rate": 24000}, "transcription": {"model": "t"}, "turn_detection": {"type": "semantic_vad", "eagerness": "low"}}
    assert ga["audio"]["output"] == {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "marin"}
    assert ga["instructions"] == "I" and ga["tool_choice"] == "auto" and ga["tools"] == flat["tools"]
    for gone in ("modalities", "input_audio_format", "output_audio_format", "voice", "turn_detection", "input_audio_transcription"):
        assert gone not in ga
    assert flat["voice"] == "marin"  # the input is not mutated


async def configure(fe, **params):
    await fe.send(FrontendCommand.configure("be brief", [{"type": "function", "name": "spawn_task"}], "auto", session_params=params))
    return fe._ws.sent[-1]["session"]


async def test_openai_ga_is_the_default_and_takes_session_params():
    fe = frontend(model="gpt-realtime", voice="marin")
    session = await configure(fe, turn_detection={"type": "semantic_vad", "eagerness": "low"}, bogus=1)
    assert session["type"] == "realtime" and session["audio"]["input"]["turn_detection"] == {"type": "semantic_vad", "eagerness": "low"}
    assert session["audio"]["output"]["voice"] == "marin" and "turn_detection" not in session
    assert fe.rejected_session_params == ["bogus"]


async def test_openai_beta_keeps_the_flat_shape():
    fe = frontend(api="beta", model="gpt-4o-realtime-preview")
    session = await configure(fe)
    assert "type" not in session and session["input_audio_format"] == "pcm16" and session["turn_detection"] == {"type": "server_vad"}


async def test_qwen_session_and_result_injection():
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    session = await configure(fe)
    assert session["input_audio_format"] == "pcm" and session["turn_detection"] == {"type": "smart_turn"} and "type" not in session
    await fe.send(FrontendCommand.handoff_result("c1", {"status": "accepted"}, origin="hold"))
    item, response = fe._ws.sent[-2], fe._ws.sent[-1]
    assert item["item"] == {"type": "function_call_output", "call_id": "c1", "output": json.dumps({"status": "accepted"}, ensure_ascii=False)}
    assert response["type"] == "response.create"
    # a second request while a response is open is held, not sent
    await fe.send(FrontendCommand.request_response("say hi", origin="conductor"))
    assert fe._ws.sent[-1] is response and fe.n_response_deferred == 1


async def test_two_calls_of_one_tool_in_one_response_are_answered_once():
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    await configure(fe)
    for cid in ("s1", "s2"):
        fe.translate({"type": "response.function_call_arguments.done", "response_id": "r1", "call_id": cid, "name": "task_status", "arguments": "{}"}, 0)
    fe.translate({"type": "response.done", "response": {"status": "completed"}}, 0)
    for cid in ("s1", "s2"):
        await fe.send(FrontendCommand.handoff_result(cid, {"status": "running"}, origin="hold"))
    creates = [e for e in fe._ws.sent if e["type"] == "response.create"]
    outputs = [e for e in fe._ws.sent if e.get("item", {}).get("type") == "function_call_output"]
    assert len(outputs) == 2 and len(creates) == 1 and fe.n_response_coalesced == 1 and not fe._pending_responses


async def test_a_result_drops_an_acknowledgement_that_has_not_been_sent():
    """Measured: the acceptance receipt and the result were spoken as one reply, and
    "do not state the result" won, so the user heard the acknowledgement only."""
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    await configure(fe)
    fe._response_active = True
    await fe.send(FrontendCommand.handoff_result("c1", {"status": "accepted", "note": "ack"}, origin="hold"))
    await fe.send(FrontendCommand.inject_context("[TASK RESULT] 17% of 2340 is 397.8.", "tool", origin="deliver"))
    assert [e.get("_kind") for e in fe._pending_responses] == ["result"]
    fe._response_active = False
    await fe._flush_pending_response()
    create = fe._ws.sent[-1]
    assert create["type"] == "response.create" and "_kind" not in create and "_item" not in create


async def test_a_result_and_a_status_reply_waiting_together_get_one_response():
    """Measured: a delivered result and a task_status reply queued behind the same response;
    each got its own response.create and the second repeated the first's update."""
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    await configure(fe)
    await fe.send(FrontendCommand.request_response("say hi", origin="conductor"))
    fe.translate({"type": "response.created"}, 0)
    fe.translate({"type": "response.function_call_arguments.done", "response_id": "r1", "call_id": "s1", "name": "task_status", "arguments": "{}"}, 0)
    await fe.send(FrontendCommand.inject_context("[TASK RESULT] the course plan is ready", role="system", origin="deliver"))
    await fe.send(FrontendCommand.handoff_result("s1", {"status": "running"}, origin="hold"))
    fe.translate({"type": "response.output_audio_transcript.delta", "delta": "hi"}, 10)
    fe.translate({"type": "response.done", "response": {"status": "completed"}}, 20)
    n = len(fe._ws.sent)
    await fe._flush_pending_response()
    creates = [e for e in fe._ws.sent[n:] if e["type"] == "response.create"]
    assert len(creates) == 1 and not fe._pending_responses and fe.n_response_coalesced == 1
    assert "tool_choice" not in creates[0].get("response", {}) and "_item" not in creates[0]


async def test_a_reply_the_server_already_started_is_not_asked_for_again():
    """The user was speaking when the status reply came; the server's own response after they
    stopped saw it, so the queued request would make it say the same thing twice."""
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    await configure(fe)
    fe.translate({"type": "input_audio_buffer.speech_started"}, 0)
    await fe.send(FrontendCommand.handoff_result("s1", {"status": "running"}, origin="hold"))
    assert len(fe._pending_responses) == 1
    fe.translate({"type": "input_audio_buffer.speech_stopped"}, 10)
    fe.translate({"type": "response.created"}, 20)  # server VAD, not ours
    fe.translate({"type": "response.output_audio_transcript.delta", "delta": "still going"}, 30)
    fe.translate({"type": "response.done", "response": {"status": "completed"}}, 40)
    n = len(fe._ws.sent)
    await fe._flush_pending_response()
    assert not [e for e in fe._ws.sent[n:] if e["type"] == "response.create"] and not fe._pending_responses
    # one cut before it said a word covered nothing: the next request still goes out
    fe.translate({"type": "input_audio_buffer.speech_started"}, 50)
    await fe.send(FrontendCommand.handoff_result("s2", {"status": "running"}, origin="hold"))
    fe.translate({"type": "input_audio_buffer.speech_stopped"}, 60)
    fe.translate({"type": "response.created"}, 70)
    fe.translate({"type": "response.done", "response": {"status": "cancelled"}}, 80)
    await fe._flush_pending_response()
    assert fe._ws.sent[-1]["type"] == "response.create"


def test_a_call_cut_off_with_its_response_keeps_no_fragment():
    fe = frontend("qwen", model="qwen-audio-3.0-realtime-flash")
    cut = {"type": "function_call", "call_id": "c9", "name": "spawn_task", "arguments": '{"objective": "在2048'}
    whole = {"type": "function_call", "call_id": "c10", "name": "task_status", "arguments": "{}"}
    evs = fe.translate({"type": "response.done", "response": {"status": "cancelled", "output": [cut, whole]}}, 0)
    calls = {e.handoff.call_id: e.handoff for e in evs if e.type == "agent_handoff"}
    assert set(calls) == {"c9", "c10"} and calls["c9"].raw["cut_off"] and calls["c9"].arguments == {} and not calls["c10"].raw.get("cut_off")


def test_bad_api_name_is_rejected():
    with pytest.raises(ValueError):
        RealtimeFrontend(dialect="openai", api="v3")


# --------------------------------------------------------------------------- #
# providers: StepFun, Gemini Live, the provider table
# --------------------------------------------------------------------------- #
def test_provider_table_selects_by_name_and_alias(monkeypatch):
    from duplexagent.frontends.providers import PROVIDERS, provider_name, realtime_args

    assert set(PROVIDERS) == {"qwen", "openai", "stepfun", "gemini"}
    monkeypatch.setenv("DUPLEXAGENT_FRONTEND", "google")
    assert provider_name() == "gemini"
    assert provider_name("gpt") == "openai"
    with pytest.raises(ValueError):
        provider_name("voicechat")
    args = realtime_args("stepfun", api_key="k")
    assert args["dialect"] == "stepfun" and args["audio_rate"] == 24000 and args["model"]
    assert realtime_args("gemini", api_key="k")["audio_rate"] == 16000


@pytest.mark.asyncio
async def test_stepfun_sends_instructions_as_a_user_item():
    fe = frontend("stepfun")
    await fe.send(FrontendCommand(type="configure", instructions="be brief", tools=[{"type": "function", "name": "spawn_task", "parameters": {}}]))
    session = fe._ws.sent[0]["session"]
    assert session["input_audio_format"] == "pcm16" and session["turn_detection"] == {"type": "server_vad"}
    assert "tool_choice" not in session
    await fe.send(FrontendCommand(type="inject_context", text="result: 42", origin="deliver", instructions="Tell the user."))
    sent = fe._ws.sent[1:]
    assert sent[0]["item"]["role"] == "user" and sent[0]["item"]["content"][0]["text"] == "result: 42"
    assert sent[1]["item"]["content"][0]["text"] == "Tell the user."
    assert sent[2] == {"type": "response.create", "response": {"modalities": ["text", "audio"]}, "event_id": sent[2]["event_id"]}


def test_stepfun_cancelled_response_closes_the_utterance():
    fe = frontend("stepfun")
    fe.translate({"type": "response.created", "response": {"id": "r1"}}, 0)
    fe.translate({"type": "response.audio_transcript.delta", "delta": "hi"}, 10)
    out = fe.translate({"type": "response.cancelled", "response": {"id": "r1"}}, 20)
    stop = [e for e in out if e.type == "agent_speech_stopped"]
    assert stop and stop[0].reason == "interrupted"


@pytest.mark.asyncio
async def test_gemini_setup_audio_and_tool_response_on_the_wire():
    fe = frontend("gemini", model="gemini-3.8-live", audio_rate=16000)
    await fe.send(FrontendCommand(type="configure", instructions="be brief", tools=[{"type": "function", "name": "spawn_task", "description": "d", "parameters": {"type": "object"}}]))
    setup = fe._ws.sent[0]["setup"]
    assert setup["model"] == "models/gemini-3.8-live"
    assert setup["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert setup["tools"][0]["functionDeclarations"][0]["name"] == "spawn_task"
    await fe.send(FrontendCommand(type="configure", instructions="again"))
    assert len(fe._ws.sent) == 1  # setup cannot change mid-session
    await fe.send_audio(b"\x00\x00" * 160)
    assert len(fe._ws.sent) == 1  # audio waits for setupComplete
    fe._ingest({"setupComplete": {}})
    await fe.send_audio(b"\x00\x00" * 160)
    assert fe._ws.sent[1]["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000"
    events = [e for m in [{"toolCall": {"functionCalls": [{"id": "c1", "name": "spawn_task", "args": {"objective": "weather"}}]}}] for e in fe._ingest(m)]
    calls = [e for e in events if e.type == "agent_handoff"]
    assert calls and calls[0].handoff.name == "spawn_task" and calls[0].handoff.call_id == "c1"
    await fe.send(FrontendCommand(type="handoff_result", call_id="c1", payload={"status": "accepted"}))
    resp = fe._ws.sent[-1]["toolResponse"]["functionResponses"][0]
    assert resp == {"id": "c1", "name": "spawn_task", "response": {"status": "accepted"}}
    await fe.send(FrontendCommand(type="interrupt"))
    assert "toolResponse" in fe._ws.sent[-1]  # no cancel message exists


def test_gemini_server_content_becomes_turns_and_speech():
    import base64

    fe = frontend("gemini")
    assert types(fe._ingest({"setupComplete": {}})) == ["session_ready"]
    heard = fe._ingest({"serverContent": {"inputTranscription": {"text": "明天天气"}}})
    assert types(heard)[:2] == ["user_speech_started", "user_transcript"]
    audio = base64.b64encode(b"\x10\x00" * 240).decode()
    spoke = fe._ingest({"serverContent": {"modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": audio}}]}, "outputTranscription": {"text": "晴"}}})
    assert "user_speech_stopped" in types(spoke) and "agent_speech_started" in types(spoke)
    assert any(e.type == "user_transcript" and e.final and e.text == "明天天气" for e in spoke)
    assert fe.audio_out.qsize() == 1
    done = fe._ingest({"serverContent": {"turnComplete": True}})
    assert any(e.type == "agent_transcript" and e.final and e.text == "晴" for e in done)
    assert [e.reason for e in done if e.type == "agent_speech_stopped"] == ["completed"]


async def test_connect_url_headers_and_proxy(monkeypatch):
    from types import SimpleNamespace

    from duplexagent.frontends import realtime

    calls = []

    async def connect(url, **kw):
        calls.append((url, kw))
        return FakeSocket()

    monkeypatch.setattr(realtime, "websockets", SimpleNamespace(connect=connect))
    for k in ("DUPLEXAGENT_WS_PING_INTERVAL", "DUPLEXAGENT_WS_PING_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)
    await RealtimeFrontend(dialect="openai", api_key="k", model="gpt-realtime", url="wss://host/openai/realtime?api-version=1").connect()
    url, kw = calls[-1]
    assert url == "wss://host/openai/realtime?api-version=1&model=gpt-realtime"
    assert kw["additional_headers"] == {"Authorization": "Bearer k"} and "proxy" not in kw
    await RealtimeFrontend(dialect="qwen", api_key="k", model="qwen-audio-3.0-realtime-flash").connect()
    url, kw = calls[-1]
    assert url.endswith("/realtime?model=qwen-audio-3.0-realtime-flash") and kw["proxy"] is None and kw["ping_interval"] is None
    await RealtimeFrontend(dialect="gemini", api_key="g", model="gemini-3.8-live").connect()
    url, kw = calls[-1]
    assert url.endswith("BidiGenerateContent?key=g") and "additional_headers" not in kw


class _Clock:
    def __init__(self):
        self.t = 0

    def now_ms(self):
        return self.t


async def test_user_audio_waits_for_the_first_session_update_to_be_acknowledged():
    clock = _Clock()
    fe = frontend("qwen", clock=clock)
    await fe.send(FrontendCommand.configure("I", []))
    await fe.send_audio(b"\x01\x00")
    await fe.send_audio(b"\x02\x00")
    appends = lambda: [e["audio"] for e in fe._ws.sent if e["type"] == "input_audio_buffer.append"]  # noqa: E731
    assert appends() == []
    fe.translate({"type": "session.updated"}, 1500)
    await fe.send_audio(b"\x03\x00")
    assert appends() == ["AQA="]  # the oldest held frame; the rest stays queued so it plays at frame rate
    assert fe.audio_backlog_ms() == 160


async def test_held_audio_is_released_when_the_update_is_never_acknowledged():
    clock = _Clock()
    fe = frontend("qwen", clock=clock)
    await fe.send(FrontendCommand.configure("I", []))
    await fe.send_audio(b"\x01\x00")
    clock.t = fe._HOLD_AUDIO_MS
    await fe.send_audio(b"\x02\x00")
    assert sum(e["type"] == "input_audio_buffer.append" for e in fe._ws.sent) == 1
    await fe.send_audio(b"\x03\x00")
    assert sum(e["type"] == "input_audio_buffer.append" for e in fe._ws.sent) == 2
