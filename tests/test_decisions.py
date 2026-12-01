"""Decision layer: specs as a genome surface, gating, fallback, transports, tracing."""

from __future__ import annotations

import json

import pytest

from duplexagent.decisions import (
    CATALOG,
    Decider,
    DecisionEngine,
    LexicalTransport,
    NullTransport,
    ReplayTransport,
    ScriptedTransport,
    SpecError,
    TransportError,
    build_spec,
    load_specs,
    parse_decisions,
    validate_decisions_file,
)
from duplexagent.harness import DEFAULT_GENOME

CONTROL = {
    "type": "choice",
    "state": "Running:\n{running}\n\nUser:\n{user}",
    "instructions": "What happens to the running work?",
    "criteria": {"aside": "Unrelated.", "cancel": "Stops it, as in 'never mind'.", "refine": "Changes a detail."},
    "fallback": {"rules": [{"answer": "cancel", "contains": ["stop"], "max_words": 4}], "default": None},
}


def test_default_genome_specs_load_strictly():
    specs = load_specs(DEFAULT_GENOME, strict=True)
    assert {"intake.control", "intake.preempt", "intake.contradict", "intake.kind", "intake.named", "intake.targets", "worker.route", "worker.skill"} <= set(specs)
    # every declared decision the modules ask is in the catalog, and only uses fields the module fills
    for decision_id, spec in specs.items():
        assert decision_id in CATALOG
        assert set(spec.fields) <= set(CATALOG[decision_id].fields)


def test_extends_inherits_and_overrides():
    specs = load_specs(DEFAULT_GENOME, strict=True)
    control, preempt = specs["intake.control"], specs["intake.preempt"]
    assert preempt.instructions == control.instructions
    assert preempt.criteria == control.criteria
    assert preempt.rules != control.rules


def test_state_template_renders_fields_and_lists():
    spec = build_spec("intake.control", CONTROL)
    state = spec.render_state({"user": "  never   mind ", "running": ["weather in Paris", "build a game"]})
    assert state == "Running:\n- weather in Paris\n- build a game\n\nUser:\nnever mind"
    # an empty field leaves no dangling blank lines
    assert spec.render_state({"user": "hi", "running": []}) == "Running:\n\nUser:\nhi"


def test_examples_are_rendered_into_the_prompt():
    spec = build_spec("intake.control", {**CONTROL, "examples": [{"state": "scrap it", "answer": "cancel"}]})
    question = spec.question()
    assert 'Example: "scrap it" -> cancel' in question["instructions"]
    assert set(question["criteria"]) == {"aside", "cancel", "refine"}


@pytest.mark.parametrize(
    "bad, message",
    [
        ({**CONTROL, "state": "{nope}"}, "unknown fields"),
        ({**CONTROL, "state": "no placeholder"}, "names no field"),
        ({**CONTROL, "criteria": {**CONTROL["criteria"], "explode": "x"}}, "does not handle"),
        ({**CONTROL, "instructions": ""}, "instructions are empty"),
        ({**CONTROL, "min_confidence": 1.5}, "min_confidence"),
        ({**CONTROL, "fallback": {"rules": [{"answer": "cancel"}]}}, "needs starts_with"),
        ({**CONTROL, "fallback": {"rules": [{"answer": "nuke", "contains": ["x"]}]}}, "not one of"),
        ({**CONTROL, "fallback": {"rules": [{"answer": "cancel", "regex": ["("]}]}}, "bad regex"),
        ({**CONTROL, "examples": [{"state": "x", "answer": "nuke"}]}, "not one of"),
        ({**CONTROL, "type": "noul"}, "type is fixed"),
    ],
)
def test_strict_validation_rejects(bad, message):
    with pytest.raises(SpecError, match=message):
        build_spec("intake.control", bad, strict=True)


def test_validate_decisions_file_reports_problems():
    assert validate_decisions_file("intake", json.dumps({"decisions": {"control": CONTROL}})) == []
    problems = validate_decisions_file("intake", json.dumps({"decisions": {"control": {**CONTROL, "state": "{bogus}"}}}))
    assert problems and "unknown fields" in problems[0]
    assert "invalid JSON" in validate_decisions_file("intake", "{")[0]


def test_legacy_flat_layout_is_read():
    specs = parse_decisions("intake", {"control": {"type": "choice", "instructions": "x?", "criteria": {"aside": "a", "cancel": "b"}}, "named": {"instructions": "Which?", "latest": "none named"}})
    assert specs["intake.control"].state == "{user}"
    assert not specs["intake.control"].fallback_declared
    assert specs["intake.named"].extra["latest"] == "none named"


