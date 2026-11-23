"""Decision specs: the genome surface a decision model (JEV) is asked through.

A decision is one small judgment a harness module needs ("does this turn cancel the
running work?"). Each one is declared in ``<genome>/<module>/decisions.json`` and has
four parts an editor (a person or the RSI loop) can change without touching code:

``state``         what the model is shown. A template over the fields the module
                  supplies, e.g. ``"Running work:\\n{running}\\n\\nUser just said:\\n{user}"``.
``instructions``  the prompt: what is being judged and how to read the state.
``criteria``      the query: one line per answer the model may choose (``choice``),
                  or nothing for a yes/no probability (``noul``).
usage             ``enabled``, ``min_confidence`` / ``margin`` (the gate that turns a
                  model answer into a decision), ``examples`` (worked cases appended to
                  the prompt), ``timeout_ms``, and ``fallback`` (declared rules used when
                  the model abstains, is gated out, or is unreachable).

File layout (``schema: duplexagent.decisions.v1``)::

    {"schema": "duplexagent.decisions.v1",
     "decisions": {
       "control": {"type": "choice", "state": "...", "instructions": "...",
                   "criteria": {"cancel": "...", "refine": "..."},
                   "min_confidence": 0.4,
                   "examples": [{"state": "never mind", "answer": "cancel"}],
                   "fallback": {"rules": [{"answer": "cancel", "field": "user",
                                           "contains": ["never mind"], "max_words": 10}],
                                "default": null}},
       "preempt": {"extends": "control", "fallback": {...}}}}

The earlier flat layout (``{"control": {...}}`` with only ``type`` / ``instructions`` /
``criteria``) is still read; missing parts take the catalog defaults. A spec with no
``fallback`` key keeps the asking module's built-in rules; ``"fallback": {}`` declares none.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "duplexagent.decisions.v1"
MAX_STATE_CHARS = 2000
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")


class SpecError(ValueError):
    """A decision spec an editor wrote that the engine refuses to load."""


@dataclass(frozen=True)
class CatalogEntry:
    """What the *code* promises about a decision: which fields it fills and, for a
    fixed choice, which answers it understands. Editors change wording, not this."""

    type: str  # "choice" | "noul"
    fields: tuple[str, ...]
    options: tuple[str, ...] = ()  # fixed answers (choice). Empty = open or dynamic.
    dynamic: bool = False  # answers are supplied per call (running tasks, skills)
    state: str = ""  # default state template
    doc: str = ""


# The decisions the harness modules ask. A genome may declare others (the demo's
# avatar questions, for instance); those are loaded without catalog checks.
CATALOG: dict[str, CatalogEntry] = {
    "intake.control": CatalogEntry(
        type="choice",
        fields=("user", "call", "running", "recent"),
        options=("aside", "status", "refine", "replace", "cancel"),
        state="{user}",
        doc="A delegation arrived while work is running: what does it do to that work?",
    ),
    "intake.preempt": CatalogEntry(
        type="choice",
        fields=("user", "running", "recent"),
        options=("aside", "status", "refine", "replace", "cancel"),
        state="{user}",
        doc="A user turn settled while work is running, before any tool call: hold the old result?",
    ),
    "intake.idle": CatalogEntry(
        type="choice",
        fields=("user", "call", "recent"),
        options=("request", "cancel", "status"),
        state="{user}",
        doc="A short delegation arrived while nothing is running: new work, or a remark about work that is over?",
    ),
    "intake.contradict": CatalogEntry(
        type="noul",
        fields=("call", "user", "recent"),
        state="Tool call objective:\n{call}\n\nUser just said:\n{user}",
        doc="Does the frontend's tool call contradict what the user just said?",
    ),
    "intake.kind": CatalogEntry(
        type="choice",
        fields=("objective", "user"),
        options=("compute", "research", "action", "answer"),
        state="{objective}",
        doc="What kind of work is the request?",
    ),
    "intake.named": CatalogEntry(
        type="choice",
        fields=("user", "tasks"),
        dynamic=True,
        state="{user}",
        doc="Which running task is a control utterance about?",
    ),
    "intake.targets": CatalogEntry(
        type="noul",
        fields=("user", "task"),
        state="User said:\n{user}\n\nTask:\n{task}",
        doc="Is a control utterance about this particular task?",
    ),
    "worker.skill": CatalogEntry(
        type="choice",
        fields=("objective", "user", "kind"),
        dynamic=True,
        state="{objective}",
        doc="Which one skill card should handle the task?",
    ),
    "worker.route": CatalogEntry(
        type="choice",
        fields=("objective", "user", "kind"),
        options=("llm", "agent"),
        state="{objective}",
        doc="Answer with the text model, or hand the task to the coding agent?",
    ),
    "worker.window": CatalogEntry(
        type="choice",
        fields=("objective", "user", "window"),
        options=("continue", "new"),
        state="Request:\n{objective}\n\nOpen coding-agent window:\n{window}",
        doc="A request names no window and a coding-agent window was used recently: does the request continue that window's work?",
    ),
    "worker.window_pick": CatalogEntry(
        type="choice",
        fields=("objective", "user", "windows"),
        dynamic=True,
        state="Request:\n{objective}\n\nUser said:\n{user}\n\nOpen coding-agent windows:\n{windows}",
        doc="A request names no window and several windows were used recently: which one does it continue, or is it new?",
    ),
}


@dataclass(frozen=True)
class FallbackRule:
    answer: Any
    field: str = ""  # which field the rule reads. "" = the decision's primary field (first in the catalog)
    starts_with: tuple[str, ...] = ()
    contains: tuple[str, ...] = ()
    regex: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    max_words: int = 0
    min_words: int = 0

    def matches(self, text: str) -> bool:
        low = " ".join((text or "").lower().split())
        if not low:
            return False
        n = len(low.split())
        if self.max_words and n > self.max_words:
            return False
        if self.min_words and n < self.min_words:
            return False
        if any(x and x.lower() in low for x in self.excludes):
            return False
        tests = []
        if self.starts_with:
            tests.append(any(low.startswith(c.lower()) for c in self.starts_with if c))
        if self.contains:
            tests.append(any(c.lower() in low for c in self.contains if c))
        if self.regex:
            tests.append(any(re.search(p, low, re.I) for p in self.regex))
        return bool(tests) and all(tests)


@dataclass(frozen=True)
class DecisionSpec:
    id: str  # "<module>.<name>"
    type: str  # "choice" | "noul"
    state: str
    instructions: str
    criteria: dict[str, str] = field(default_factory=dict)
    examples: tuple[dict[str, Any], ...] = ()
    min_confidence: float = 0.40  # choice: below this the answer is dropped
    margin: float = 0.30  # noul: decided only at p >= .5 + margin or p <= .5 - margin
    enabled: bool = True
    timeout_ms: int | None = None
    max_field_chars: int = 400
    rules: tuple[FallbackRule, ...] = ()
    default: Any = None  # the answer when the model and every rule abstain
    fallback_declared: bool = True  # False: the spec has no "fallback" key and keeps the module's built-in rules
    extra: dict[str, Any] = field(default_factory=dict)  # wording a module reads itself (e.g. "latest", "none")

    @property
    def module(self) -> str:
        return self.id.split(".", 1)[0]

    @property
    def name(self) -> str:
        return self.id.split(".", 1)[-1]

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_PLACEHOLDER.findall(self.state)))

    def render_state(self, values: dict[str, Any]) -> str:
        def sub(m: re.Match[str]) -> str:
            raw = values.get(m.group(1))
            if raw is None:
                return ""
            if isinstance(raw, (list, tuple)):
                raw = "\n".join(f"- {x}" for x in raw if str(x).strip())
            return _clip(str(raw), self.max_field_chars)

        text = _PLACEHOLDER.sub(sub, self.state)
        # keep the template's line structure, drop runs of blank lines an empty field leaves behind
        lines = [" ".join(ln.split()) for ln in text.splitlines()]
        out: list[str] = []
        for ln in lines:
            if ln or (out and out[-1]):
                out.append(ln)
        return "\n".join(out).strip()[:MAX_STATE_CHARS]

    def question(self, options: dict[str, str] | None = None) -> dict[str, Any]:
        """The question as it goes on the wire (System One request body)."""
        text = self.instructions.strip()
        shown = [e for e in self.examples if str(e.get("state") or "").strip() and "answer" in e]
        if shown:
            text += "\n" + "\n".join(f'Example: "{_clip(str(e["state"]), 160)}" -> {_answer_word(e["answer"])}' for e in shown[:12])
        if self.type == "noul":
            return {"type": "noul", "instructions": text}
        return {"type": "choice", "instructions": text, "criteria": {**self.criteria, **(options or {})}}

    def fallback(self, values: dict[str, Any]) -> tuple[Any, str]:
        """(answer, reason). ``(None, "")`` when no declared rule fires and there is no default."""
        entry = CATALOG.get(self.id)
        primary = entry.fields[0] if entry else (self.fields[0] if self.fields else "")
        for i, rule in enumerate(self.rules):
            raw = values.get(rule.field or primary)
            if isinstance(raw, (list, tuple)):
                raw = " ".join(str(x) for x in raw)
            if rule.matches(str(raw or "")):
                return rule.answer, f"rule:{i}"
        if self.default is not None:
            return self.default, "default"
        return None, ""

    def digest(self) -> str:
        """Short hash of everything that can change an answer; ties a trace row to a surface version."""
        blob = json.dumps(
            {
                "t": self.type,
                "s": self.state,
                "i": self.instructions,
                "c": self.criteria,
                "e": list(self.examples),
                "g": [self.min_confidence, self.margin, self.enabled],
                "r": [rule.__dict__ for rule in self.rules],
                "d": self.default,
            },
            sort_keys=True,
            ensure_ascii=False,
            default=list,
        )
        return hashlib.sha1(blob.encode()).hexdigest()[:10]


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split()) if "\n" not in text else "\n".join(" ".join(ln.split()) for ln in text.splitlines() if ln.strip())
    return text if len(text) <= n else text[: max(n - 1, 1)].rstrip() + "…"


def _answer_word(answer: Any) -> str:
    if isinstance(answer, bool):
        return "yes" if answer else "no"
    return str(answer)


# --------------------------------------------------------------------------- #
# loading and validation
# --------------------------------------------------------------------------- #


def _as_tuple(v: Any) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        return (v,)
    return tuple(str(x) for x in v if str(x))


def _rule(raw: dict[str, Any], where: str) -> FallbackRule:
    if not isinstance(raw, dict) or "answer" not in raw:
        raise SpecError(f"{where}: a fallback rule needs an 'answer'")
    unknown = set(raw) - {"answer", "field", "starts_with", "contains", "regex", "excludes", "max_words", "min_words", "note"}
    if unknown:
        raise SpecError(f"{where}: unknown rule keys {sorted(unknown)}")
    rule = FallbackRule(
        answer=raw["answer"],
        field=str(raw.get("field") or ""),
        starts_with=_as_tuple(raw.get("starts_with")),
        contains=_as_tuple(raw.get("contains")),
        regex=_as_tuple(raw.get("regex")),
        excludes=_as_tuple(raw.get("excludes")),
        max_words=int(raw.get("max_words") or 0),
        min_words=int(raw.get("min_words") or 0),
    )
    if not (rule.starts_with or rule.contains or rule.regex):
        raise SpecError(f"{where}: a fallback rule needs starts_with, contains or regex")
    for pat in rule.regex:
        try:
            re.compile(pat)
        except re.error as exc:
            raise SpecError(f"{where}: bad regex {pat!r}: {exc}") from None
    return rule


def build_spec(decision_id: str, raw: dict[str, Any], *, strict: bool = True) -> DecisionSpec:
    """One spec from its JSON object. ``strict`` applies the catalog checks an editor's patch must pass."""
    entry = CATALOG.get(decision_id)
    if not isinstance(raw, dict):
        raise SpecError(f"{decision_id}: spec must be an object")
    typ = str(raw.get("type") or (entry.type if entry else "")).strip()
    if typ not in {"choice", "noul"}:
        raise SpecError(f"{decision_id}: type must be 'choice' or 'noul'")
    if entry and typ != entry.type:
        raise SpecError(f"{decision_id}: type is fixed to {entry.type!r}")
    state = str(raw.get("state") or (entry.state if entry else "") or "{text}")
    instructions = str(raw.get("instructions") or "").strip()
    if not instructions:
        raise SpecError(f"{decision_id}: instructions are empty")
    criteria_raw = raw.get("criteria") or {}
    if not isinstance(criteria_raw, dict):
        raise SpecError(f"{decision_id}: criteria must be an object")
    criteria = {str(k): str(v) for k, v in criteria_raw.items()}
    extra = {k: raw[k] for k in ("latest", "none") if k in raw}

    used = set(_PLACEHOLDER.findall(state))
    if not used:
        raise SpecError(f"{decision_id}: state names no field; it would be the same text for every input")
    if entry:
        bad = used - set(entry.fields)
        if bad and strict:
            raise SpecError(f"{decision_id}: state uses unknown fields {sorted(bad)}; available: {list(entry.fields)}")
        if typ == "choice" and entry.options and strict:
            extra_keys = set(criteria) - set(entry.options)
            if extra_keys:
                raise SpecError(f"{decision_id}: criteria name answers the module does not handle: {sorted(extra_keys)}; allowed: {list(entry.options)}")
            if len(criteria) < 2:
                raise SpecError(f"{decision_id}: a choice needs at least two criteria")
    if typ == "choice" and not criteria and not (entry and entry.dynamic):
        raise SpecError(f"{decision_id}: a choice needs criteria")

    min_conf = float(raw.get("min_confidence", 0.40))
    margin = float(raw.get("margin", 0.30))
    if not 0.0 <= min_conf <= 1.0:
        raise SpecError(f"{decision_id}: min_confidence must be within [0, 1]")
    if not 0.0 < margin <= 0.5:
        raise SpecError(f"{decision_id}: margin must be within (0, 0.5]")

    examples_raw = raw.get("examples") or []
    if not isinstance(examples_raw, list):
        raise SpecError(f"{decision_id}: examples must be a list")
    examples: list[dict[str, Any]] = []
    for i, ex in enumerate(examples_raw):
        if not isinstance(ex, dict) or not str(ex.get("state") or "").strip() or "answer" not in ex:
            raise SpecError(f"{decision_id}: example {i} needs 'state' and 'answer'")
        ans = ex["answer"]
        if typ == "noul" and not isinstance(ans, bool):
            raise SpecError(f"{decision_id}: example {i}: a noul answer is true or false")
        if typ == "choice" and entry and entry.options and strict and str(ans) not in entry.options:
            raise SpecError(f"{decision_id}: example {i} answers {ans!r}, not one of {list(entry.options)}")
        examples.append({"state": str(ex["state"]), "answer": ans})

    fallback_declared = "fallback" in raw
    fb = raw.get("fallback") or {}
    if not isinstance(fb, dict):
        raise SpecError(f"{decision_id}: fallback must be an object")
    rules = tuple(_rule(r, f"{decision_id}.fallback.rules[{i}]") for i, r in enumerate(fb.get("rules") or []))
    default = fb.get("default")
    for i, rule in enumerate(rules):
        if typ == "noul" and not isinstance(rule.answer, bool):
            raise SpecError(f"{decision_id}.fallback.rules[{i}]: a noul answer is true or false")
        if typ == "choice" and entry and entry.options and strict and str(rule.answer) not in entry.options:
            raise SpecError(f"{decision_id}.fallback.rules[{i}]: answer {rule.answer!r} is not one of {list(entry.options)}")
        if rule.field and entry and strict and rule.field not in entry.fields:
            raise SpecError(f"{decision_id}.fallback.rules[{i}]: unknown field {rule.field!r}; available: {list(entry.fields)}")

    timeout = raw.get("timeout_ms")
    return DecisionSpec(
        id=decision_id,
        type=typ,
        state=state,
        instructions=instructions,
        criteria=criteria,
        examples=tuple(examples),
        min_confidence=min_conf,
        margin=margin,
        enabled=bool(raw.get("enabled", True)),
        timeout_ms=int(timeout) if timeout else None,
        max_field_chars=int(raw.get("max_field_chars") or 400),
        rules=rules,
        default=default,
        fallback_declared=fallback_declared,
        extra=extra,
    )


