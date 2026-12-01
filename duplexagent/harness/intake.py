"""Intake: raw frontend handoff signal -> validated TaskSpec or task control.

Guards (protected by tests): Intake never creates a task without a frontend
signal; it may *repair* the signal (parse arguments, fill the objective from
settled ASR, map aliases) but never invents a delegation from ASR alone.

Judgments are not made here. Each one is a named decision asked through
``ctx.decisions`` and declared in ``genome/intake/decisions.json``:

  ``control``     a delegation arrived while work runs: aside / status / refine / replace / cancel
  ``preempt``     a user turn settled while work runs, before any tool call (same answers)
  ``contradict``  does the tool call's objective contradict what the user just said?
  ``kind``        compute / research / action / answer
  ``named``       which running task a control utterance names
  ``targets``     is a control utterance about this task?

The decision model (JEV) answers; the spec's declared ``fallback`` rules answer when
it abstains. Every ask is one ``jev`` trace row. What this file keeps is structure:
signal repair, objective binding, target selection and ledger-facing bookkeeping.

Editable data surfaces:
  ``genome/intake/decisions.json``  state, prompt, criteria, gates, examples and fallback per decision
  ``genome/intake/config.json``     objective binding, lead-in phrases, conflict groups, stopwords
"""

from __future__ import annotations

import re
from typing import Any

from duplexagent.core.events import HandoffSignal
from duplexagent.core.task import TaskRelation, TaskSpec
from duplexagent.decisions import Verdict
from duplexagent.harness.base import Genome, HarnessContext, IntakeDecision, IntakeModule
from duplexagent.harness.textutil import extract_markers, norm_space, parse_arguments

CANONICAL = {"spawn_task", "replace_task", "refine_task", "cancel_task", "task_status"}
DEFAULT_ALIASES = {
    "spawn_work": "spawn_task",
    "spawn_thinking": "spawn_task",
    "do_task": "spawn_task",
    "delegate": "spawn_task",
    "background_task": "spawn_task",
    "update_task": "refine_task",
    "task_start": "spawn_task",  # legacy nested task-tool schema (task_start / task_send / task_resolve)
    "task_send": "refine_task",
    "cancel_work": "cancel_task",
    "get_work_status": "task_status",
    "status": "task_status",
}

_ZH = re.compile(r"[\u4e00-\u9fff]")
_MCQ = re.compile(r"\b(?:option|choice)?\s*\(?([A-D])\)?[\.\):]", re.I)

_DEFAULT_REFINE_CUES = ["actually", "no,", "instead", "make it", "change that", "wait,", "not that", "i meant"]
_DEFAULT_REPLACE_CUES = ["never mind", "nevermind", "forget it", "forget that", "scrap that", "drop that", "different question"]
_DEFAULT_CANCEL_CUES = ["stop", "cancel", "don't need", "do not need", "forget it", "never mind", "leave it", "drop it"]
_DEFAULT_KIND_RULES = {
    "compute": ["calculate", "compute", "how much is", "times", "plus", "minus", "divided", "percent", "square root"],
    "research": ["search", "look up", "latest", "news", "weather", "price", "today", "current", "who won"],
    "action": ["send", "book", "schedule", "set a", "remind", "order", "turn on", "turn off", "call "],
}
# Function words dropped before a control utterance is compared with a task. What is
# left is whatever the user named. Data, not logic: ``intake/config.json`` may replace it.
_DEFAULT_STOPWORDS = (
    "cancel please stop task tasks that this them just want need drop leave forget never mind dont "
    "building build make searching search check help there"
).split()
_DEFAULT_ZH_STOPWORDS = (
    "任务 取消掉 停掉 停止 停下 取消 那个 这个 一下 帮我 请你 不想 不要 别再 不用 不做 算了 一个 做的 的 把 了 掉 请 啊 呢 吧 我 你 想 做"
).split()
_NEGATED_CLAUSE = re.compile(r"(?:不想|不要|别再|不用|不做|don'?t want|do not want)[^，。！？,.!?\n]{0,40}", re.I)

_CONTROL_CRITERIA = {
    "aside": "Small talk, thanks, a side question, or a plain new request that does not reject or correct the running work. Telling the agent to wait, or that you are talking to someone else, leaves the running work alone.",
    "status": "Asks how the running work is going or whether it is done, and does not change or stop it.",
    "refine": "Keeps the same task and changes a detail: the place, the day, a number, or the wording.",
    "replace": "Drops the running work and asks for different work. Stopping without asking for something else is not replace.",
    "cancel": "Stops the running work and does not ask for something else. Naming which task to stop is still cancel.",
}
_CONTROL_INSTRUCTIONS = (
    "What should happen to work that is already running? The text is speech recognition. It may contain a wrong word, "
    "a repeated word, or a filler such as um or uh. Judge what was asked. Do not treat a misheard word as a new subject. "
    "A plain request that does not reject the running work leaves it alone."
)


