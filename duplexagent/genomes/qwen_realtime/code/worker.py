"""Demo worker: the voice model decides whether environment functions are in play.

Intake records the voice model's native environment-function calls on
``spec.constraints["frontend_calls"]``. Two regimes follow:

* Native call(s) present: the task is an *execution* task. The voice model heard the audio
  directly, so its calls are authoritative: the deployment executes them verbatim
  (``WorkerRequest.forced_tool_calls``; argument types coerced to the function schemas by the
  backend) and the backend model only narrates the outcome, with further calls disabled. This
  removes the failure modes seen when a text model re-derived the calls from the transcript
  (dropped arguments, "corrected" numbers from garbled ASR, fan-out over unrequested values,
  extra distractor calls). ``worker/config.json`` ``execute_frontend_calls: false`` restores the
  model-executes regime with the strict instructions.
* No native call: the voice model saw the same environment functions and selected none, so the
  request is routed to knowledge. Environment functions are withheld from the backend entirely
  (``environment_tools=False``); the backend answers from knowledge or its own skills. This
  prevents false tool calls on irrelevant-function queries, where a text model offered a
  plausible-looking function might otherwise call it with invented arguments.

Multiple-choice answers are formatted consistently for the ear and downstream extractors
("The answer is B, ...") so the speech frontend only has to repeat them.
"""

from __future__ import annotations

import json
import re
from typing import Any

from duplexagent.core.task import TaskSpec, WorkerResult
from duplexagent.harness.base import HarnessContext, WorkerRequest
from duplexagent.harness.worker import Worker as DefaultWorker

# "the answer is a," / "the correct answer is (c) 13.15" -> upper-case letter, one form
_ANSWER_LETTER = re.compile(r"^(\s*(?:the\s+)?(?:correct\s+)?answer\s+is\s*:?\s*)\(?([A-Da-d])\)?(?![A-Za-z])", re.I)

_DEFAULT_MCQ_LINE = "Answer format: state the chosen option letter first, then one short justification."


def _fmt_call(c: dict[str, Any]) -> str:
    return f"{c.get('name')}({json.dumps(c.get('arguments') or {}, ensure_ascii=False)})"


class Worker(DefaultWorker):
    def parse_response(self, spec: TaskSpec, raw: dict[str, Any], latency_ms: int) -> WorkerResult:
        res = super().parse_response(spec, raw, latency_ms)
        if res.status == "ok" and res.spoken_answer:
            m = _ANSWER_LETTER.match(res.spoken_answer)
            if m:
                # one canonical opening the frontend tends to repeat and the extractor always reads
                rest = res.spoken_answer[m.end():].lstrip()
                sep = "" if (not rest or rest[0] in ".,:;!?") else ", "
                res.spoken_answer = f"The answer is {m.group(2).upper()}{sep}{rest}"
        return res

    def build_request(self, ctx: HarnessContext, spec: TaskSpec) -> WorkerRequest:
        req = super().build_request(ctx, spec)
        if len(req.messages) < 2 or req.route == "agent":
            return req
        msg = dict(req.messages[-1])
        content = str(msg.get("content", ""))
        if spec.constraints.get("answer_format") == "mcq_letter":
            content = content.replace(
                _DEFAULT_MCQ_LINE,
                "Answer format: spoken_answer must begin exactly with 'The answer is <letter>, <option text>.' followed by at most one short sentence of justification.",
            )
        calls: list[dict[str, Any]] = list(spec.constraints.get("frontend_calls") or [])
        if calls:
            if self.cfg.get("execute_frontend_calls", True):
                # the deployment executes the voice model's calls verbatim (types coerced to the
                # function schemas); the backend model only narrates the outcome
                done: list[dict[str, Any]] = list(spec.constraints.get("sibling_calls_done") or [])
                req.forced_tool_calls = [{"name": c.get("name"), "arguments": c.get("arguments") or {}} for c in calls] + [
                    {"name": c.get("name"), "arguments": c.get("arguments") or {}, "executed": True} for c in done
                ]
                req.tools_after_forced = bool(self.cfg.get("add_uncovered_calls", True))
                lines = [
                    "Execution task. The voice model heard the user directly and chose these environment-function calls; "
                    "they have already been executed for you (see the tool results):"
                ]
                lines += [f"- {_fmt_call(c)}" for c in calls]
                if done:
                    lines.append("Calls made for the same user turn by a sibling task (already reported to the user):")
                    lines += [f"- {_fmt_call(c)}" for c in done]
                if req.tools_after_forced:
                    lines.append(
                        "These executed calls are final: never re-issue one, with the same or different arguments, and never "
                        "'correct' them from the transcript. Only if the transcript contains a further, separate, explicit request "
                        "that none of the executed calls covers and that a listed function does exactly, with every required "
                        "argument stated, call that function once now (one call per such request). Otherwise call nothing. "
                        "Then, in spoken_answer, confirm in one short sentence what was done for the user, naming the items "
                        "(no argument names, no field names). If a tool result contains an error, say so plainly."
                    )
                else:
                    lines.append(
                        "Do not call anything. In spoken_answer, confirm in one short sentence what was done for the user, "
                        "naming the items (no argument names, no field names). If a tool result contains an error, say so plainly."
                    )
            else:
                lines = [
                    "Execution task. The voice model heard the user directly and chose these environment-function calls "
                    "(authoritative; any transcript above is speech recognition and garbles names, numbers and terms more "
                    "often than the voice model does, so never 'correct' a value from the transcript):"
                ]
                lines += [f"- {_fmt_call(c)}" for c in calls]
                done = list(spec.constraints.get("sibling_calls_done") or [])
                if done:
                    lines.append("Calls already made for this same user turn by a sibling task (do not repeat them):")
                    lines += [f"- {_fmt_call(c)}" for c in done]
                lines.append(
                    "Make exactly the calls in the first list, all in your first tool round, with the same argument values "
                    "(only convert types to match the function schema: numbers as numbers, whole numbers as integers, "
                    "JSON-looking strings as the list or object they encode). Do not add, drop, split or merge calls, and do "
                    "not call anything else. Then report briefly what was done."
                )
            content += "\n\n" + "\n".join(lines)
        else:
            req.environment_tools = False
            if self.cfg.get("knowledge_gate_note", True):
                content += (
                    "\n\nThe voice assistant routed this request to knowledge (it saw the environment's functions and "
                    "chose none). Answer from your own knowledge or skills; there is no environment function to call."
                )
        msg["content"] = content
        req.messages[-1] = msg
        return req
