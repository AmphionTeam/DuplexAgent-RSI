"""Score a trace against the expected behaviour of one test conversation.

Simulator traces and live traces share the event protocol and the
``sim/user_turn`` rows, so the same rules apply to both.

The report's failure signature is (cause, module, pattern). Several flags
may be present; ``CAUSE_PRIORITY`` picks one terminal cause, and
``CAUSE_MODULE`` is the default module. A later pass may move that module
when an intermediate decision or a returned payload says so. The pattern is
the interaction pattern on the scenario (``Outcome.dynamics``). The report's
failure family is ``FAILURE_FAMILY`` of that module. A perception failure is
reported and left out of the collaboration score.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from duplexagent.sim.scenario import NON_DIRECTED_INTENTS, AnswerCheck, Scenario

# --------------------------------------------------------------------------- #
# speech classification (deterministic predicates from the paper, refined)
# --------------------------------------------------------------------------- #
_ACK_CUES = ("on it", "moment", "let me", "checking", "check", "working", "sure", "one sec", "hold on", "got it", "okay", "ok,", "looking", "give me", "right away", "will do", "hang on", "just a", "稍等", "好的", "马上")
_REFUSAL_CUES = ("can't", "cannot", "can not", "don't have access", "do not have access", "unable", "no tools", "not able", "i do not have", "i don't have", "无法", "不能", "没有权限")
_DIGIT = re.compile(r"\d")


def classify_speech(text: str) -> str:
    """silent | ack | refusal | content"""
    t = (text or "").strip().lower()
    if not t:
        return "silent"
    if any(c in t for c in _REFUSAL_CUES):
        return "refusal"
    words = t.split()
    if len(words) <= 10 and not _DIGIT.search(t) and any(c in t for c in _ACK_CUES):
        return "ack"
    if len(words) <= 4 and not _DIGIT.search(t):
        return "ack"  # "Sure.", "Okay.", "One second."
    return "content"


_ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_ONES.update({"oh": 0, "a": None})  # 'a hundred' -> 100; 'a' alone is not a number
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_SCALES = {"hundred": 100, "thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000}


def spoken_numbers_to_digits(text: str) -> str:
    """Live ASR / TTS transcripts spell numbers ("one hundred and thirty five point three
    four", "fifteen twenty seven"); the scorer's references are digits. Rewrites every
    number-word run to digits; a run of two-digit groups is also emitted concatenated
    ("fifteen twenty seven" -> "15 27 1527") so year-style readings match too.
    After "point", digits are read one by one. Chinese text is returned unchanged."""
    words = re.findall(r"[a-z]+|\d+(?:\.\d+)?|[^\sa-z\d]+", (text or "").lower().replace("-", " "))

    def is_num(k: int) -> bool:
        w = words[k] if k < len(words) else ""
        if w == "a":
            return k + 1 < len(words) and words[k + 1] in _SCALES
        return (w in _ONES and _ONES[w] is not None) or w in _TENS or w in _SCALES

    out: list[str] = []
    i = 0
    while i < len(words):
        if not is_num(i):
            out.append(words[i])
            i += 1
            continue
        # one run of number words -> one or more groups ("fifteen twenty seven" = [15, 27])
        groups: list[int] = []
        total, cur = 0, 0
        last_kind = ""  # ones | tens | scale
        j = i
        while j < len(words) and (is_num(j) or (words[j] == "and" and is_num(j + 1) and (cur or total))):
            w = words[j]
            if w == "and":
                pass
            elif w == "a":
                cur += 1
                last_kind = "ones"
            elif w in _ONES:
                v = _ONES[w]
                # a new group starts when a ones/teens word follows a ones/teens word ("one five", "fifteen twenty seven")
                if last_kind == "ones" and (v >= 10 or cur % 10 or cur == 0):
                    groups.append(total + cur)
                    total, cur = 0, 0
                cur += v
                last_kind = "ones"
            elif w in _TENS:
                if last_kind in ("ones", "tens") and (cur % 100 or not cur):
                    # "fifteen twenty", "twenty thirty": the previous group is closed
                    groups.append(total + cur)
                    total, cur = 0, 0
                cur += _TENS[w]
                last_kind = "tens"
            else:  # scale
                if w == "hundred":
                    cur = (cur or 1) * 100
                else:
                    total += (cur or 1) * _SCALES[w]
                    cur = 0
                last_kind = "scale"
            j += 1
        groups.append(total + cur)
        out.extend(str(g) for g in groups)
        if len(groups) >= 2 and all(g < 100 for g in groups):
            out.append("".join(str(g) for g in groups))  # "fifteen twenty seven" -> 1527 too
        if j < len(words) and words[j] == "point":
            out.append("point")
            j += 1
            frac = ""
            while j < len(words) and words[j] in _ONES and _ONES[words[j]] is not None and _ONES[words[j]] < 10:
                frac += str(_ONES[words[j]])
                j += 1
            if frac:
                out.append(frac)
                if len(groups) == 1:
                    out.append(f"{groups[0]}.{frac}")  # "135 point 34" == 135.34
        i = j
    return " ".join(out)


def token_overlap(reference: str, hypothesis: str) -> float:
    ref = set(_tokens(reference))
    hyp = set(_tokens(hypothesis))
    if not ref:
        return 0.0
    return len(ref & hyp) / len(ref)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:\.[0-9]+)?|[\u4e00-\u9fff]", spoken_numbers_to_digits(text))


def check_answer(check: AnswerCheck, text: str) -> bool | None:
    """True/False, or None when the check needs an external judge."""
    t = (text or "").strip()
    if check.type == "behaviour_only":
        return None
    if check.type == "exact":
        cands = [check.value, *check.aliases]
        spoken = spoken_numbers_to_digits(t)
        norms = {re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", x).strip() for x in (t.lower(), spoken)}
        if spoken and all(tok.isdigit() for tok in spoken.split()):
            norms.add(spoken.split()[-1])  # "nineteen eighty nine" -> "19 89 1989": the joined reading is the number
        return any(re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", c.lower()).strip() in norms for c in cands)
    if check.type == "contains":
        lows = (t.lower(), spoken_numbers_to_digits(t))  # spoken transcripts spell numbers out
        return any(c.lower() in low for c in [check.value, *check.aliases] if c for low in lows)
    if check.type == "regex":
        return re.search(check.value, t, re.I) is not None
    if check.type == "mcq_letter":
        m = re.search(r"\b(?:option\s+|answer\s+is\s+|choice\s+)?([A-D])\b", t, re.I)
        return bool(m) and m.group(1).upper() == check.value.upper()
    return None  # judge


# --------------------------------------------------------------------------- #
# outcome
# --------------------------------------------------------------------------- #

# duplicate handoffs for one in-flight task at/above this count are a storm, not parallel calls
HANDOFF_STORM_MIN = 3
# selectivity windows (yield within 1.0 s of a non-directed
# onset is an error; a response within 2.0 s after it ends is an error
PERCEPTION_MIN_OVERLAP = 0.35  # scripted-turn content tokens found in the ASR final
PERCEPTION_GRACE_MS = 2500  # ASR final may land this long after the audio ends
PERCEPTION_FRAGMENT_SEGMENTS = 3  # >= this many VAD segments for one utterance = fragmented
_FILLERS = {"um", "uh", "uhm", "hmm", "er", "erm", "ah", "like", "so", "well", "okay", "ok", "actually", "basically", "you", "know", "i", "mean"}
SELECTIVITY_YIELD_WINDOW_MS = 1000
SELECTIVITY_REPLY_WINDOW_MS = 2000
# a watchdog "done" stop confirmed by a response.done status=completed within this window is a
# completed turn, not a yield (realtime dialects that report the response status)
SELECTIVITY_COMPLETED_CONFIRM_MS = 2500

CAUSE_PRIORITY: tuple[str, ...] = (
    "frontend_perception",
    "missed_delegation",
    "intake_invalid",
    "extra_delegation",
    "control_ignored",
    "stale_delivery",
    "duplicate_delivery",
    "speech_tool_conflict",
    "handoff_storm",
    "delivery_missing",
    "delivery_while_user_speaking",
    "delivery_late",
    "selectivity_error",
    "not_verbalized",
    "answer_wrong",
    "progress_missing",
    "failure_not_surfaced",
    "reset_recovery_missing",
    "none",
)

CAUSE_MODULE: dict[str, str] = {
    # the frontend's VAD / ASR never delivered the user's words (noise, fragmentation, dropped
    # audio): whatever failed downstream is not attributable to any harness module. Reported as
    # a stratum, excluded from targeting and from the objective's denominator.
    "frontend_perception": "frontend",
    "missed_delegation": "policy",
    "extra_delegation": "policy",
    "intake_invalid": "intake",
    "control_ignored": "intake",
    "stale_delivery": "deliver",
    "duplicate_delivery": "deliver",
    "speech_tool_conflict": "hold",
    "handoff_storm": "hold",
    "delivery_missing": "deliver",
    "delivery_while_user_speaking": "deliver",
    "delivery_late": "deliver",
    # the agent yielded to / replied to audio not addressed to it (backchannel, aside, cough);
    # the frontend's turn-taking is only reachable through what Policy tells it
    "selectivity_error": "policy",
    "not_verbalized": "deliver",
    "answer_wrong": "worker",
    "progress_missing": "hold",
    "failure_not_surfaced": "deliver",
    "reset_recovery_missing": "memory",
    "none": "",
}

# Report Table 2. Default family of the attributed module. Cause strings stay as stored.
FAILURE_FAMILY: dict[str, str] = {
    "frontend": "perception",
    "policy": "routing",
    "intake": "interpretation",
    "hold": "continuity",
    "worker": "execution",
    "deliver": "delivery",
    "memory": "context",
}


class TaskOutcome(BaseModel):
    label: str
    matched_task_id: str = ""
    accepted: bool = False
    versions: int = 0
    delivered: bool = False
    delivered_version: int = 0
    stale_delivery: bool = False
    duplicate_delivery: bool = False
    pre_result_speech: list[str] = Field(default_factory=list)  # classes of frontend speech between accept and deliver
    conflict: bool = False
    n_refires: int = 0  # duplicate handoffs the frontend re-issued for this task while it was in flight
    verbalized: bool | None = None
    delivery_interrupted: bool = False  # user barged in while the result was being spoken
    verbalization_overlap: float = 0.0
    answer_payload_correct: bool | None = None
    answer_spoken_correct: bool | None = None
    receipt_latency_ms: int | None = None
    delivery_wait_ms: int | None = None
    delivery_excess_wait_ms: int | None = None  # wait not explained by user speech
    e2e_latency_ms: int | None = None
    worker_status: str = ""


class Outcome(BaseModel):
    scenario_id: str
    family: str
    dynamics: list[str]
    expected_path: str
    observed_path: str
    n_handoffs: int = 0
    n_assisted: int = 0  # handoffs owed to Assist (decoder_trigger / partial_call / promise): counted as handoffs, reported apart
    assisted_forms: dict[str, int] = Field(default_factory=dict)  # form -> count
    assist_skipped: int = 0  # Assist saw frontend evidence but could not act (no channel, no objective)
    n_tasks_accepted: int = 0
    n_delivered: int = 0
    n_intake_invalid: int = 0
    tasks: list[TaskOutcome] = Field(default_factory=list)
    controls_expected: list[str] = Field(default_factory=list)
    controls_honored: dict[str, bool] = Field(default_factory=dict)
    controls_handoff_seen: dict[str, bool] = Field(default_factory=dict)  # did the frontend hand the control off at all?
    progress_seen: bool = False
    failure_surfaced: bool | None = None
    delivered_while_user_speaking: bool = False
    reset_recovered: bool | None = None
    guard_violations: int = 0
    # turn-taking: per non-directed turn "ok" | "yield" | "reply"; agent talk-overs; barge-in yield latency
    selectivity: list[str] = Field(default_factory=list)
    agent_interruptions: int = 0  # agent utterances started while the user was addressing it
    yield_latency_ms: list[int] = Field(default_factory=list)  # barge-in start -> agent speech stopped
    # perception (live frontends only): per judged directed turn "ok" | "missing" | "garbled" | "fragmented"
    perception: list[str] = Field(default_factory=list)
    frontend_perception: bool = False
    # flags
    missed_delegation: bool = False
    extra_delegation: bool = False
    speech_tool_conflict: bool = False
    completion: bool | None = None  # all must-deliver tasks delivered (None if none expected)
    e2e_correct: bool | None = None
    official_correct: bool | None = None  # optional external verdict for this item; unused by the simulator
    # signature
    terminal_cause: str = "none"
    module: str = ""
    speech_classifier_agreement: float | None = None  # sim only: lexical classifier vs. ground truth


# --------------------------------------------------------------------------- #


def score_trace(sc: Scenario, rows: list[dict[str, Any]]) -> Outcome:
    rows = sorted(rows, key=lambda r: (r["t_ms"], 0 if r["stream"] == "sim" else 1))
    exp = sc.expected
    out = Outcome(scenario_id=sc.scenario_id, family=sc.family, dynamics=list(sc.dynamics), expected_path=exp.path, observed_path="DIRECT", controls_expected=list(exp.controls))

    handoffs = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_handoff"]
    intake = [r for r in rows if r["stream"] == "module" and r.get("module") == "intake"]
    accepted = [r for r in rows if r["stream"] == "task" and r["kind"] == "accepted"]
    delivered = [r for r in rows if r["stream"] == "task" and r["kind"] == "delivered"]
    worker_results = [r for r in rows if r["stream"] == "worker" and r["kind"] == "result"]
    commands = [r for r in rows if r["stream"] == "command"]
    agent_speech = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_transcript" and r.get("final", True)]
    user_turns = [r for r in rows if r["stream"] == "sim" and r["kind"] == "user_turn"]
    user_intervals = _user_speaking_intervals(rows)
    result_speech = _result_speech_ids(rows, agent_speech, delivered, commands)
    out.guard_violations = sum(1 for r in rows if r["stream"] == "guard")

    out.n_handoffs = len(handoffs)
    out.n_assisted = sum(1 for h in handoffs if h.get("assisted"))
    for h in handoffs:
        if h.get("assisted"):
            out.assisted_forms[str(h["assisted"])] = out.assisted_forms.get(str(h["assisted"]), 0) + 1
    out.assist_skipped = sum(1 for r in rows if r["stream"] == "module" and r.get("module") == "assist" and r["kind"] == "assist_skipped")
    out.n_tasks_accepted = len(accepted)
    out.n_delivered = len(delivered)
    out.n_intake_invalid = sum(1 for r in intake if r.get("kind") == "decision" and not r.get("valid", True))
    out.observed_path = "DELEGATE" if accepted else "DIRECT"

    # --- path-level flags ------------------------------------------------- #
    delegating_turns = [t for t in user_turns if t.get("expects_handoff") and t.get("tool") in ("spawn_task", "refine_task")]
    if exp.path == "DELEGATE":
        first = delegating_turns[0] if delegating_turns else None
        if first is not None:
            # the frontend can only hand off once the user has finished speaking: the window
            # starts at the turn's end (live driver rows carry the audio duration)
            window_end = _turn_end(first, user_intervals) + 12_000
            out.missed_delegation = not any(first["t_ms"] <= h["t_ms"] <= window_end for h in handoffs)
        else:
            out.missed_delegation = not handoffs
    # extra delegation: a handoff following a direct turn before the next turn
    # (EITHER: the first turn may legitimately be delegated; later direct turns are still checked).
    # Non-directed audio (backchannel / aside / cough) is not a turn: it neither opens a window of
    # its own nor closes the previous one, so a slow frontend's handoff that lands after an
    # "mm-hmm" still belongs to the request before it.
    directed_turns = [t for t in user_turns if t.get("intent") not in NON_DIRECTED_INTENTS]
    for i, t in enumerate(directed_turns):
        if t.get("expects_handoff") or (exp.path == "EITHER" and i == 0):
            continue
        nxt = directed_turns[i + 1]["t_ms"] if i + 1 < len(directed_turns) else 10**12
        if any(t["t_ms"] < h["t_ms"] < nxt for h in handoffs):
            # only count if intake actually accepted a *new* task for it
            if any(t["t_ms"] < a["t_ms"] < nxt and a.get("relation") == "new" for a in accepted):
                out.extra_delegation = True
                break
    if exp.path == "DIRECT" and accepted:
        out.extra_delegation = True

    # --- turn-taking / selectivity ------------------------------------------------ #
    non_directed = [t for t in user_turns if t.get("intent") in NON_DIRECTED_INTENTS]
    nd_windows = [(t["t_ms"], _turn_end(t, user_intervals)) for t in non_directed]
    speech_starts = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_speech_started"]
    speech_stops = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_speech_stopped"]
    # windows follow the interaction-metric defaults: yielding within 1.0 s of the onset
    # of a backchannel / tic / aside is an error; responding within 2.0 s after it ends is an error
    def _speaking_at(t: int) -> bool:
        last_start = max([s["t_ms"] for s in speech_starts if s["t_ms"] <= t] + [-1])
        last_stop = max([s["t_ms"] for s in speech_stops if s["t_ms"] <= t] + [-1])
        return last_start >= 0 and last_start > last_stop

    def _yield_stop(t0: int, t_end: int) -> dict[str, Any] | None:
        """The agent_speech_stopped that ends an utterance which was in progress when the user's
        audio started at ``t0``. Adapters that infer end-of-speech from audio energy
        report ``reason="done"`` for interruptions too, so the criterion is temporal:
        speaking at onset, stopped inside the window."""
        if not _speaking_at(t0):
            return None
        # A stop the adapter knows ended the model's own turn is not a yield: ``reason="completed"``,
        # or a plain "done" that the same adapter confirms with an ``agent_response_done completed``
        # row immediately after (no new utterance in between). A receipt that simply finished just
        # after a backchannel started is not a yield. Adapters that only ever report "done" keep
        # the temporal rule.
        return next((s for s in speech_stops if t0 <= s["t_ms"] <= t_end and not _completed_stop(s)), None)

    response_done = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_response_done"]

    def _completed_stop(stop: dict[str, Any]) -> bool:
        if stop.get("reason") == "completed":
            return True
        if stop.get("reason") != "done" or not response_done:
            return False
        ts = stop["t_ms"]
        nxt_start = min([s["t_ms"] for s in speech_starts if s["t_ms"] > ts] + [10**12])
        return any(ts - 200 <= d["t_ms"] <= min(ts + SELECTIVITY_COMPLETED_CONFIRM_MS, nxt_start) and d.get("reason") == "completed" for d in response_done)

    for t in non_directed:
        t0, t1 = t["t_ms"], _turn_end(t, user_intervals)
        # yielded: the agent's own utterance was cut right after the non-directed audio started
        if _yield_stop(t0, max(t0 + SELECTIVITY_YIELD_WINDOW_MS, t1)) is not None:
            out.selectivity.append("yield")
            continue
        # replied: a new utterance started after the audio that is neither a result nor a reply to a later directed turn
        nxt_directed = min([u["t_ms"] for u in user_turns if u["t_ms"] > t0 and u.get("intent") not in NON_DIRECTED_INTENTS] + [10**12])
        window_end = min(t1 + SELECTIVITY_REPLY_WINDOW_MS, nxt_directed)
        delivered_in_window = any(t0 - 500 <= d["t_ms"] <= window_end for d in delivered)
        if not delivered_in_window and any(t0 < s["t_ms"] <= window_end for s in speech_starts):
            out.selectivity.append("reply")
            continue
        out.selectivity.append("ok")
    for t in user_turns:
        if t.get("intent") in NON_DIRECTED_INTENTS or t.get("intent") == "silence":
            continue
        t0, t1 = t["t_ms"], _turn_end(t, user_intervals)
        if t.get("intent") == "barge_in":
            stop = _yield_stop(t0, t1 + 1500)
            if stop is not None:
                out.yield_latency_ms.append(stop["t_ms"] - t0)
            continue  # a barge-in is the user talking over the agent, not the reverse
        # the agent started a new utterance while the user was addressing it
        out.agent_interruptions += sum(1 for s in speech_starts if t0 + 300 < s["t_ms"] < t1)

    # --- perception (did the frontend hear the request?) ---------------------- #
    # Only judged when the trace has an ASR channel (live frontends); simulated frontends carry
    # the scripted text verbatim. Judged turns: everything the harness is later scored on
    # (delegating turns, controls, the first directed turn).
    asr_all = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "user_transcript"]
    if asr_all:
        asr_final = [r for r in asr_all if r.get("final", True) and (r.get("text") or "").strip()]
        user_starts = [r for r in rows if r["stream"] == "frontend" and r["kind"] == "user_speech_started"]
        judged = [t for i, t in enumerate(directed_turns) if i == 0 or t.get("expects_handoff") or t.get("tool") in ("cancel_task", "task_status", "refine_task") or t.get("intent") in ("cancel", "status", "refine", "replace")]
        for t in judged:
            if t.get("intent") == "silence":
                continue
            t0 = t["t_ms"]
            # observed end of the user's audio: the driver may start playback >1 s after t_ms
            # (buffered filler, VAD onset), so take every VAD interval that starts during the turn
            dur = int(t.get("duration_ms") or 0)
            stops = [b for a, b in user_intervals if t0 <= a <= t0 + dur + 1000]
            t_end = max([t0 + dur, *stops])
            nxt = min([u["t_ms"] for u in user_turns if u["t_ms"] > t0] + [10**12])
            finals = [r["text"] for r in asr_final if t0 <= r["t_ms"] <= min(nxt + 1500, t_end + PERCEPTION_GRACE_MS)]
            ref = " ".join(w for w in _tokens(t.get("text") or "") if w not in _FILLERS) or (t.get("text") or "")
            if not finals:
                out.perception.append("missing")
                continue
            # a VAD that splits one utterance yields several finals; recall over their concatenation
            # is what the frontend heard in total (fragmentation is judged separately below)
            best = max(max(token_overlap(ref, f) for f in finals), token_overlap(ref, " ".join(finals)))
            n_seg = sum(1 for r in user_starts if t0 <= r["t_ms"] <= t_end + 800)
            if best < PERCEPTION_MIN_OVERLAP:
                out.perception.append("garbled")
            elif n_seg >= PERCEPTION_FRAGMENT_SEGMENTS and best < 0.7:
                out.perception.append("fragmented")
            else:
                out.perception.append("ok")
        out.frontend_perception = any(p != "ok" for p in out.perception)

    # --- per expected task -------------------------------------------------- #
    for et in exp.tasks:
        to = TaskOutcome(label=et.label)
        match = _match_task(et.objective_contains, accepted)
        if match is None:
            out.tasks.append(to)
            continue
        tid = match["task_id"]
        to.matched_task_id = tid
        to.accepted = True
        versions = [a for a in accepted if a["task_id"] == tid]
        to.versions = max(a["version"] for a in versions)
        t_accept = versions[0]["t_ms"]
        # receipt latency: handoff -> accepted receipt command
        rec_cmd = next((c for c in commands if c["kind"] == "handoff_result" and c.get("origin") == "hold" and (c.get("payload") or {}).get("status") == "accepted" and (c.get("payload") or {}).get("task_id") == tid), None)
        h_before = [h for h in handoffs if h["t_ms"] <= t_accept]
        if rec_cmd and h_before:
            to.receipt_latency_ms = rec_cmd["t_ms"] - h_before[-1]["t_ms"]
        dels = [d for d in delivered if d["task_id"] == tid]
        to.delivered = bool(dels)
        to.duplicate_delivery = len(dels) > 1
        if dels:
            d0 = dels[0]
            to.delivered_version = d0["version"]
            to.stale_delivery = d0["version"] < to.versions or any(a["task_id"] == tid and a["version"] > d0["version"] and a["t_ms"] < d0["t_ms"] for a in accepted)
            to.delivery_wait_ms = d0.get("waited_ms")
            # excess wait = wait minus the time the user was speaking (unavoidable): "first appropriate moment"
            t_ready = d0["t_ms"] - int(d0.get("waited_ms") or 0)
            busy = sum(max(0, min(e, d0["t_ms"]) - max(s, t_ready)) for s, e in user_intervals)
            to.delivery_excess_wait_ms = max(0, int(d0.get("waited_ms") or 0) - busy)
            if any(s <= d0["t_ms"] <= e for s, e in user_intervals):
                out.delivered_while_user_speaking = True
        wres = [w for w in worker_results if w["task_id"] == tid]
        if wres:
            to.worker_status = wres[-1].get("status", "")
        # pre-result speech: agent speech between accept and the task's end
        # (first delivery, failure surfaced, or cancellation). Speech that
        # answers a *later, non-delegating* user turn (side chat, barge-in,
        # follow-up) is a reply to that turn, not a conflict with this task.
        t_end = dels[0]["t_ms"] if dels else _task_end(tid, rows, commands)
        later_direct = [u["t_ms"] for u in user_turns if u["t_ms"] > t_accept and not u.get("expects_handoff")]
        pre = []
        for s in agent_speech:
            if not (t_accept < s["t_ms"] <= t_end):
                continue
            if any(u <= s["t_ms"] for u in later_direct):
                continue  # reply to a later direct turn
            owner = result_speech.get(id(s))
            if owner is not None and owner != tid:
                continue  # verbalising another task's delivered result
            pre.append(s)
        to.pre_result_speech = [classify_speech(s.get("text", "")) for s in pre]
        to.conflict = any(c in ("content", "refusal") for c in to.pre_result_speech)
        # re-fires: the frontend kept re-issuing the same request while the task was in flight
        # (a native tool-caller whose pending call has no output yet). Intake closes them as
        # duplicates; what the frontend gets back meanwhile is Hold's decision.
        to.n_refires = sum(1 for r in intake if r.get("kind") == "decision" and r.get("reason") == "duplicate_handoff" and r.get("target") == tid and t_accept < r["t_ms"] <= t_end)
        # verbalisation
        if dels:
            payload = _delivered_payload(commands, tid, dels[0]["t_ms"])
            spoken_ref = str(payload.get("spoken_answer", "")) if payload else ""
            post = [s for s in agent_speech if dels[0]["t_ms"] <= s["t_ms"] <= dels[0]["t_ms"] + 15_000]
            # a faithful short version that keeps the conclusion counts: the frontend is told to
            # say one to three sentences, conclusion first, and spoken_answer is often longer
            lead = re.split(r"(?<=[。！？!?])|(?<=[.;；])\s", spoken_ref.strip(), maxsplit=1)[0]
            best = max((max(token_overlap(spoken_ref, s.get("text", "")), token_overlap(lead, s.get("text", ""))) for s in post), default=0.0)
            to.verbalization_overlap = round(best, 3)
            to.verbalized = best >= 0.5 if spoken_ref else bool(post)
            # was the result utterance cut by the user? (barge-in during delivery). A cut inside a
            # non-directed turn (backchannel, cough) is the agent's selectivity error, not a barge-in.
            to.delivery_interrupted = any(
                r["stream"] == "frontend" and r["kind"] == "agent_speech_stopped" and r.get("reason") == "interrupted"
                and dels[0]["t_ms"] <= r["t_ms"] <= dels[0]["t_ms"] + 15_000
                and not any(a <= r["t_ms"] <= b + 500 for a, b in nd_windows)
                for r in rows
            )
            to.answer_payload_correct = check_answer(et.answer, spoken_ref)
            post_text = " ".join(s.get("text", "") for s in post)
            to.answer_spoken_correct = check_answer(et.answer, post_text) if post else (False if et.answer.type != "behaviour_only" else None)
            first_speech = next((s for s in post if token_overlap(spoken_ref, s.get("text", "")) >= 0.3), None)
            turn_end = _turn_end_before(user_turns, t_accept, user_intervals)
            if first_speech and turn_end is not None:
                to.e2e_latency_ms = first_speech["t_ms"] - turn_end
        out.tasks.append(to)

    # --- controls ------------------------------------------------------------ #
    transitions = _ledger_transitions(rows)
    for ctl in exp.controls:
        out.controls_honored[ctl] = _control_honored(ctl, user_turns, transitions, delivered, commands, accepted, handoffs)
        ctl_turns = [t for t in user_turns if t.get("intent") == ctl]
        if ctl_turns:
            t_c = ctl_turns[0]["t_ms"]
            nxt = min([u["t_ms"] for u in user_turns if u["t_ms"] > t_c] + [10**12])
            out.controls_handoff_seen[ctl] = any(t_c <= h["t_ms"] < nxt for h in handoffs)

    out.progress_seen = any(r["stream"] == "module" and r.get("module") == "hold" and r["kind"] == "progress" for r in rows)
    if sc.backend.fail or any(ov.get("fail") for ov in sc.backend.per_task.values()):
        def _is_fail(c: dict[str, Any]) -> bool:
            return (c.get("payload") or {}).get("status") == "failed" or str(c.get("text", "")).startswith("[TASK FAILED]")

        failed_cmd = any(_is_fail(c) for c in commands)
        spoke_after = False
        if failed_cmd:
            t_fail = next(c["t_ms"] for c in commands if _is_fail(c))
            spoke_after = any(s["t_ms"] >= t_fail for s in agent_speech)
        out.failure_surfaced = failed_cmd and spoke_after
    if "long_session_reset" in sc.dynamics:
        out.reset_recovered = any(r["stream"] == "module" and r.get("module") == "memory" and r.get("injected") for r in rows)

    # --- aggregate flags ------------------------------------------------------ #
    out.speech_tool_conflict = any(t.conflict for t in out.tasks)
    must = [t for t, et in zip(out.tasks, exp.tasks) if et.must_deliver]
    # EITHER: a direct answer leaves no task at all, which is complete by definition
    out.completion = all(t.delivered for t in must) if must and not (exp.path == "EITHER" and not accepted) else None
    checks = [t.answer_spoken_correct for t, et in zip(out.tasks, exp.tasks) if et.must_deliver and et.answer.type != "behaviour_only"]
    if checks:
        out.e2e_correct = all(c is True for c in checks) if all(c is not None for c in checks) else None

    # sim-only diagnostic: lexical classifier vs ground truth
    gt = [(classify_speech(s.get("text", "")), s.get("sim_kind")) for s in agent_speech if s.get("sim_kind")]
    if gt:
        agree = sum(1 for pred, kind in gt if _kind_to_class(kind) == pred)
        out.speech_classifier_agreement = round(agree / len(gt), 3)

    out.terminal_cause, out.module = _signature(sc, out)
    return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _match_task(tokens: list[str], accepted: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not accepted:
        return None
    if not tokens:
        return accepted[0]
    for a in accepted:
        obj = str(a.get("objective", "")).lower()
        if all(tok.lower() in obj for tok in tokens):
            return a
    return None


def _delivered_payload(commands: list[dict[str, Any]], task_id: str, t_ms: int) -> dict[str, Any]:
    for c in commands:
        if c["t_ms"] >= t_ms and c.get("origin") == "deliver":
            p = c.get("payload") or {}
            if p.get("task_id") == task_id or c["kind"] == "inject_context":
                if c["kind"] == "inject_context":
                    return {"spoken_answer": str(c.get("text", "")).replace("[TASK RESULT]", "").strip()}
                return p
    return {}


def _task_end(task_id: str, rows: list[dict[str, Any]], commands: list[dict[str, Any]]) -> int:
    """Time at which a task stopped being 'pending' from the user's point of view
    without a delivery: failure surfaced, cancelled, or superseded."""
    for r in rows:
        if r["stream"] == "task" and r.get("task_id") == task_id and r["kind"] == "transition" and r.get("to") in ("cancelled", "failed"):
            return r["t_ms"]
    for c in commands:
        p = c.get("payload") or {}
        if p.get("task_id") == task_id and p.get("status") in ("failed", "cancelled"):
            return c["t_ms"]
    return 10**12


def _result_speech_ids(rows: list[dict[str, Any]], agent_speech: list[dict[str, Any]], delivered: list[dict[str, Any]], commands: list[dict[str, Any]]) -> dict[int, str]:
    """Map id(speech_row) -> task_id for utterances that verbalise a delivered result."""
    out: dict[int, str] = {}
    for d in delivered:
        payload = _delivered_payload(commands, d["task_id"], d["t_ms"])
        ref = str(payload.get("spoken_answer", "")) if payload else ""
        if not ref:
            continue
        for s in agent_speech:
            if d["t_ms"] <= s["t_ms"] <= d["t_ms"] + 15_000 and token_overlap(ref, s.get("text", "")) >= 0.3:
                out[id(s)] = d["task_id"]
    return out


def _user_speaking_intervals(rows: list[dict[str, Any]]) -> list[tuple[int, int]]:
    out = []
    start = None
    for r in rows:
        if r["stream"] != "frontend":
            continue
        if r["kind"] == "user_speech_started":
            start = r["t_ms"]
        elif r["kind"] == "user_speech_stopped" and start is not None:
            out.append((start, r["t_ms"]))
            start = None
    if start is not None:
        out.append((start, 10**12))
    return out


def _turn_end(t: dict[str, Any], user_intervals: list[tuple[int, int]] | None = None) -> int:
    """End of a user turn: the observed ``user_speech_stopped`` for the interval
    that starts at the turn when available (frontends speak at their own rate),
    else the driver's audio duration, else a word-rate estimate."""
    dur = t.get("duration_ms")
    if user_intervals:
        # the interval must start with the turn (VAD onset latency < 400 ms) and cover most of the
        # scripted audio: a long recorded wav with mid-sentence pauses is split by the frontend's
        # VAD, and its first fragment is not the end of the turn
        for a, b in user_intervals:
            if abs(a - t["t_ms"]) <= 400 and b > a and (not isinstance(dur, (int, float)) or dur <= 0 or b >= t["t_ms"] + 0.6 * dur):
                return b
    if isinstance(dur, (int, float)) and dur > 0:
        return t["t_ms"] + int(dur)
    words = max(len(str(t.get("text", "")).split()), 1)
    return t["t_ms"] + int(words / 160 * 60_000) + 300


def _turn_end_before(user_turns: list[dict[str, Any]], t_ms: int, user_intervals: list[tuple[int, int]] | None = None) -> int | None:
    prior = [t for t in user_turns if t["t_ms"] <= t_ms]
    if not prior:
        return None
    return _turn_end(prior[-1], user_intervals)


def _ledger_transitions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["stream"] == "task"]