class Intake(IntakeModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("intake")
        tools = genome.json("policy", "tools.json", {})
        self.aliases = {**DEFAULT_ALIASES, **tools.get("aliases", {})}
        self.objective_source = self.cfg.get("objective_source", "call_then_asr")
        self.infer_relation = bool(self.cfg.get("infer_relation", True))
        # Lead-in phrases. They no longer decide anything on their own: ``replace_cues`` are
        # stripped from the front of a replacement so the worker sees only the new request,
        # and all three seed the built-in fallback of a genome that declares no ``control``.
        self.refine_cues = [c.lower() for c in self.cfg.get("refine_cues", _DEFAULT_REFINE_CUES)]
        self.replace_cues = [c.lower() for c in self.cfg.get("replace_cues", _DEFAULT_REPLACE_CUES)]
        self.cancel_cues = [c.lower() for c in self.cfg.get("cancel_cues", _DEFAULT_CANCEL_CUES)]
        self.cancel_max_words = int(self.cfg.get("cancel_max_words", 10))
        self.kind_rules: dict[str, list[str]] = self.cfg.get("kind_rules", _DEFAULT_KIND_RULES)
        self.idle_max_words = int(self.cfg.get("idle_max_words", 8))
        self.min_objective_chars = int(self.cfg.get("min_objective_chars", 3))
        # Words of which a request holds at most one ("today" / "tomorrow"). When the call and
        # the user's words pick different members and the model abstains, the user's words win.
        self.conflict_groups = [[str(w).lower() for w in g] for g in self.cfg.get("conflict_groups", [["today", "tomorrow", "tonight"]])]
        self.stopwords = frozenset(str(w).lower() for w in self.cfg.get("stopwords", _DEFAULT_STOPWORDS))
        self.zh_stopwords = tuple(sorted((str(w) for w in self.cfg.get("zh_stopwords", _DEFAULT_ZH_STOPWORDS)), key=len, reverse=True))
        marker = genome.json("policy").get("text_marker", {})
        self.marker = (marker.get("open", "<delegate>"), marker.get("close", "</delegate>"))
        self._defaults = self._builtin_specs()

    # ------------------------------------------------------------------ #
    # decisions
    # ------------------------------------------------------------------ #
    def _builtin_specs(self) -> dict[str, dict[str, Any]]:
        """Specs used for a decision the genome does not declare. The fallback rules are the
        cue lists of ``intake/config.json``, so a genome written before decisions.json keeps
        its behaviour when the model is off."""
        control = {
            "type": "choice",
            "state": "{user}",
            "instructions": _CONTROL_INSTRUCTIONS,
            "criteria": dict(_CONTROL_CRITERIA),
        }
        return {
            "control": {
                **control,
                "fallback": {
                    "rules": [
                        {"answer": "cancel", "contains": self.cancel_cues, "max_words": self.cancel_max_words, "excludes": ["?"]},
                        {"answer": "replace", "starts_with": self.replace_cues},
                        {"answer": "refine", "starts_with": self.refine_cues},
                    ]
                },
            },
            "preempt": {
                **control,
                "fallback": {
                    "rules": [
                        {"answer": "status", "regex": [r"\b(how(?:'s| is) (?:it|the|that)|what(?:'s| is) the status|are you done|is it (?:done|ready|finished)|still working)\b"]},
                        {"answer": "replace", "regex": [r"\b(?:forget that|forget it|never mind|nevermind|scrap that|drop that)\b.{8,}"]},
                        {
                            "answer": "cancel",
                            "regex": [r"^(?:(?:oh|okay|ok|wait|actually|no|nope),?\s+)*(?:please |can you |could you |just )?(?:cancel|stop|never mind|forget it|drop it|leave it|i don't need|i do not need)\b"],
                            "max_words": max(self.cancel_max_words, 16),
                            "excludes": ["?"],
                        },
                        {"answer": "refine", "regex": [r"\b(?:don'?t want|do not want|not that|i meant|change that|make it)\b|^(?:no+\b|instead\b)"]},
                    ]
                },
            },
            "idle": {
                "type": "choice",
                "state": "{user}",
                "instructions": "Nothing is running right now. Is this a request for new work, or only a remark about work that is already finished or stopped?",
                "criteria": {
                    "request": "Asks for something: a question, a lookup, a calculation, an action. Any request, however short.",
                    "cancel": "Only dismisses or stops earlier work and asks for nothing new.",
                    "status": "Only asks how earlier work is going or whether it is done.",
                },
                "min_confidence": 0.5,
                "fallback": {"rules": [{"answer": "cancel", "contains": self.cancel_cues, "max_words": min(self.cancel_max_words, 9), "excludes": ["?"]}], "default": "request"},
            },
            "contradict": {
                "type": "noul",
                "state": "Tool call objective:\n{call}\n\nUser just said:\n{user}",
                "instructions": (
                    "Does the tool call name a different subject, place, day, or number than the user just said? "
                    "A shorter wording of the same request is not a contradiction. "
                    "A call that drops the correction the user just spoke is a contradiction."
                ),
            },
            "kind": {
                "type": "choice",
                "state": "{objective}",
                "instructions": "What kind of work is this request?",
                "criteria": {
                    "compute": "Arithmetic or a calculation.",
                    "research": "Weather, news, a web lookup, a price, or anything that needs fresh information.",
                    "action": "Build or change a page, a game, a program, or take an action such as booking or sending.",
                    "answer": "A question the assistant can answer with no tool and no long task.",
                },
                "fallback": {"rules": [{"answer": kind, "contains": words} for kind, words in self.kind_rules.items() if words], "default": "answer"},
            },
            "named": {
                "type": "choice",
                "state": "{user}",
                "instructions": "Which running task is the user talking about? Pick latest when the user does not name a task, as in 'cancel that' or 'how is it going'.",
                "criteria": {"latest": "The user did not name a particular task."},
            },
            "targets": {
                "type": "noul",
                "state": "User said:\n{user}\n\nTask:\n{task}",
                "instructions": "Is the user talking about this task? True when they name its subject. False when they name a different subject. A bare 'cancel that' does not name a task.",
            },
        }

    def ask(self, ctx: HarnessContext, name: str, *, options: dict[str, str] | None = None, ref: dict[str, Any] | None = None, **values: Any) -> Verdict:
        """Ask ``intake.<name>``. The genome's spec wins; the built-in is used when it declares none."""
        return ctx.decisions.ask(f"intake.{name}", default=self._defaults.get(name), options=options, ref=ref, **values)

    def _running(self, ctx: HarnessContext, active: list[Any]) -> list[str]:
        return [task_line(ctx, rec)[:240] for rec in active]

    def control(self, ctx: HarnessContext, *, user: str, call: str = "", active: list[Any] | None = None, site: str = "control", ref: dict[str, Any] | None = None) -> Verdict:
        """What a turn does to work already running: the one question both sites ask."""
        active = active if active is not None else ctx.ledger.active_tasks()
        return self.ask(ctx, site, user=user, call=call, running=self._running(ctx, active), recent=_recent(ctx), ref=ref)

    def pick_target(self, ctx: HarnessContext, text: str, active: list[Any]) -> Any | None:
        """The live task a turn without a task id is about: the only one, or the one it names."""
        if len(active) <= 1:
            return active[-1] if active else None
        return self.best_control_target(ctx, text, active)

    # ------------------------------------------------------------------ #
    def parse(self, ctx: HarnessContext, signal: HandoffSignal) -> IntakeDecision:
        name, args, repairs = self._canonicalise(signal)
        if name not in CANONICAL:
            return IntakeDecision(valid=False, control="ignore", reason=f"unknown_tool:{signal.name}", repairs=repairs)

        ref = {"call_id": signal.call_id}
        active = ctx.ledger.active_tasks()
        uttered = ctx.memory.settled_user_text(ctx.now)
        target = str(args.get("task_id") or "").strip()
        if target and not ctx.ledger.get(target):
            repairs.append("unknown_task_id_dropped")
            target = ""
        # A coding-agent window the user named ("tell window 2 to...", "stop the cursor one").
        # The call is about the task that window is running, when it runs one.
        hint, win, win_task = self._window_hint(ctx, args, repairs)
        if name == "task_status" and (args.get("list_windows") or hint.get("window") in ("all", "*")):
            return IntakeDecision(valid=True, control="status", reason="list_windows", repairs=repairs)
        if win is not None and name == "cancel_task":
            if win_task:
                repairs.append("cancel_by_window")
                return IntakeDecision(valid=True, control="cancel", target_task_id=win_task, repairs=repairs)
            return IntakeDecision(valid=True, control="cancel", reason="nothing_to_cancel", repairs=repairs)
        if win is not None and name == "task_status":
            known = win.task_id if win.task_id and ctx.ledger.get(win.task_id) else ""
            return IntakeDecision(valid=True, control="status", target_task_id=known, reason=f"window:{win.n}", repairs=repairs)
        if win_task and name in {"spawn_task", "refine_task", "replace_task"}:
            # an instruction for a window that is working: it joins that task, which stops
            # the step under way and continues the same agent session with both instructions
            if name != "replace_task":
                name = "refine_task"
            target = win_task
            repairs.append("window_busy_joined")
        if name == "cancel_task":
            # A correction already asked for refine. Some frontends call cancel_task anyway
            # when that result comes back; that is not a cancel.
            if active and self.control(ctx, user=uttered, active=active, site="preempt", ref=ref).value in {"refine", "replace"}:
                repairs.append("cancel_not_requested")
                return IntakeDecision(valid=True, control="cancel", reason="not_requested", repairs=repairs)
            asked = ctx.ledger.get(target) if target else None
            if asked is not None and not asked.active:
                # The model often repeats an id it already finished. Cancel the live one.
                repairs.append("cancel_inactive_target")
                target = ""
                asked = None
            spoken_win = _window_in_speech(ctx, uttered)
            if asked is not None and spoken_win is not None and spoken_win.task_id != asked.task_id:
                # "stop window 2" with window 1's id: the number the user said wins
                live = ctx.ledger.get(spoken_win.task_id) if spoken_win.task_id else None
                repairs.append("cancel_window_named_in_speech")
                if live is None or not live.active:
                    return IntakeDecision(valid=True, control="cancel", reason="nothing_to_cancel", repairs=repairs)
                return IntakeDecision(valid=True, control="cancel", target_task_id=live.task_id, repairs=repairs)
            if asked is not None and len(active) == 1 and self.content_pieces(uttered) and not self.control_targets(ctx, uttered, task_line(ctx, asked)):
                # One task runs and the user named something else. With several running, the
                # model chose among them with their names in view: its id stands.
                repairs.append("cancel_subject_mismatch")
                target = ""
            if not target and active:
                picked = self.best_control_target(ctx, uttered, active)
                if picked is not None:
                    target = picked.task_id
                    repairs.append("cancel_retargeted_to_active")
                elif self.content_pieces(uttered):
                    repairs.append("cancel_subject_mismatch")
                    return IntakeDecision(valid=True, control="cancel", reason="subject_mismatch", repairs=repairs)
            if not target:
                return IntakeDecision(valid=True, control="cancel", reason="nothing_to_cancel", repairs=repairs)
            return IntakeDecision(valid=True, control="cancel", target_task_id=target, repairs=repairs)
        if name == "task_status":
            # An id the model passed stands when that task is live or the user named it; one it
            # only remembered from an earlier task gives way to the task the user means. Hold
            # answers with every window and task besides, so a wrong pick is still visible.
            asked = ctx.ledger.get(target) if target else None
            if asked is not None and not asked.active and active and not (self.content_pieces(uttered) and self.control_targets(ctx, uttered, task_line(ctx, asked))):
                repairs.append("status_retargeted_to_live")
                asked = None
            if asked is None:
                picked = (self.pick_target(ctx, uttered, active) if active else None) or ctx.ledger.latest()
                if picked is not None:
                    repairs.append("status_defaulted")
                    target = picked.task_id
            return IntakeDecision(valid=True, control="status", target_task_id=target, repairs=repairs)
        if not target and name == "refine_task":
            if active:
                picked = self.pick_target(ctx, uttered, active) or active[-1]
                target = picked.task_id
                repairs.append("target_defaulted_to_latest" if picked is active[-1] else "target_named_in_speech")
            else:
                # the work has already finished; a follow-up change still belongs to it,
                # so the coding-agent window and the earlier requirements are kept
                last = ctx.ledger.latest()
                if last is not None:
                    target = last.task_id
                    repairs.append("refine_continues_latest")

        objective = self._objective(ctx, args, repairs)
        if len(objective) < self.min_objective_chars:
            return IntakeDecision(valid=False, control="ignore", reason="empty_objective", repairs=repairs)

        # Duplicate handoff: a native tool-caller that emits several calls for one utterance
        # yields several spawn_task signals with the same objective within one turn. One task
        # per request; the extra signals are acknowledged as duplicates.
        if name == "spawn_task" and active:
            dup = self._duplicate_of(ctx, objective, active)
            if dup is not None:
                repairs.append("duplicate_handoff")
                return IntakeDecision(valid=True, control="ignore", reason="duplicate_handoff", target_task_id=dup.task_id, repairs=repairs)

        relation = TaskRelation(kind="new")
        if name == "refine_task":
            if target:
                relation = TaskRelation(kind="refine", target_task_id=target, rationale="explicit_refine_tool")
            else:
                repairs.append("refine_without_target_treated_as_new")
        elif name == "replace_task":
            asked = ctx.ledger.get(target) if target else None
            if asked is None or not asked.active:
                # the model often repeats an id it already finished: replace the live task
                if target:
                    repairs.append("replace_inactive_target")
                picked = self.pick_target(ctx, uttered or objective, active)
                target = picked.task_id if picked is not None else ""
            if target:
                relation = TaskRelation(kind="replace", target_task_id=target, rationale="explicit_replace_tool")
                objective = self.strip_lead_in(objective) or objective
            else:
                repairs.append("replace_without_target_treated_as_new")
        elif self.infer_relation and active:
            # The frontend opened a plain spawn while work is running. Whether that work
            # survives is a decision, asked on the user's own words when they have settled.
            verdict = self.control(ctx, user=uttered or objective, call=objective, active=active, ref=ref)
            latest = active[-1].task_id
            if verdict.value in {"cancel", "replace", "refine"} and len(active) > 1:
                picked = self.pick_target(ctx, uttered or objective, active)
                if picked is None:
                    # it names nothing that runs: new work, and every window keeps its own
                    repairs.append("control_target_unnamed")
                    verdict = Verdict(decision="intake.control", value="aside", source="no_target")
                else:
                    latest = picked.task_id
            if verdict.value == "cancel":
                repairs.append("cancel_inferred")
                return IntakeDecision(valid=True, control="cancel", target_task_id=latest, reason=f"control:{verdict.source}", repairs=repairs)
            if verdict.value == "status":
                # a status question sent through the delegation tool is not new work
                repairs.append("status_inferred")
                return IntakeDecision(valid=True, control="status", target_task_id=latest, reason=f"control:{verdict.source}", repairs=repairs)
            if verdict.value == "replace":
                rest = self.strip_lead_in(objective)
                if rest is None:
                    repairs.append("cancel_inferred")
                    return IntakeDecision(valid=True, control="cancel", target_task_id=latest, reason=f"control:{verdict.source}", repairs=repairs)
                relation = TaskRelation(kind="replace", target_task_id=latest, rationale=f"control:{verdict.source}")
                repairs.append("relation_inferred_replace")
                objective = rest
            elif verdict.value == "refine":
                relation = TaskRelation(kind="refine", target_task_id=latest, rationale=f"control:{verdict.source}")
                repairs.append("relation_inferred_refine")

        elif self.infer_relation and name == "spawn_task" and not active and ctx.ledger.latest() is not None and len((uttered or objective).split()) <= self.idle_max_words:
            # Nothing is running, earlier work exists, and the call is a few words. Some
            # frontends send "never mind" or "any update?" through the delegation tool after
            # the work is over; that is a remark about finished work, not a task.
            verdict = self.ask(ctx, "idle", user=uttered or objective, call=objective, recent=_recent(ctx), ref=ref)
            if verdict.value == "cancel":
                repairs.append("idle_dismissal")
                return IntakeDecision(valid=True, control="cancel", reason="nothing_to_cancel", repairs=repairs)
            if verdict.value == "status":
                last = ctx.ledger.latest()
                if last is not None:
                    repairs.append("idle_status")
                    return IntakeDecision(valid=True, control="status", target_task_id=last.task_id, reason=f"idle:{verdict.source}", repairs=repairs)

        if relation.kind == "refine":
            prev = ctx.ledger.get(relation.target_task_id)
            if prev is not None:
                objective = self._merge_refinement(prev.spec.objective, objective)

        spec = TaskSpec(
            objective=objective,
            kind=self._kind(ctx, objective),
            relation=relation,
            raw_call={"name": signal.name, "arguments": signal.arguments, "channel": signal.channel, "call_id": signal.call_id, **({"assisted": signal.assisted} if signal.assisted else {})},
            settled_asr=uttered,
            recent_turns=ctx.memory.recent_turns(),
            prior_results=ctx.memory.prior_results(),
            constraints={**self._constraints(objective, ctx), **({"agent": hint} if hint else {})},
            repairs=list(repairs),
        )
        return IntakeDecision(valid=True, control="delegate", spec=spec, repairs=repairs)

    @staticmethod
    def _window_hint(ctx: HarnessContext, args: dict[str, Any], repairs: list[str]) -> tuple[dict[str, str], Any, str]:
        """(hint for the worker, the named window or None, the live task it runs or "")."""
        window = norm_space(str(args.get("window") or args.get("session") or ""))
        agent = norm_space(str(args.get("agent") or "")).lower()
        hint = {k: v for k, v in (("window", window), ("agent", agent)) if v}
        registry = ctx.extra.get("agent_windows")
        if not window or registry is None or window.lower() in ("new", "all", "*", "新", "新窗口"):
            return hint, None, ""
        win = registry.find(window, agent=agent if agent in (ctx.extra.get("agents") or []) else "")
        if win is None:
            repairs.append("window_not_found")
            return {k: v for k, v in hint.items() if k != "window"}, None, ""
        hint["window"] = win.name
        rec = ctx.ledger.get(win.task_id) if win.task_id else None
        return hint, win, rec.task_id if rec is not None and rec.active else ""

    def _duplicate_of(self, ctx: HarnessContext, objective: str, active: list[Any]) -> Any | None:
        # ``active`` holds only in-flight tasks, so the default (no window) means: while a
        # task with this objective is in flight, a new spawn_task for it is the same request.
        # A positive ``duplicate_window_ms`` narrows that to recently accepted tasks.
        window = int(self.cfg.get("duplicate_window_ms") or 0)
        key = _norm_key(objective)
        for rec in active:
            if window > 0 and ctx.now - rec.accepted_ms > window:
                continue
            if _norm_key(rec.spec.objective) == key:
                return rec
        return None

    # ------------------------------------------------------------------ #
    def _canonicalise(self, signal: HandoffSignal) -> tuple[str, dict[str, Any], list[str]]:
        repairs: list[str] = []
        raw_name = (signal.name or "").strip()
        args_raw: Any = signal.arguments
        if signal.channel == "text_marker":
            # arguments hold the marker body: {"tool": ..., "objective": ...}
            body = signal.arguments if isinstance(signal.arguments, str) else ""
            inner = extract_markers(body, *self.marker) if body else []
            payload = inner[0] if inner else body
            args, r = parse_arguments(payload)
            repairs += r
            if "name" in args and isinstance(args.get("arguments"), (dict, str)) and "objective" not in args:
                # Nested tool-call payload: {"name": "task_start", "arguments": {...}}
                raw_name = str(args.pop("name"))
                inner_args, r2 = parse_arguments(args.pop("arguments"))
                repairs += r2 + ["nested_tool_call_flattened"]
                args = {**inner_args, **args}
            else:
                raw_name = str(args.pop("tool", raw_name or "spawn_task"))
            args_raw = args
        args, r = parse_arguments(args_raw)
        repairs += r
        # Legacy task-tool trio: task_start(name) / task_send(task, lane) / task_resolve(task, action)
        if raw_name == "task_resolve":
            action = str(args.get("action", "cancel")).lower()
            raw_name = "cancel_task" if action == "cancel" else "task_status"
            repairs.append(f"task_resolve:{action}")
        if raw_name in ("task_start", "task_send") and "objective" not in args:
            # This schema sends only a display label; bind the actual objective from settled ASR.
            # Keep the label out of objective fields so _objective falls through to settled ASR.
            label = args.pop("name", None) if raw_name == "task_start" else args.pop("task", None)
            if label:
                args["display_name"] = str(label)
                repairs.append("objective_bound_to_asr_turn")
        name = self.aliases.get(raw_name, raw_name)
        if name != raw_name:
            repairs.append(f"alias:{raw_name}->{name}")
        if name not in CANONICAL and raw_name == "":
            name = "spawn_task"
            repairs.append("missing_name_defaulted")
        return name, args, repairs

    def _objective(self, ctx: HarnessContext, args: dict[str, Any], repairs: list[str]) -> str:
        from_call = norm_space(str(args.get("objective") or args.get("query") or args.get("task") or args.get("request") or ""))
        from_asr = norm_space(ctx.memory.settled_user_text(ctx.now))
        mode = self.objective_source
        if mode == "asr_then_call":
            if from_asr:
                if from_call and from_call != from_asr:
                    repairs.append("objective_from_asr_over_call")
                return from_asr
            if from_call:
                repairs.append("objective_from_call_fallback")
            return from_call
        if mode == "merge":
            if from_call and from_asr and from_call.lower() not in from_asr.lower():
                repairs.append("objective_merged")
                return f"{from_asr} (frontend summary: {from_call})"
            return from_asr or from_call
        # call_then_asr (default): the frontend's wording, unless it lost what the user said.
        if from_call:
            if not from_asr or _norm_key(from_call) == _norm_key(from_asr):
                return from_call
            if _short_fragment(from_asr) and len(from_call) > len(from_asr) + 4:
                # a misheard scrap ("Tennis.") is not the request the call spells out
                repairs.append("objective_call_over_short_asr")
                return from_call
            # refine_task {"objective": "Beijing"} drops the correction the user just spoke.
            # A fragment is not the request. A full sentence the model already copied must
            # not be replaced by the whole turn, or a rejected subject stays in the objective.
            if _short_fragment(from_call) and len(from_asr) >= len(from_call) + 20:
                repairs.append("objective_asr_over_short_call")
                return from_asr
            verdict = self.ask(ctx, "contradict", call=from_call[:400], user=from_asr[:400], recent=_recent(ctx))
            if verdict.value is True:
                repairs.append("objective_asr_over_call")
                return from_asr
            if verdict.value is None and self._slot_conflict(from_call, from_asr):
                # The model did not answer and the two texts pick different members of a
                # declared conflict group (today / tomorrow): the user's own words win.
                ctx.decide("intake", "structural_fallback", decision="intake.contradict", rule="conflict_groups")
                repairs.append("objective_asr_slot_over_call")
                return from_asr
            return from_call
        if from_asr:
            repairs.append("objective_from_asr")
            return from_asr
        label = norm_space(str(args.get("display_name") or ""))
        if label:
            repairs.append("objective_from_display_name_fallback")
        return label

    def _slot_conflict(self, a: str, b: str) -> bool:
        ta = set(re.findall(r"[a-z0-9]+", a.lower()))
        tb = set(re.findall(r"[a-z0-9]+", b.lower()))
        for group in self.conflict_groups:
            ga, gb = ta & set(group), tb & set(group)
            if ga and gb and ga != gb:
                return True
        return False

    @staticmethod
    def _cue(objective: str, cues: list[str]) -> str:
        low = objective.lower().lstrip()
        for cue in cues:
            if low.startswith(cue):
                return cue
        return ""

    # ------------------------------------------------------------------ #
    # control utterances (the session calls these when a user turn settles)
    # ------------------------------------------------------------------ #
    def user_control(self, ctx: HarnessContext, text: str) -> str | None:
        """What a settled user turn does to work already running: refine, replace or cancel.

        None for a side question ("what's two plus two?" while a game builds). The
        interaction model may still be slow to call a tool; the session uses this to hold
        the old result so it is not spoken."""
        value = self.control(ctx, user=text, site="preempt").value
        return value if value in {"refine", "replace", "cancel"} else None

    def control_targets(self, ctx: HarnessContext, text: str, objective: str) -> bool:
        """A bare 'cancel that' targets the live task. Words the user actually named must
        be about that task. Any name works; nothing is special-cased."""
        pieces = self.content_pieces(text)
        if not pieces:
            return True
        about = _about(objective)
        verdict = self.ask(ctx, "targets", user=text[:400], task=about[:400])
        if verdict.value is not None:
            return bool(verdict.value)
        # No judgment. The words name this task when one of them occurs in it. They name a
        # different one only when there is evidence for that: a word that occurs in another
        # task this session knows. Words that occur nowhere ("I don't need that anymore")
        # are not a subject, and the frontend's own call stands.
        if any(piece.lower() in about.lower() for piece in pieces):
            rule, hit = "content_overlap", True
        elif self._names_other_task(ctx, pieces, objective):
            rule, hit = "names_another_task", False
        else:
            rule, hit = "no_subject_named", True
        ctx.decide("intake", "structural_fallback", decision="intake.targets", rule=rule, targets=hit)
        return hit

    @staticmethod
    def _names_other_task(ctx: HarnessContext, pieces: list[str], objective: str) -> bool:
        this = _about(objective).lower()
        for rec in ctx.ledger.all_records():
            other = _about(rec.spec.objective).lower()
            if other and other != this and any(piece.lower() in other for piece in pieces):
                return True
        return False

    def best_control_target(self, ctx: HarnessContext, text: str, active: list[Any]):
        """The one live task a control utterance is about.

        A bare cancel is the latest live task. With several live tasks the ``named``
        decision picks one. When it abstains, distinctive words in the utterance have to
        occur in the task and a newer task wins a tie. Naming something that is not
        running picks nothing."""
        if not active:
            return None
        pieces = self.content_pieces(text)
        if not pieces:
            return active[-1]
        if len(active) >= 2:
            options = {rec.task_id: task_line(ctx, rec)[:220] for rec in active if rec.spec.objective}
            verdict = self.ask(ctx, "named", options=options, user=text[:500], tasks=list(options.values()))
            if verdict.value and verdict.value != "latest":
                for rec in active:
                    if rec.task_id == verdict.value:
                        return rec
        spoken_win = _window_in_speech(ctx, text)
        if spoken_win is not None:
            hit = next((rec for rec in active if rec.task_id == spoken_win.task_id), None)
            ctx.decide("intake", "structural_fallback", decision="intake.named", rule="window_number", window=spoken_win.n)
            return hit
        best = None
        best_key = (-1, -1)
        for rec in active:
            about = task_line(ctx, rec).lower()
            hits = sum(1 for piece in pieces if piece.lower() in about)
            key = (hits, rec.accepted_ms)
            if hits > 0 and key > best_key:
                best, best_key = rec, key
        if best is None:
            # No live task carries the user's words. If a task that is no longer live does, the
            # user named that one and nothing running is meant. Otherwise the words are not a
            # subject at all and the latest live task is.
            live = {rec.task_id for rec in active}
            finished = [rec for rec in ctx.ledger.all_records() if rec.task_id not in live]
            named_finished = any(piece.lower() in _about(rec.spec.objective).lower() for rec in finished for piece in pieces)
            ctx.decide("intake", "structural_fallback", decision="intake.named", rule="names_finished_task" if named_finished else "no_subject_named")
            return None if named_finished else active[-1]
        return best

    def content_pieces(self, text: str) -> list[str]:
        """Words that pick out a task. Empty means a bare control utterance."""
        tokens = [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 4 and t not in self.stopwords]
        zh = text or ""
        for phrase in self.zh_stopwords:
            zh = zh.replace(phrase, " ")
        return tokens + re.findall(r"[\u4e00-\u9fff]{2,}", zh)

    # ------------------------------------------------------------------ #
    def strip_lead_in(self, objective: str) -> str | None:
        """Drop a leading dismissal ("Never mind that. Instead, ...") so the worker sees
        only the new request. None when nothing but lead-in words remain (a bare cancel)."""
        low = objective.lower()
        hits = [(low.find(cue), cue) for cue in self.replace_cues if 0 <= low.find(cue) <= 32]
        if not hits:
            return objective
        offset, cue = min(hits)
        return self._strip_cue(objective[offset:], cue)

    def _strip_cue(self, objective: str, cue: str) -> str | None:
        rest = objective.lstrip()[len(cue):].lstrip(" ,.;:-，。")
        changed = True
        while changed and rest:
            changed = False
            low = rest.lower()
            for lead in list(self.replace_cues) + ["that.", "that,", "that", "it.", "it,", "it", "instead,", "instead", "please", "then"]:
                if low.startswith(lead):
                    rest = rest[len(lead):].lstrip(" ,.;:-，。")
                    changed = True
                    break
        words = [w for w in rest.split() if w.strip(".,!?")]
        if len(words) < 2 and not (_ZH.search(rest) and len(rest) >= 4):
            return None
        return rest

    @staticmethod
    def _merge_refinement(previous: str, correction: str) -> str:
        # The correction is what to do now. The earlier wording stays below it so a
        # narrow change still has its subject, and an obsolete detail is not the line
        # the worker answers.
        return f"{correction}\nEarlier request, now corrected: {previous}"

    def _kind(self, ctx: HarnessContext, objective: str) -> str:
        value = self.ask(ctx, "kind", objective=objective[:600], user=ctx.memory.settled_user_text(ctx.now)[:300]).value
        return value if value in {"answer", "compute", "research", "action"} else "answer"

    def _constraints(self, objective: str, ctx: HarnessContext) -> dict[str, Any]:
        c: dict[str, Any] = {}
        c["language"] = "zh" if _ZH.search(objective) else "en"
        if len(_MCQ.findall(objective)) >= 3:
            c["answer_format"] = "mcq_letter"
        c["max_words"] = int(self.cfg.get("max_spoken_words", 60))
        return c


def _recent(ctx: HarnessContext, n: int = 4) -> list[str]:
    return [f"{t['role']}: {t['text'][:160]}" for t in ctx.memory.recent_turns(n)]


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", text.lower()).strip()


def _short_fragment(text: str) -> bool:
    """A call objective too small to be the user's request ("Beijing"), not a sentence."""
    text = text.strip()
    if not text or len(text) > 16:
        return False
    words = text.split()
    if len(words) >= 2:
        return len(words) <= 3
    return len(text) <= 8


def task_line(ctx: HarnessContext, rec: Any) -> str:
    """Render a task for decision models: ``[window 2 (2048 game)] add Tetris``. Without
    the window prefix, parallel projects look indistinguishable to disambiguation decisions."""
    about = _about(rec.spec.objective)
    registry = ctx.extra.get("agent_windows")
    win = registry.for_task(rec.task_id) if registry is not None else None
    return f"[{win.display}] {about}" if win is not None else about


def _window_in_speech(ctx: HarnessContext, text: str) -> Any | None:
    """Return the window explicitly named by number in speech (e.g. "window 2" / "window two"), if any."""
    registry = ctx.extra.get("agent_windows")
    finder = getattr(registry, "by_number", None)
    return finder(text) if finder is not None and text else None


def _live_line(objective: str) -> str:
    lines = [ln.strip() for ln in (objective or "").splitlines() if ln.strip()]
    return lines[0] if lines else (objective or "")


def _about(objective: str) -> str:
    """The live request, without a clause the user already rejected."""
    return _NEGATED_CLAUSE.sub(" ", _live_line(objective))
