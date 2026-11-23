"""Structured edits of a ``<module>/decisions.json``.

A decision spec has five things an editor (a person, a coding agent, the RSI loop)
may want to change, and each has its own key so that a patch says what it changes and
a diff shows only that:

    {"set":             {"instructions": "...", "state": "...", "min_confidence": 0.5,
                         "margin": 0.3, "enabled": true, "timeout_ms": 900},
     "criteria":        {"refine": "new meaning", "obsolete": null},
     "add_examples":    [{"state": "...", "answer": "cancel"}],
     "remove_examples": ["<state text of an example to drop>"],
     "add_rules":       [{"answer": "cancel", "contains": ["stop"], "max_words": 8}],
     "rules_at":        0,
     "remove_rules":    [2],
     "fallback_default": "llm"}

``apply_decision_edit`` is pure: it returns a new document and never validates the
result. Callers validate the edited file as a whole (``validate_decisions_file``), so
an edit that produces an invalid spec is rejected for the reason the loader gives.
"""

from __future__ import annotations

import copy
from typing import Any

from duplexagent.decisions.spec import SCHEMA, SpecError

EDIT_KEYS = {"set", "criteria", "add_examples", "remove_examples", "add_rules", "rules_at", "remove_rules", "fallback_default"}
SETTABLE = {"instructions", "state", "min_confidence", "margin", "enabled", "timeout_ms", "type"}


def apply_decision_edit(doc: dict[str, Any] | None, decision: str, edit: dict[str, Any]) -> dict[str, Any]:
    """``doc`` is the parsed ``decisions.json`` (None or {} = the file does not exist yet).
    ``decision`` is the name inside the module (``control``), not the full id."""
    name = decision.split(".", 1)[-1].strip()
    if not name:
        raise SpecError("decision_edit: no decision named")
    unknown = sorted(set(edit) - EDIT_KEYS)
    if unknown:
        raise SpecError(f"decision_edit {name}: unknown edit keys {unknown}; allowed: {sorted(EDIT_KEYS)}")
    out = copy.deepcopy(doc) if doc else {"schema": SCHEMA, "decisions": {}}
    if "decisions" not in out or not isinstance(out.get("decisions"), dict):
        # legacy flat layout: the decisions are the top-level keys
        table = out
    else:
        table = out["decisions"]
    spec = table.get(name)
    if spec is None:
        spec = table[name] = {}
    if not isinstance(spec, dict):
        raise SpecError(f"decision_edit {name}: the existing entry is not an object")

    for key, value in (edit.get("set") or {}).items():
        if key not in SETTABLE:
            raise SpecError(f"decision_edit {name}: cannot set {key!r}; settable: {sorted(SETTABLE)}")
        if value is None:
            spec.pop(key, None)
        else:
            spec[key] = value

    def current(key: str) -> Any:
        """The value this entry has now, following ``extends`` when it does not set the key
        itself: editing an inherited list must start from the list that is in force."""
        node, seen = spec, {name}
        while isinstance(node, dict):
            if key in node:
                return copy.deepcopy(node[key])
            parent = str(node.get("extends") or "")
            if not parent or parent in seen:
                return None
            seen.add(parent)
            node = table.get(parent)
        return None

    if edit.get("criteria"):
        crit = dict(current("criteria") or {})
        for key, value in edit["criteria"].items():
            if value is None:
                crit.pop(key, None)
            else:
                crit[str(key)] = str(value)
        spec["criteria"] = crit

    examples = list(current("examples") or [])
    drop = {str(s).strip() for s in (edit.get("remove_examples") or [])}
    if drop:
        examples = [e for e in examples if str(e.get("state") or "").strip() not in drop]
    for ex in edit.get("add_examples") or []:
        if not isinstance(ex, dict) or "state" not in ex or "answer" not in ex:
            raise SpecError(f"decision_edit {name}: an example needs 'state' and 'answer'")
        state = str(ex["state"]).strip()
        examples = [e for e in examples if str(e.get("state") or "").strip() != state]  # one answer per state
        examples.append({"state": state, "answer": ex["answer"]})
    if drop or edit.get("add_examples"):
        spec["examples"] = examples

    touches_fallback = any(k in edit for k in ("add_rules", "remove_rules", "fallback_default"))
    if touches_fallback:
        fb = dict(current("fallback") or {})
        rules = list(fb.get("rules") or [])
        removed = sorted({int(i) for i in (edit.get("remove_rules") or [])}, reverse=True)
        for i in removed:
            if not 0 <= i < len(rules):
                raise SpecError(f"decision_edit {name}: no fallback rule at index {i} (there are {len(rules)})")
            del rules[i]
        new_rules = edit.get("add_rules") or []
        if new_rules:
            at = edit.get("rules_at")
            at = len(rules) if at is None else max(0, min(int(at), len(rules)))
            rules[at:at] = [dict(r) for r in new_rules]
        fb["rules"] = rules
        if "fallback_default" in edit:
            fb["default"] = edit["fallback_default"]
        fb.setdefault("default", None)
        spec["fallback"] = fb
    return out