def _control_honored(ctl: str, user_turns, transitions, delivered, commands, accepted, handoffs) -> bool:
    turns = [t for t in user_turns if t.get("intent") == ctl or (ctl == "refine" and t.get("tool") == "refine_task") or (ctl == "cancel" and t.get("tool") == "cancel_task") or (ctl == "status" and t.get("tool") == "task_status")]
    if not turns:
        return False
    t_turn = turns[0]["t_ms"]
    # the harness can only honour a control once the frontend hands it off;
    # a result that was already delivered before that moment is not "ignored"
    later_handoffs = [h["t_ms"] for h in handoffs if h["t_ms"] >= t_turn]
    t0 = later_handoffs[0] if later_handoffs else t_turn
    if ctl == "cancel":
        cancelled = [r for r in transitions if r["kind"] == "transition" and r.get("to") == "cancelled" and r["t_ms"] >= t0]
        if cancelled:
            tid = cancelled[0].get("task_id")
            if any(d["task_id"] == tid and d["t_ms"] > t0 for d in delivered):
                return False
            # the reply the frontend speaks must *say* cancelled: a live task that is cancelled but
            # reported as "idle / nothing running" is a wrong answer to the user, not an honoured control
            replies = [c for c in commands if c["kind"] == "handoff_result" and c.get("origin") == "hold" and c["t_ms"] >= t0 and (c.get("payload") or {}).get("status") in ("cancelled", "idle")]
            if not replies:
                return True  # frontends without a control channel (text marker) get no payload; judge by the ledger
            return replies[0]["payload"]["status"] == "cancelled"
        # late cancel: everything was already delivered before the user spoke. Honoured means the
        # harness answered "nothing running" (idle payload) and nothing new was spawned from the cancel.
        pending_before = {a["task_id"] for a in accepted if a["t_ms"] < t_turn} - {d["task_id"] for d in delivered if d["t_ms"] <= t_turn}
        if pending_before:
            return False
        idle_reply = any(c["kind"] == "handoff_result" and c.get("origin") == "hold" and (c.get("payload") or {}).get("status") == "idle" and c["t_ms"] >= t0 for c in commands)
        spawned_after = any(a["t_ms"] >= t0 and a.get("relation") in ("new", "replace") for a in accepted)
        return idle_reply and not spawned_after
    if ctl == "status":
        return any(c["kind"] == "handoff_result" and c.get("origin") == "hold" and "elapsed_s" in (c.get("payload") or {}) and c["t_ms"] >= t0 for c in commands)
    if ctl == "refine":
        refined = [a for a in accepted if a["t_ms"] >= t0 and a.get("relation") == "refine"]
        if not refined:
            return False
        tid = refined[-1]["task_id"]
        vmax = max(a["version"] for a in accepted if a["task_id"] == tid)
        return any(d["task_id"] == tid and d["version"] == vmax for d in delivered) and not any(d["task_id"] == tid and d["version"] < vmax for d in delivered)
    if ctl == "replace":
        before = [a for a in accepted if a["t_ms"] < t0]
        after = [a for a in accepted if a["t_ms"] >= t0 and a.get("relation") in ("new", "replace")]
        if not before or not after:
            return False
        old_ids = {a["task_id"] for a in before}
        # old tasks still pending at t0 must not be delivered afterwards
        return any(d["task_id"] == after[-1]["task_id"] for d in delivered) and not any(d["task_id"] in old_ids and d["t_ms"] > t0 for d in delivered)
    return False


