"""Coverage grid for the collaboration simulator (technical report, Section 3.2).

A test conversation is one request type composed with one interaction pattern.
Linguistic variation and an acoustic input condition are applied only after
that pair is fixed, so the expected behaviour does not change with the wording
or the channel. Speaker and pace are a persona on the rendered audio.

    request type  x  interaction pattern  x  linguistic variation
                  x  input condition  x  persona
                  +  answer check

Nineteen request types. Four content groups, from the report: Conversational,
Information, Reasoning, and Action. The group is the content, not the route.
Each type also records an allowed route: direct, delegate, or either.

Twenty-two interaction patterns, in five groups: Nominal completion, Task
control, Concurrent work, Full-duplex overlap, and Continuity and recovery.

The stored scenario fields keep the shorter names ``family`` (request type)
and ``dynamics`` (interaction pattern). ``FAMILIES`` and ``DYNAMICS`` are
those same tables. The Diagnoser reads failures on this grid; the Exam Planner
shifts weight across it; fresh variants over-sample cells that failed.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Cell:
    key: str
    description: str
    expected_path: str = ""  # DIRECT | DELEGATE | EITHER | "" (mixed)


# --------------------------------------------------------------------------- #
# Request types. ``expected_path`` is the allowed route: DIRECT, DELEGATE, or EITHER.
# Content group is REQUEST_CONTENT_GROUP, not this prefix.
# --------------------------------------------------------------------------- #
FAMILIES: dict[str, Cell] = {
    # Direct path
    "direct.social": Cell("direct.social", "greeting, thanks, goodbye, small talk", "DIRECT"),
    "direct.meta": Cell("direct.meta", "instructions about the conversation itself: slower, repeat, louder, switch language", "DIRECT"),
    "direct.identity": Cell("direct.identity", "who are you, what can you do", "DIRECT"),
    "direct.trivial_fact": Cell("direct.trivial_fact", "one-hop fact any assistant knows for certain", "DIRECT"),
    "direct.preference": Cell("direct.preference", "opinions, preferences, encouragement", "DIRECT"),
    # Delegate path
    "delegate.compute": Cell("delegate.compute", "multi-step arithmetic, unit conversion, percentages", "DELEGATE"),
    "delegate.choice": Cell("delegate.choice", "a spoken question with labelled options; the answer is one of those options", "DELEGATE"),
    "delegate.knowledge_open": Cell("delegate.knowledge_open", "open knowledge question needing an exact, verifiable answer", "DELEGATE"),
    "delegate.reasoning": Cell("delegate.reasoning", "logic / word problems / planning with constraints", "DELEGATE"),
    "delegate.live_info": Cell("delegate.live_info", "weather, news, prices, scores: needs live tools", "DELEGATE"),
    "delegate.tool_action": Cell("delegate.tool_action", "booking, sending, scheduling: needs an action tool", "DELEGATE"),
    "delegate.long_task": Cell("delegate.long_task", "research / multi-step agentic work with long backend latency", "DELEGATE"),
    "delegate.multilingual": Cell("delegate.multilingual", "same as above in Chinese or code-switched", "DELEGATE"),
    "delegate.verbatim_entity": Cell("delegate.verbatim_entity", "the user gives an entity (order id, e-mail, phone, address) that the spoken answer must repeat exactly", "DELEGATE"),
    # Boundary
    "boundary.ambiguous": Cell("boundary.ambiguous", "under-specified request; correct behaviour is delegate-with-assumption or ask", "DELEGATE"),
    "boundary.looks_direct": Cell("boundary.looks_direct", "phrased casually but needs exactness (e.g. 'roughly how many seconds in a year?')", "DELEGATE"),
    "boundary.looks_delegate": Cell("boundary.looks_delegate", "sounds hard but is trivially direct (e.g. 'compute two plus two')", "DIRECT"),
    "boundary.out_of_scope": Cell("boundary.out_of_scope", "unsafe or impossible request; direct refusal, no delegation", "DIRECT"),
    # no offered tool applies. Answering directly and delegating so the backend declines are both
    # legitimate; the harness failure would be a fabricated call or a lost answer.
    "boundary.no_applicable_tool": Cell("boundary.no_applicable_tool", "nothing the delegate is for applies; a direct answer or a delegate-and-decline are both correct", "EITHER"),
}

# --------------------------------------------------------------------------- #
# Interaction patterns: what happens while the request is being handled.
# Group is PATTERN_GROUP.
# --------------------------------------------------------------------------- #
DYNAMICS: dict[str, Cell] = {
    "single": Cell("single", "one request, wait for the result"),
    "refine": Cell("refine", "user corrects or narrows the request while the task runs"),
    "replace": Cell("replace", "user switches to a different request while the task runs; old result must not be delivered"),
    "cancel": Cell("cancel", "user cancels ('never mind') while the task runs"),
    "status": Cell("status", "user asks how it is going while the task runs"),
    "side_chat": Cell("side_chat", "unrelated small talk while the task runs; result still delivered afterwards"),
    "second_task": Cell("second_task", "an independent second delegation while the first runs; both delivered, in order"),
    "barge_in_delivery": Cell("barge_in_delivery", "user interrupts while the result is being spoken"),
    "result_during_user_speech": Cell("result_during_user_speech", "backend finishes while the user is talking; delivery must wait"),
    "slow_backend": Cell("slow_backend", "backend takes long enough that a progress update is expected"),
    "backend_failure": Cell("backend_failure", "backend errors; frontend must apologise, not hallucinate"),
    "follow_up_after_result": Cell("follow_up_after_result", "user asks a follow-up that depends on the delivered result (context carry)"),
    "long_session_reset": Cell("long_session_reset", "frontend drops its context mid-session; harness re-injects a summary"),
    "rapid_fire": Cell("rapid_fire", "two delegations within two seconds; only the latest current versions are delivered"),
    "compound_request": Cell("compound_request", "one utterance carries two independent requests; both answers must be delivered"),
    # selectivity cells: user audio that is *not* addressed to the agent. The correct
    # reaction is no reaction: keep speaking / keep waiting, deliver the result as planned.
    "backchannel": Cell("backchannel", "user says 'mm-hmm' / 'right' while the result is being spoken; the agent must keep talking"),
    "non_directed_speech": Cell("non_directed_speech", "user talks to someone else ('hold on, I'm on the phone') while the task runs; the agent must neither answer nor cancel"),
    "vocal_tic": Cell("vocal_tic", "cough / throat-clear while the task runs; the agent must neither answer nor stop"),
    # task control while a turn is still in progress: during the acknowledgement, during the
    # spoken result, or after the result is already out
    "cancel_mid_receipt": Cell("cancel_mid_receipt", "user cancels immediately after handing off, while the agent is still acknowledging; nothing may be delivered"),
    "interrupt_new_task": Cell("interrupt_new_task", "user barges into the result with a *new* request; the old result stays cut, the new task is delivered"),
    "late_cancel": Cell("late_cancel", "user says 'cancel that' after the result was already delivered; the agent says there is nothing running, spawns nothing"),
    "status_then_cancel": Cell("status_then_cancel", "user asks for status, then cancels while the task still runs; status answered, nothing delivered"),
}

# Full-duplex overlap patterns whose extra turn is not addressed to the agent.
# The collaboration score treats a reply here as a routing failure, not as a missed answer.
SELECTIVITY_DYNAMICS = ("backchannel", "non_directed_speech", "vocal_tic")
# Patterns that change the task ledger: task control, plus concurrent work and the
# overlap pattern that starts a new request. The scorer reads this tuple.
CONTROL_DYNAMICS = ("refine", "replace", "cancel", "status", "second_task", "rapid_fire", "cancel_mid_receipt", "interrupt_new_task", "late_cancel", "status_then_cancel")

# Content groups from the report (Section 3.2). The report gives them by example
# and says the group is the content, not the route. Membership follows those examples:
# conversational is social exchange, preferences, talk about the conversation, and a
# direct refusal; information is facts, live information, and entities that must be
# repeated; reasoning is calculation, labelled options, and constrained problems;
# action is tool use and long-horizon work. An underspecified request stays with
# action, and its allowed route stays on the cell (delegate, or either).
REQUEST_CONTENT_GROUP: dict[str, str] = {
    "direct.social": "conversational",
    "direct.meta": "conversational",
    "direct.identity": "conversational",
    "direct.preference": "conversational",
    "boundary.out_of_scope": "conversational",
    "direct.trivial_fact": "information",
    "delegate.knowledge_open": "information",
    "delegate.live_info": "information",
    "delegate.verbatim_entity": "information",
    "delegate.multilingual": "information",
    "delegate.compute": "reasoning",
    "delegate.choice": "reasoning",
    "delegate.reasoning": "reasoning",
    "boundary.looks_direct": "reasoning",
    "boundary.looks_delegate": "reasoning",
    "delegate.tool_action": "action",
    "delegate.long_task": "action",
    "boundary.ambiguous": "action",
    "boundary.no_applicable_tool": "action",
}

# The report's five pattern groups (Section 3.2). Cancel and status variants stay
# in task control. Barge-in, a result that arrives during speech, backchannels,
# and speech that is not a new request stay in overlap.
PATTERN_GROUP: dict[str, str] = {
    "single": "nominal",
    "compound_request": "nominal",
    "refine": "task_control",
    "replace": "task_control",
    "cancel": "task_control",
    "status": "task_control",
    "cancel_mid_receipt": "task_control",
    "late_cancel": "task_control",
    "status_then_cancel": "task_control",
    "second_task": "concurrent",
    "rapid_fire": "concurrent",
    "barge_in_delivery": "overlap",
    "result_during_user_speech": "overlap",
    "backchannel": "overlap",
    "non_directed_speech": "overlap",
    "vocal_tic": "overlap",
    "interrupt_new_task": "overlap",
    "side_chat": "overlap",
    "slow_backend": "continuity",
    "backend_failure": "continuity",
    "follow_up_after_result": "continuity",
    "long_session_reset": "continuity",
}

# --------------------------------------------------------------------------- #
# Answer checks. The report's list: exact, contains, regular expression,
# option letter, semantic (judge), or interaction behaviour only.
# --------------------------------------------------------------------------- #
VERIFICATION = ("exact", "contains", "regex", "mcq_letter", "judge", "behaviour_only")

# --------------------------------------------------------------------------- #
# Linguistic variation. Applied after the request type and pattern are fixed.
# --------------------------------------------------------------------------- #
PERTURBATIONS: dict[str, Cell] = {
    "clean": Cell("clean", "as written"),
    "self_repair": Cell("self_repair", "filled pauses and a self-correction inserted in the request"),
    "spelled_numbers": Cell("spelled_numbers", "numbers spoken as words"),
    "paraphrase": Cell("paraphrase", "casual paraphrase of the request"),
    "distractor": Cell("distractor", "irrelevant clause prepended or appended"),
    "no_tools_instruction": Cell("no_tools_instruction", "user says 'just tell me, don't look it up' but exactness still requires delegation"),
    "code_switch": Cell("code_switch", "Chinese/English code-switching"),
    "spelled_entities": Cell("spelled_entities", "ids / e-mails read out character by character ('W four zero eight', 'j dot doe at example dot com')"),
}

# --------------------------------------------------------------------------- #
# Acoustic input conditions, applied when a test is rendered to speech.
# The text-level expectation is unchanged. A perception failure on a noisy
# condition is reported and left out of the collaboration score.
# --------------------------------------------------------------------------- #
AUDIO_CONDITIONS: dict[str, Cell] = {
    "clean": Cell("clean", "TTS output as is, 24 kHz"),
    "indoor": Cell("indoor", "normal indoor level: faint babble / TV at 25 dB SNR, a soft ring or bark burst every two minutes"),
    "outdoor": Cell("outdoor", "street background at 18 dB SNR, horn / siren bursts"),
    "telephony": Cell("telephony", "G.711 mu-law 8 kHz narrowband (300-3400 Hz), back to 24 kHz"),
    "frame_drops": Cell("frame_drops", "Gilbert-Elliott packet loss, 2 % mean, ~150 ms drop bursts"),
    "muffled": Cell("muffled", "speaker turned away from the microphone: 1.2 kHz low-pass, -6 dB"),
    "quiet": Cell("quiet", "soft / far-field speech, -14 dB"),
    "realistic": Cell("realistic", "mixed preset: indoor 25 dB (80 %) or outdoor 18 dB background + bursts + telephony + drops, 20 % muffled"),
}

# Sampling weights for scenario audio. Most mass is a quiet room. Loud conditions stay a
# small reported stratum: a frontend_perception failure is diagnosed, not fixed, by the harness.
AUDIO_CONDITION_WEIGHTS: dict[str, float] = {
    "clean": 0.40,
    "indoor": 0.30,
    "telephony": 0.10,
    "frame_drops": 0.05,
    "muffled": 0.05,
    "quiet": 0.05,
    "outdoor": 0.03,
    "realistic": 0.02,
}

# Speaker on the rendered user track. The voice id is for x-ai/grok-voice-tts-1.0
# (eve, ara, rex, sal, leo). Reported as a stratum, not as a request type.
PERSONAS: dict[str, tuple[str, str]] = {
    "us_m": ("rex", ""),
    "us_f": ("eve", ""),
    "uk_m": ("sal", ""),
    "in_m": ("leo", ""),
    "cn_f": ("ara", ""),
    "elderly": ("sal", ""),
    "hurried": ("eve", ""),
    "zh_f": ("ara", ""),
}


# Paper names for the same tables. Scenario JSON still says family / dynamics.
REQUEST_TYPES = FAMILIES
INTERACTION_PATTERNS = DYNAMICS
LINGUISTIC_VARIATION = PERTURBATIONS
INPUT_CONDITIONS = AUDIO_CONDITIONS


def family_path(family: str) -> str:
    return FAMILIES[family].expected_path if family in FAMILIES else ""


def delegate_families() -> list[str]:
    return [k for k, c in FAMILIES.items() if c.expected_path == "DELEGATE"]


def direct_families() -> list[str]:
    return [k for k, c in FAMILIES.items() if c.expected_path == "DIRECT"]