# --------------------------------------------------------------------------- #
# engine
# --------------------------------------------------------------------------- #


def _decider(transport, spec=CONTROL, rows=None):
    sink = (lambda *a, **k: rows.append({"t_ms": a[0], "stream": a[1], "kind": a[2], **k})) if rows is not None else None
    return Decider(DecisionEngine(transport), {"intake.control": build_spec("intake.control", spec)}, sink=sink, now_ms=lambda: 42)


def test_confident_answer_is_kept_and_cached():
    transport = ScriptedTransport({"control": {"choice": "refine", "confidence": 0.9}})
    d = _decider(transport)
    v = d.ask("intake.control", user="make it three", running=["book a table"])
    assert (v.value, v.source, v.kept, v.reason) == ("refine", "jev", True, "kept")
    again = d.ask("intake.control", user="make it three", running=["book a table"])
    assert again.source == "cache" and again.value == "refine"
    assert len(transport.calls) == 1


def test_low_confidence_is_gated_and_falls_back_to_rules():
    d = _decider(ScriptedTransport({"control": {"choice": "refine", "confidence": 0.2}}))
    v = d.ask("intake.control", user="please stop", running=[])
    assert v.model_answer == "refine" and not v.kept
    assert (v.value, v.source, v.reason) == ("cancel", "fallback", "below_gate>rule:0")
    # no rule fires and there is no default: no decision
    v = d.ask("intake.control", user="tell me a joke about stopping distances please", running=[])
    assert v.value is None and v.source == "none"


def test_unknown_choice_is_dropped():
    d = _decider(ScriptedTransport({"control": {"choice": "banana", "confidence": 0.99}}))
    v = d.ask("intake.control", user="hello", running=[])
    assert v.value is None and v.reason == "unknown"


def test_noul_margin():
    spec = {"type": "noul", "state": "{call} / {user}", "instructions": "Contradiction?", "margin": 0.3}
    for p, expected in [(0.95, True), (0.05, False), (0.6, None)]:
        d = Decider(DecisionEngine(ScriptedTransport({"contradict": {"noul": p}})), {"intake.contradict": build_spec("intake.contradict", spec)})
        assert d.ask("intake.contradict", call="a", user="b").value is expected


def test_breaker_opens_on_network_failure_only():
    class Down:
        name, blocking, n = "down", False, 0

        def ask(self, state, questions, *, timeout_s=None):
            self.n += 1
            raise TransportError("TimeoutError", trip=True)

    t = Down()
    d = _decider(t)
    # one slow answer is not an outage; two in a row mute the endpoint
    assert d.ask("intake.control", user="one", running=[]).reason == "TimeoutError"
    assert d.ask("intake.control", user="two", running=[]).reason == "TimeoutError"
    assert d.ask("intake.control", user="three", running=[]).reason == "muted"
    assert t.n == 2

    class BadRequest(Down):
        def ask(self, state, questions, *, timeout_s=None):
            self.n += 1
            raise TransportError("http_400")

    t = BadRequest()
    d = _decider(t)
    d.ask("intake.control", user="one", running=[])
    d.ask("intake.control", user="two", running=[])
    assert t.n == 2  # a rejected request does not mute the endpoint


def test_disabled_spec_and_null_transport_take_the_fallback():
    d = _decider(ScriptedTransport({"control": "refine"}), {**CONTROL, "enabled": False})
    assert d.ask("intake.control", user="stop", running=[]).reason == "disabled>rule:0"
    d = _decider(NullTransport())
    v = d.ask("intake.control", user="stop it", running=[])
    assert (v.value, v.source) == ("cancel", "fallback")


def test_every_ask_writes_one_attributed_trace_row():
    rows: list[dict] = []
    d = _decider(ScriptedTransport({"control": {"choice": "refine", "confidence": 0.2}}), rows=rows)
    d.ask("intake.control", user="please stop", running=["search flights"], ref={"call_id": "c1"})
    assert len(rows) == 1
    row = rows[0]
    assert (row["stream"], row["kind"], row["module"], row["decision"]) == ("jev", "decision", "intake", "intake.control")
    assert row["choice"] == "refine" and row["kept"] is False and row["value"] == "cancel" and row["source"] == "fallback"
    assert "search flights" in row["state"] and row["call_id"] == "c1" and row["digest"]


