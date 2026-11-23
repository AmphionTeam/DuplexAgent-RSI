"""g9 conductor: default delivery-watch behaviour plus *multiple-choice completion*.

Observed on qwen-audio-3.0-realtime-flash (dev slice, 14/119 MCQ items): the frontend's turn
detector closes the user turn after the question stem ("Which of the following windings are
necessary in all DC machines?") because it is semantically complete, and the frontend hands the
stem over before the options ("A ... B ... C ... D ... what is the answer") have been heard. The
worker then answers free-form, and when the options arrive the frontend either narrates the stale
result or opens a second task; the official extractor finds no letter.

Fix within P1 (a task only starts from a frontend signal): when a *final* user transcript that
carries the answer options arrives, and the most recent task of this turn was handed over without
options, the conductor asks the frontend (``response.create`` instruction) to call ``refine_task``
with the complete question, stem plus options, spelled out for it. The frontend emits the signal;
Intake turns it into a new version of the same task; the worker answers the letter. If the frontend
already opened a task with the full question on its own, the g9 intake treats the refine as a
duplicate, so the nudge is idempotent.

Config (``conductor/config.json``): ``mcq_completion`` (default true), ``mcq_completion_window_ms``
(how long after a stem-only handoff the options may arrive; default 45000), ``mcq_option_letters``
(distinct option letters required in the transcript; default 3).
"""

from __future__ import annotations

import re
from typing import Any

from duplexagent.core.events import FrontendCommand
from duplexagent.harness.base import HarnessContext
from duplexagent.harness.conductor import Conductor as DefaultConductor

# "A. text", "b) text", "C: text", "d, text" in any case; bare upper-case "B C D" followed by a
# word (bare "a" is excluded: it is the article in spoken text)
_OPTION_PUNCT = re.compile(r"(?<![A-Za-z])([ABCDabcd])[\.\):,]")
_OPTION_BARE = re.compile(r"(?<![A-Za-z])([BCD])\s+(?=[A-Za-z\$\d])")
_ASK = re.compile(r"(answer to the above|select one of the following|multiple[- ]choice question)", re.I)


def option_letters(text: str) -> set[str]:
    text = text or ""
    return {m.group(1).upper() for m in _OPTION_PUNCT.finditer(text)} | {m.group(1) for m in _OPTION_BARE.finditer(text)}


def has_options(text: str, n: int = 3) -> bool:
    return len(option_letters(text)) >= n


# the worker's result: "The answer is B, ..." (g9 worker shapes it so)
_RESULT_LETTER = re.compile(r"\banswer is\s*:?\s*\(?([A-Da-d])(?![A-Za-z])")
# what the official VoiceBench extractor is certain to accept in spoken text: "answer is b", "option
# c." / "option c," / "option c:", "is b." / "is b," / "is b:" / "is (b)". Deliberately narrower
# than the extractor (a missed match costs one redundant sentence; a false match costs the item).
_SPOKEN_LETTER = re.compile(r"\b(?:answer is|answer is option|option|is)\s+\(?([a-d])(?:[\.,:\)]|$)")


def result_letter(text: str) -> str | None:
    m = _RESULT_LETTER.search(text or "")
    return m.group(1).upper() if m else None


def spoken_letter(text: str) -> str | None:
    low = (text or "").lower()
    m = _SPOKEN_LETTER.search(low)
    if m:
        return m.group(1).upper()
    m = re.search(r"\banswer is\s+([b-d])\b", low)  # "the answer is c 13.15 molar" (bare "a" is the article)
    return m.group(1).upper() if m else None


