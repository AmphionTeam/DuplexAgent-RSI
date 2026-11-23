"""Failure signatures the loop has stopped being able to move.

Some signatures stay at the top of every diagnosis because the failing act is
the interaction model's own decision, before any harness command
(``extra_delegation`` on a direct turn, ``missed_delegation``,
``selectivity_error``). That is the model's capability, not a harness defect.
If the Exam Planner keeps writing fresh variants of exactly those signatures,
the collaboration score cannot rise when the harness improves elsewhere.

Rule (``detect``): a signature that ``MIN_ATTEMPTS`` distinct candidates over ``MIN_ROUNDS``
distinct rounds addressed without a retained candidate shrinking it is

* a **ceiling** when its cause is one the interaction model decides on its own
  (``FRONTEND_CAUSES``): the Diagnoser stops ranking it, the Exam Planner may
  not spend fresh variants on it, and the Harness Editor is told not to
  address it. The failing runs stay in the collaboration score and in the
  paired win/loss count, and cause regressions are still checked, so a
  candidate that makes the model over-delegate more is still rejected.
* **stuck** otherwise (a harness-side cause the tried repairs did not reach):
  it stays in the score and the ranking, but the Exam Planner stops generating
  variants and the editor is told that only a new module or surface is worth
  a candidate.

A retained candidate that shrinks a ceiling signature later (its gate-A table shows a negative
delta) lifts the ceiling: ``since_round`` restarts from that round.

State lives in ``<archive>/ceilings.json``; every declaration is a ledger row
(``verdict: ceiling_declared`` / ``stuck_declared``) so the history stays auditable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from duplexagent.rsi.repair_archive import RepairArchive

# causes where the failing act is the frontend's own decision, taken before the harness sent anything
FRONTEND_CAUSES: tuple[str, ...] = ("extra_delegation", "missed_delegation", "selectivity_error")
MIN_ATTEMPTS = 4  # distinct candidates that addressed the signature ...
MIN_ROUNDS = 2  # ... over at least this many rounds, none retained with the signature shrinking
# a harness-side cause gets more rope before it is called stuck: "addressed" is the proposer's own
# claim list, which in global rounds is long, so four failed candidates say less about one row
MIN_ATTEMPTS_STUCK = 6

CEILING_NOTE = {
    "extra_delegation": "the frontend called spawn_task on a turn labelled direct; the call precedes every harness command, so only the system prompt reaches it and the prompt has been rewritten in every attempt",
    "missed_delegation": "the frontend answered a delegate turn itself without opening a call; nothing the harness sends can precede that decision",
    "selectivity_error": "the frontend yielded to / replied to audio not addressed to it; turn detection is the frontend's and the session parameters tried did not move it",
}


@dataclass
class SignatureHistory:
    key: str
    attempts: list[dict[str, Any]] = field(default_factory=list)  # {round, candidate, verdict, delta}
    last_moved_round: int | None = None  # a retained candidate shrank it in this round

    @property
    def n_candidates(self) -> int:
        return len({a["candidate"] for a in self.attempts})

    @property
    def rounds(self) -> list[int]:
        return sorted({int(a["round"]) for a in self.attempts})

    def best_delta(self) -> int | None:
        ds = [a["delta"] for a in self.attempts if a.get("delta") is not None]
        return min(ds) if ds else None

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "n_candidates": self.n_candidates, "rounds": self.rounds, "best_delta": self.best_delta(), "last_moved_round": self.last_moved_round, "attempts": self.attempts[-12:]}


def _gate_delta(ar: RepairArchive, row: dict[str, Any], key: str) -> int | None:
    """Signed change of the signature's count in the candidate's gate-A table (negative = shrank)."""
    d = row.get("dir")
    if not d:
        return None
    ga = ar.read_json(ar.root / d / "gateA.json")
    tab = ((ga or {}).get("detail") or {}).get("signatures") or {}
    if key in tab:
        return int(tab[key].get("delta", 0))
    return None


def signature_histories(ar: RepairArchive) -> dict[str, SignatureHistory]:
    """Per signature: every candidate on the open path that addressed it (``addresses``, or
    ``target`` when that field names one signature) with its verdict and gate-A delta, and the
    last round a *retained* candidate shrank it."""
    hist: dict[str, SignatureHistory] = {}
    retained_dirs: dict[str, dict[str, Any]] = {}
    rows = ar.experience()
    for r in rows:
        if r.get("verdict") == "retained" and r.get("candidate"):
            retained_dirs[str(r["candidate"])] = r
    for r in rows:
        rn = int(r.get("round") or 0)
        if r.get("verdict") in ("invalid_infra", "gateB_infra", "invalid"):
            continue
        keys = list(r.get("addresses") or [])
        t = r.get("target")
        if t and t != "*|*|*" and t not in keys:
            keys.append(t)
        cand = str(r.get("candidate") or "")
        for k in keys:
            h = hist.setdefault(k, SignatureHistory(k))
            delta = _gate_delta(ar, r, k)
            if r.get("verdict") == "retained" or cand in retained_dirs:
                # the retained row itself carries no dir; use the gate row of the same candidate
                d = delta if delta is not None else _gate_delta(ar, retained_dirs.get(cand, r), k)
                if d is not None and d < 0:
                    h.last_moved_round = max(h.last_moved_round or 0, rn)
                if r.get("verdict") == "retained":
                    continue
            if any(a["candidate"] == cand and a["round"] == rn for a in h.attempts):
                continue
            h.attempts.append({"round": rn, "candidate": cand, "verdict": r.get("verdict"), "delta": delta, "modules": r.get("modules") or [r.get("module")], "touched": r.get("touched")})
    return hist


def load(ar: RepairArchive) -> dict[str, dict[str, Any]]:
    return ar.read_json(ar.root / "ceilings.json", {}) or {}


def save(ar: RepairArchive, state: dict[str, dict[str, Any]]) -> None:
    ar.write_json(ar.root / "ceilings.json", state)


def detect(ar: RepairArchive, *, round_no: int, min_attempts: int = MIN_ATTEMPTS, min_rounds: int = MIN_ROUNDS) -> dict[str, dict[str, Any]]:
    """Update ``ceilings.json`` from the experience and return the active state."""
    state = load(ar)
    hist = signature_histories(ar)
    changed = False
    for key, h in hist.items():
        # attempts since the signature last moved under a retained candidate
        since = h.last_moved_round or 0
        recent = [a for a in h.attempts if a["round"] > since]
        n_c = len({a["candidate"] for a in recent})
        n_r = len({a["round"] for a in recent})
        cause = key.split("|")[0]
        cur = state.get(key)
        if cur and cur.get("kind") in ("ceiling", "stuck") and h.last_moved_round and h.last_moved_round >= int(cur.get("since_round", 0)):
            # a retained candidate moved it after the declaration: lifted
            state[key] = {**cur, "kind": "lifted", "lifted_round": h.last_moved_round}
            ar.ledger_append({"round": round_no, "verdict": "ceiling_lifted", "target": key, "reason": f"retained candidate shrank it in r{h.last_moved_round:03d}"})
            changed = True
            continue
        if cur and cur.get("kind") in ("ceiling", "stuck"):
            if cur.get("n_candidates") != n_c:
                state[key] = {**cur, "n_candidates": n_c, "rounds": sorted({a["round"] for a in recent}), "best_delta": min((a["delta"] for a in recent if a.get("delta") is not None), default=None)}
                changed = True
            continue
        kind = "ceiling" if cause in FRONTEND_CAUSES else "stuck"
        need = min_attempts if kind == "ceiling" else max(min_attempts, MIN_ATTEMPTS_STUCK)
        if n_c >= need and n_r >= min_rounds:
            tried = sorted({m for a in recent for m in (a.get("modules") or []) if m})
            note = CEILING_NOTE.get(cause, "") if kind == "ceiling" else f"harness-side cause; mechanisms tried so far touched modules {tried} - only a candidate using a different module / surface is worth a live run"
            state[key] = {"kind": kind, "since_round": round_no, "n_candidates": n_c, "rounds": sorted({a["round"] for a in recent}), "best_delta": min((a["delta"] for a in recent if a.get("delta") is not None), default=None), "modules_tried": tried, "note": note}
            ar.ledger_append({"round": round_no, "verdict": f"{kind}_declared", "target": key, "n_candidates": n_c, "rounds": sorted({a["round"] for a in recent}), "modules_tried": tried, "reason": note})
            changed = True
    if changed:
        save(ar, state)
    return {k: v for k, v in state.items() if v.get("kind") in ("ceiling", "stuck")}


def ceiling_keys(active: dict[str, dict[str, Any]]) -> set[str]:
    return {k for k, v in active.items() if v.get("kind") == "ceiling"}


def stuck_keys(active: dict[str, dict[str, Any]]) -> set[str]:
    return {k for k, v in active.items() if v.get("kind") == "stuck"}


def render_md(active: dict[str, dict[str, Any]], hist: dict[str, SignatureHistory] | None = None) -> str:
    """The section the proposer and the curator read."""
    if not active and not hist:
        return ""
    lines: list[str] = []
    ceil = {k: v for k, v in active.items() if v.get("kind") == "ceiling"}
    stuck = {k: v for k, v in active.items() if v.get("kind") == "stuck"}
    if ceil:
        lines += ["### Frontend ceilings (not addressable - do not target, do not generate variants)", ""]
        for k, v in ceil.items():
            lines.append(f"- `{k}`: {v.get('n_candidates')} candidates over rounds {v.get('rounds')} since r{int(v.get('since_round', 0)):03d}, best gate-A delta {v.get('best_delta')}. {v.get('note', '')}")
        lines.append("")
        lines.append("Scenarios failing with a ceiling signature stay in the objective and in the paired win/loss count. They are left out of the ranked diagnosis, and new items are not minted for them. A candidate that grows such a cause beyond the regression tolerance is still rejected.")
        lines.append("")
    if stuck:
        lines += ["### Stuck signatures (harness-side, but every mechanism tried so far failed)", ""]
        for k, v in stuck.items():
            lines.append(f"- `{k}`: {v.get('n_candidates')} candidates over rounds {v.get('rounds')}, modules tried {v.get('modules_tried')}, best gate-A delta {v.get('best_delta')}. Address it only with a mechanism none of those attempts used; say which in `hypothesis`.")
        lines.append("")
    if hist:
        rows = [h for h in hist.values() if h.attempts and h.key not in active]
        if rows:
            lines += ["### Attempt history of the other signatures (what was tried, how it moved)", ""]
            for h in sorted(rows, key=lambda h: -h.n_candidates)[:12]:
                tried = sorted({m for a in h.attempts for m in (a.get("modules") or []) if m})
                lines.append(f"- `{h.key}`: {h.n_candidates} candidates over rounds {h.rounds}, modules {tried}, best delta {h.best_delta()}" + (f", last moved by a retained candidate in r{h.last_moved_round:03d}" if h.last_moved_round else ""))
            lines.append("")
    return "\n".join(lines)


__all__ = ["FRONTEND_CAUSES", "MIN_ATTEMPTS", "MIN_ROUNDS", "SignatureHistory", "ceiling_keys", "detect", "load", "render_md", "save", "signature_histories", "stuck_keys"]