def test_dynamic_options_and_builtin_default():
    transport = ScriptedTransport({"named": {"choice": "t2", "confidence": 0.8}})
    d = Decider(DecisionEngine(transport))
    default = {"type": "choice", "state": "{user}", "instructions": "Which task?", "criteria": {"latest": "none named"}}
    v = d.ask("intake.named", default=default, options={"t1": "weather in Paris", "t2": "build a game"}, user="cancel the game", tasks=[])
    assert v.value == "t2"
    assert set(transport.calls[0]["questions"]["named"]["criteria"]) == {"latest", "t1", "t2"}


def test_spec_without_fallback_key_keeps_the_module_builtin():
    genome_spec = build_spec("intake.control", {k: v for k, v in CONTROL.items() if k != "fallback"})
    d = Decider(DecisionEngine(NullTransport()), {"intake.control": genome_spec})
    v = d.ask("intake.control", default=CONTROL, user="stop", running=[])
    assert v.value == "cancel"
    # "fallback": {} declares that there is none
    d = Decider(DecisionEngine(NullTransport()), {"intake.control": build_spec("intake.control", {**CONTROL, "fallback": {}})})
    assert d.ask("intake.control", default=CONTROL, user="stop", running=[]).value is None


# --------------------------------------------------------------------------- #
# transports
# --------------------------------------------------------------------------- #


def test_lexical_answers_only_from_the_spec_words():
    d = _decider(LexicalTransport())
    # the criterion quotes 'never mind'
    assert d.ask("intake.control", user="oh never mind then", running=[]).value == "cancel"
    # nothing in the spec speaks to this: it abstains (and no rule fires)
    assert d.ask("intake.control", user="what about tomorrow instead", running=[]).value is None
    # a worked example is evidence
    d = _decider(LexicalTransport(), {**CONTROL, "examples": [{"state": "what about tomorrow instead", "answer": "refine"}]})
    assert d.ask("intake.control", user="what about tomorrow instead", running=[]).value == "refine"


def test_replay_records_then_replays_offline(tmp_path):
    cassette = tmp_path / "tape.jsonl"
    inner = ScriptedTransport({"control": {"choice": "refine", "confidence": 0.9}})
    first = ReplayTransport(cassette, inner)
    spec = build_spec("intake.control", CONTROL)
    question = {"control": spec.question()}
    assert first.ask("state one", question)["control"]["choice"] == "refine"
    assert (first.hits, first.misses) == (0, 1)
    # a fresh transport with no inner model replays the tape and abstains on a miss
    offline = ReplayTransport(cassette)
    assert offline.blocking is False
    assert offline.ask("state one", question)["control"]["choice"] == "refine"
    with pytest.raises(TransportError, match="cassette_miss"):
        offline.ask("state two", question)
    # a reworded question is a different key: an edited surface is never answered from a stale tape
    reworded = {"control": build_spec("intake.control", {**CONTROL, "instructions": "Different wording?"}).question()}
    with pytest.raises(TransportError, match="cassette_miss"):
        offline.ask("state one", reworded)


@pytest.mark.parametrize(
    ("objective", "route"),
    [("帮我写一个 Python 脚本统计单词", "agent"), ("build me a snake game as a web page", "agent"), ("明天上海天气怎么样", "llm"), ("what is 17 percent of 2340", "llm")],
)
def test_builtin_route_sends_software_work_to_an_agent_without_a_decision_model(objective, route):
    from duplexagent.harness.worker import Worker

    verdict = Decider(DecisionEngine(NullTransport())).ask("worker.route", default=Worker._ROUTE_DEFAULT, objective=objective, kind="action")
    assert verdict.value == route and verdict.source == "fallback"


class _Refusing:
    name = "refusing"
    blocking = False

    def __init__(self):
        self.calls = 0

    def ask(self, state, questions, *, timeout_s=None):
        self.calls += 1
        raise TransportError("http_403", detail="This model is not available in your region.")


def test_a_lasting_transport_failure_is_logged_once_with_the_services_words(caplog):
    transport = _Refusing()
    engine = DecisionEngine(transport)
    spec = build_spec("intake.control", CONTROL)
    with caplog.at_level("WARNING", logger="duplexagent.decisions"):
        for _ in range(3):
            assert engine.decide(spec, {"running": "a game", "user": "stop"}).source == "fallback"
    warnings = [r for r in caplog.records if r.name == "duplexagent.decisions"]
    assert transport.calls == 3 and len(warnings) == 1
    assert "not available in your region" in warnings[0].getMessage() and "DUPLEXAGENT_PROXY" in warnings[0].getMessage()