def parse_decisions(module: str, doc: dict[str, Any], *, strict: bool = True, skip_errors: bool = False) -> dict[str, DecisionSpec]:
    """Every spec in one ``<module>/decisions.json`` document, keyed by ``<module>.<name>``.

    ``skip_errors`` drops a spec that does not load instead of raising (the runtime then
    uses the module's built-in default for that one decision)."""
    if not isinstance(doc, dict):
        raise SpecError(f"{module}/decisions.json must be an object")
    table = doc.get("decisions") if isinstance(doc.get("decisions"), dict) else {k: v for k, v in doc.items() if isinstance(v, dict)}

    def resolve(name: str, seen: tuple[str, ...] = ()) -> dict[str, Any]:
        raw = table.get(name)
        if not isinstance(raw, dict):
            raise SpecError(f"{module}.{name}: not declared")
        if name in seen:
            raise SpecError(f"{module}.{name}: 'extends' forms a cycle")
        parent = raw.get("extends")
        if not parent:
            return dict(raw)
        return {**resolve(str(parent), seen + (name,)), **{k: v for k, v in raw.items() if k != "extends"}}

    out: dict[str, DecisionSpec] = {}
    for name in table:
        if name.startswith("_"):
            continue
        decision_id = f"{module}.{name}"
        try:
            raw = resolve(name)
            if "type" not in raw and decision_id not in CATALOG:
                continue  # free-form wording a module reads itself, not a decision
            out[decision_id] = build_spec(decision_id, raw, strict=strict)
        except SpecError:
            if not skip_errors:
                raise
    return out


def load_specs(genome_root: Path, modules: tuple[str, ...] | None = None, *, strict: bool = False) -> dict[str, DecisionSpec]:
    """All decision specs a genome declares. The runtime (``strict=False``) skips a spec that
    fails to load and keeps going on the built-in default; a candidate patch is validated strictly."""
    root = Path(genome_root)
    specs: dict[str, DecisionSpec] = {}
    for path in sorted(root.glob("*/decisions.json")):
        module = path.parent.name
        if modules is not None and module not in modules:
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            if strict:
                raise
            continue
        specs.update(parse_decisions(module, doc, strict=strict, skip_errors=not strict))
    return specs


def validate_decisions_file(module: str, text: str) -> list[str]:
    """Problems in a candidate ``<module>/decisions.json``; empty when it loads strictly."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"{module}/decisions.json: invalid JSON: {exc}"]
    try:
        parse_decisions(module, doc, strict=True)
    except SpecError as exc:
        return [str(exc)]
    return []