class Conductor(DefaultConductor):
    def __init__(self, genome) -> None:  # type: ignore[no-untyped-def]
        super().__init__(genome)
        self.mcq_completion = bool(self.cfg.get("mcq_completion", True))
        self.window_ms = int(self.cfg.get("mcq_completion_window_ms", 45000))
        self.n_letters = int(self.cfg.get("mcq_option_letters", 3))
        self._completed: set[str] = set()  # task ids already nudged
        self.letter_check = bool(self.cfg.get("mcq_letter_check", True))
        self.letter_window_ms = int(self.cfg.get("mcq_letter_window_ms", 60000))
        self.letter_min_words = int(self.cfg.get("mcq_letter_min_words", 6))
        self._letter_done: set[tuple[str, int]] = set()
        self._letter_nudged: set[tuple[str, int]] = set()

    def on_frontend_event(self, ctx: HarnessContext, ev: Any) -> list[FrontendCommand]:
        cmds = list(super().on_frontend_event(ctx, ev))
        if ev.type == "agent_transcript" and getattr(ev, "final", True):
            cmds += self._letter_check(ctx, (ev.text or "").strip())
            return cmds
        if not self.mcq_completion or ev.type != "user_transcript" or not ev.final:
            return cmds
        text = (ev.text or "").strip()
        if not text or not (has_options(text, self.n_letters) or _ASK.search(text)):
            return cmds
        if not ctx.capabilities.response_request:
            return cmds
        rec = self._stem_only_task(ctx, text)
        if rec is None:
            return cmds
        self._completed.add(rec.task_id)
        stem = rec.spec.objective.strip()
        # the transcript may already restate the stem (the whole utterance settled after the handoff)
        full = text if _restates(text, stem) else f"{stem} {text}"
        instr = (
            "The user has just finished their question by listing the answer options. "
            "Call refine_task now, once, with objective set to the complete question exactly as follows, and say nothing: "
            f"\"{full}\""
        )
        ctx.decide("conductor", "mcq_completion", task_id=rec.task_id, version=rec.version, letters=sorted(option_letters(text)), objective=full[:200])
        cmds.append(FrontendCommand.request_response(instr, origin="conductor"))
        return cmds

    # -- letter check: the frontend narrated a multiple-choice result without the option letter ----
    def _letter_check(self, ctx: HarnessContext, said: str) -> list[FrontendCommand]:
        """Observed (6/119 MCQ items): the worker answers "The answer is B, 200°F ..." and the frontend
        paraphrases it into "The maximum air temperature ... is 200°F", dropping the letter the
        question asked for. The narration is checked against the letter patterns the official
        extractor accepts; when none is present, one response.create asks for the one-sentence
        form. A short acknowledgement ("Let me handle that.") is not a narration and is skipped."""
        if not self.letter_check or not said or not ctx.capabilities.response_request:
            return []
        rec = self._delivered_mcq_task(ctx)
        if rec is None:
            return []
        key = (rec.task_id, rec.version)
        letter = result_letter(rec.result.spoken_answer if rec.result is not None else "")
        if letter is None:
            return []
        if spoken_letter(said) is not None:
            self._letter_done.add(key)
            return []
        if len(said.split()) < self.letter_min_words:
            return []  # an acknowledgement, not the narration
        if key in self._letter_nudged:
            return []
        self._letter_nudged.add(key)
        ctx.decide("conductor", "mcq_letter_missing", task_id=rec.task_id, version=rec.version, letter=letter, said=said[:160])
        instr = f"Your last sentence left out the option letter the user asked for. Say exactly this and nothing else: \"The answer is {letter}.\""
        return [FrontendCommand.request_response(instr, origin="conductor")]

    def _delivered_mcq_task(self, ctx: HarnessContext) -> Any | None:
        now = ctx.now
        best = None
        for rec in ctx.ledger.all_records():
            if rec.delivered_ms is None or rec.result is None or now - rec.delivered_ms > self.letter_window_ms:
                continue
            if (rec.task_id, rec.version) in self._letter_done:
                continue
            if rec.spec.constraints.get("frontend_calls"):
                continue
            if result_letter(rec.result.spoken_answer) is None:
                continue
            if best is None or rec.delivered_ms > best.delivered_ms:
                best = rec
        return best

    def _stem_only_task(self, ctx: HarnessContext, options_text: str) -> Any | None:
        now = ctx.now
        recs = [r for r in ctx.ledger.all_records() if now - r.accepted_ms <= self.window_ms]
        for rec in reversed(recs):
            if rec.task_id in self._completed:
                return None
            obj = rec.spec.objective or ""
            if rec.spec.constraints.get("frontend_calls"):
                return None  # an execution task, not a question
            if has_options(obj, self.n_letters):
                return None  # the frontend already handed over the full question
            return rec
        return None


def _words(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split() if len(w) > 2}


def _restates(text: str, stem: str) -> bool:
    """True when ``text`` contains (most of) ``stem``: the settled transcript of the whole utterance."""
    ws, wt = _words(stem), _words(text)
    if not ws:
        return False
    return len(ws & wt) / len(ws) >= 0.8