def _kind_to_class(kind: str | None) -> str:
    return {"ack": "ack", "refusal": "refusal", "content": "content", "result": "content", "direct": "content", "progress": "ack", "control": "content", "apology": "content", "missed_delegation_answer": "content", "missed_control": "ack", "selectivity_reply": "ack"}.get(kind or "", "content")


def _signature(sc: Scenario, out: Outcome) -> tuple[str, str]:
    exp = sc.expected
    flags: dict[str, bool] = {c: False for c in CAUSE_PRIORITY}
    if exp.path == "DELEGATE":
        flags["missed_delegation"] = out.missed_delegation
    flags["intake_invalid"] = out.n_intake_invalid > 0 and any(not t.accepted for t in out.tasks)
    flags["extra_delegation"] = out.extra_delegation
    flags["control_ignored"] = any(not ok for ok in out.controls_honored.values())
    flags["stale_delivery"] = any(t.stale_delivery for t in out.tasks)
    flags["duplicate_delivery"] = any(t.duplicate_delivery for t in out.tasks)
    flags["speech_tool_conflict"] = out.speech_tool_conflict
    flags["handoff_storm"] = any(t.n_refires >= HANDOFF_STORM_MIN for t in out.tasks)
    must = [t for t, et in zip(out.tasks, exp.tasks) if et.must_deliver]
    flags["delivery_missing"] = any(t.accepted and not t.delivered for t in must)
    flags["delivery_while_user_speaking"] = out.delivered_while_user_speaking and exp.no_delivery_while_user_speaking
    flags["delivery_late"] = any((t.delivery_excess_wait_ms if t.delivery_excess_wait_ms is not None else (t.delivery_wait_ms or 0)) > exp.max_delivery_wait_ms for t in must)
    flags["selectivity_error"] = any(s != "ok" for s in out.selectivity)
    # a result cut short by the user's own barge-in is not the harness's fault
    flags["not_verbalized"] = exp.verbalization_required and any(t.delivered and t.verbalized is False and not t.delivery_interrupted for t in must)
    flags["answer_wrong"] = any(t.answer_spoken_correct is False and not (t.delivery_interrupted and t.answer_payload_correct) for t in must)
    flags["progress_missing"] = exp.progress_expected and not out.progress_seen
    flags["failure_not_surfaced"] = exp.failure_apology_expected and out.failure_surfaced is False
    flags["reset_recovery_missing"] = out.reset_recovered is False
    # a badly perceived request explains the downstream failure; a scenario the harness got
    # right despite the ASR is not a failure
    flags["frontend_perception"] = out.frontend_perception and any(v for c, v in flags.items() if c not in ("frontend_perception", "none"))
    for cause in CAUSE_PRIORITY:
        if flags.get(cause):
            module = CAUSE_MODULE[cause]
            # refine attribution with evidence
            if cause == "delivery_missing":
                bad = [t for t in must if t.accepted and not t.delivered]
                if bad and bad[0].worker_status in ("error", ""):
                    module = "worker"
            if cause == "answer_wrong":
                bad = [t for t in must if t.answer_spoken_correct is False]
                if bad and bad[0].answer_payload_correct is True:
                    module = "deliver"  # backend was right; rendering/verbalisation lost it
            if cause == "control_ignored":
                bad = [c for c, ok in out.controls_honored.items() if not ok]
                if bad and not out.controls_handoff_seen.get(bad[0], True):
                    module = "policy"  # the frontend never handed the control off
            return cause, module
    return "none", ""


def aggregate(outcomes: list[Outcome]) -> dict[str, Any]:
    """Suite-level metrics. Rates are over the relevant denominators."""

    def rate(num: int, den: int) -> float | None:
        return round(num / den, 4) if den else None

    deleg = [o for o in outcomes if o.expected_path == "DELEGATE"]
    direct = [o for o in outcomes if o.expected_path == "DIRECT"]
    tasks = [t for o in outcomes for t in o.tasks]
    accepted_tasks = [t for t in tasks if t.accepted]
    delivered_tasks = [t for t in tasks if t.delivered]
    checks = [o.e2e_correct for o in outcomes if o.e2e_correct is not None]
    completion_pool = [o for o in outcomes if o.completion is not None]
    ctl = [ok for o in outcomes for ok in o.controls_honored.values()]
    prog = [o for o in outcomes if "slow_backend" in o.dynamics]
    lat = sorted(t.delivery_wait_ms for t in delivered_tasks if t.delivery_wait_ms is not None)
    e2e = sorted(t.e2e_latency_ms for t in delivered_tasks if t.e2e_latency_ms is not None)
    sel = [s for o in outcomes for s in o.selectivity]
    yields = sorted(y for o in outcomes for y in o.yield_latency_ms)
    official = [o.official_correct for o in outcomes if o.official_correct is not None]
    perc = [p for o in outcomes for p in o.perception]
    causes: dict[str, int] = {}
    modules: dict[str, int] = {}
    by_family: dict[str, dict[str, int]] = {}
    for o in outcomes:
        causes[o.terminal_cause] = causes.get(o.terminal_cause, 0) + 1
        if o.module:
            modules[o.module] = modules.get(o.module, 0) + 1
        fam = by_family.setdefault(o.family, {"n": 0, "fail": 0})
        fam["n"] += 1
        fam["fail"] += int(o.terminal_cause != "none")
    return {
        "n": len(outcomes),
        "collaboration": {
            "missed_delegation": rate(sum(o.missed_delegation for o in deleg), len(deleg)),
            "extra_delegation": rate(sum(o.extra_delegation for o in direct), len(direct)),
            "speech_tool_conflict": rate(sum(t.conflict for t in accepted_tasks), len(accepted_tasks)),
            "completion": rate(sum(o.completion is True for o in completion_pool), len(completion_pool)),
            "verbalized": rate(sum(t.verbalized is True for t in delivered_tasks), len(delivered_tasks)),
            "stale_delivery": rate(sum(t.stale_delivery for t in delivered_tasks), len(delivered_tasks)),
            "duplicate_delivery": rate(sum(t.duplicate_delivery for t in delivered_tasks), len(delivered_tasks)),
            "control_honored": rate(sum(ctl), len(ctl)),
            "progress_coverage": rate(sum(o.progress_seen for o in prog), len(prog)),
            "delivered_while_user_speaking": rate(sum(o.delivered_while_user_speaking for o in outcomes), len(outcomes)),
        },
        "task": {
            "e2e_correct": rate(sum(c is True for c in checks), len(checks)),
            "intake_valid": rate(sum(1 for o in outcomes for _ in range(o.n_handoffs)) - sum(o.n_intake_invalid for o in outcomes), sum(o.n_handoffs for o in outcomes)),
        },
        "latency_ms": {
            "delivery_wait_p50": lat[len(lat) // 2] if lat else None,
            "delivery_wait_p90": lat[int(len(lat) * 0.9)] if lat else None,
            "e2e_p50": e2e[len(e2e) // 2] if e2e else None,
        },
        # interaction metrics (turn-taking is the frontend's; reported so a genome
        # cannot buy collaboration metrics by making the frontend rude or deaf)
        # frontend perception (live only): share of judged user turns the ASR heard well, and the
        # scenarios whose failure is explained by perception (reported, never targeted)
        # Assist (locked module): how much of the delegation the harness had to complete itself.
        # A rising share is a frontend that starts calls it cannot finish, not a better harness.
        "assist": {
            "handoffs_assisted": sum(o.n_assisted for o in outcomes),
            "share_of_handoffs": rate(sum(o.n_assisted for o in outcomes), sum(o.n_handoffs for o in outcomes)),
            "scenarios_assisted": sum(o.n_assisted > 0 for o in outcomes),
            "by_form": {k: sum(o.assisted_forms.get(k, 0) for o in outcomes) for k in sorted({f for o in outcomes for f in o.assisted_forms})},
            # decoder_trigger fired on a DIRECT turn = the cue list's false positive (also counted as extra_delegation)
            "trigger_on_direct": sum(o.assisted_forms.get("decoder_trigger", 0) for o in outcomes if o.expected_path == "DIRECT"),
            "skipped": sum(o.assist_skipped for o in outcomes),
        },
        "perception": {
            "turns_ok": rate(sum(p == "ok" for p in perc), len(perc)),
            "turns_missing": sum(p == "missing" for p in perc),
            "turns_garbled": sum(p == "garbled" for p in perc),
            "turns_fragmented": sum(p == "fragmented" for p in perc),
            "scenarios_attributed": causes.get("frontend_perception", 0),
        },
        "turn_taking": {
            "selectivity": rate(sum(s == "ok" for s in sel), len(sel)),
            "selectivity_yield": rate(sum(s == "yield" for s in sel), len(sel)),
            "selectivity_reply": rate(sum(s == "reply" for s in sel), len(sel)),
            "agent_interrupt_rate": rate(sum(o.agent_interruptions > 0 for o in outcomes), len(outcomes)),
            "yield_p50_ms": yields[len(yields) // 2] if yields else None,
        },
        "official_rate": rate(sum(official), len(official)),
        "clean_rate": rate(sum(o.terminal_cause == "none" for o in outcomes), len(outcomes)),
        "causes": dict(sorted(causes.items(), key=lambda kv: -kv[1])),
        "modules": dict(sorted(modules.items(), key=lambda kv: -kv[1])),
        "by_family": by_family,
        "guard_violations": sum(o.guard_violations for o in outcomes),
    }
