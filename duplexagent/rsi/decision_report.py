"""How every module judgment went in one observation.

The decision surfaces (``<module>/decisions.json``) are what the Harness Editor is
meant to change, so the Diagnoser reports them the way it reports failures: per
decision id, how often it was asked, where the final value came from (the model, the
cache, a fallback rule, nothing), why the model's answer was not kept when it was not,
and which failing signatures those asks sit in. A handful of concrete asks from failing
runs go with it: the state the model was shown, what it answered, what the harness did.

Reading it:

* ``source=fallback`` with ``reason=below_gate>...``  the model answered and the gate
  refused it: look at the criteria wording, the examples, or the gate.
* ``reason=no_answer`` / ``empty``                    the model abstained on this state:
  the state template may not carry what the question needs.
* ``reason=transport:...`` / ``down``                 infrastructure, not the genome.
* ``source=none``                                     nothing decided; the module took
  its "no decision" branch.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from duplexagent.sim.generate.directed import outcome_key

_OK = ("none", "frontend_perception")


def _reason_class(reason: str) -> str:
    """``below_gate>rule:2`` -> ``below_gate``; ``transport:HTTP 500`` -> ``transport``."""
    head = str(reason or "").split(">", 1)[0]
    return head.split(":", 1)[0] or "kept"


def decision_report(obs: Any, *, samples_per_decision: int = 4) -> dict[str, Any]:
    """Needs an observation made with ``keep_runs=True``. Returns ``{}`` otherwise."""
    report: dict[str, dict[str, Any]] = {}
    for prof, runs in (getattr(obs, "runs", None) or {}).items():
        for run in runs:
            o = run.outcome
            failing = o.terminal_cause not in _OK
            sig = outcome_key(o) if failing else ""
            for row in run.trace_rows:
                if row.get("stream") != "jev" or row.get("kind") != "decision":
                    continue
                did = str(row.get("decision") or "")
                d = report.setdefault(did, {"asked": 0, "sources": Counter(), "reasons": Counter(), "values": Counter(), "digests": Counter(), "asked_in_failing_runs": 0, "sources_in_failing_runs": Counter(), "signatures": Counter(), "samples": []})
                d["asked"] += 1
                src = str(row.get("source") or "")
                d["sources"][src] += 1
                d["reasons"][_reason_class(str(row.get("reason") or ""))] += 1
                d["values"][str(row.get("value"))] += 1
                d["digests"][str(row.get("digest") or "")] += 1
                if not failing:
                    continue
                d["asked_in_failing_runs"] += 1
                d["sources_in_failing_runs"][src] += 1
                d["signatures"][sig] += 1
                if len(d["samples"]) < samples_per_decision and not any(s["state"] == str(row.get("state") or "")[:300] for s in d["samples"]):
                    d["samples"].append(
                        {
                            "scenario_id": o.scenario_id,
                            "profile": prof,
                            "signature": sig,
                            "state": str(row.get("state") or "")[:300],
                            "model_answer": row.get("choice"),
                            "confidence": row.get("confidence"),
                            "kept": row.get("kept"),
                            "value": row.get("value"),
                            "source": src,
                            "reason": row.get("reason"),
                        }
                    )
    out: dict[str, Any] = {}
    for did, d in sorted(report.items()):
        asked = d["asked"] or 1
        out[did] = {
            "asked": d["asked"],
            "model_kept_rate": round((d["sources"].get("jev", 0) + d["sources"].get("cache", 0)) / asked, 3),
            "sources": dict(d["sources"].most_common()),
            "reasons": dict(d["reasons"].most_common()),
            "values": dict(d["values"].most_common(8)),
            "spec_digest": next(iter(d["digests"]), ""),
            "asked_in_failing_runs": d["asked_in_failing_runs"],
            "sources_in_failing_runs": dict(d["sources_in_failing_runs"].most_common()),
            "failing_signatures": dict(d["signatures"].most_common(6)),
            "samples_from_failing_runs": d["samples"],
        }
    return out


def render_md(report: dict[str, Any]) -> str:
    if not report:
        return "(no decision rows in this observation)"
    lines = ["| decision | asked | model kept | sources | why not kept | in failing runs | top failing signatures |", "|---|---|---|---|---|---|---|"]
    for did, d in report.items():
        why = ", ".join(f"{k}:{v}" for k, v in d["reasons"].items() if k != "kept") or "-"
        sigs = ", ".join(f"`{k}`:{v}" for k, v in list(d["failing_signatures"].items())[:3]) or "-"
        srcs = ", ".join(f"{k}:{v}" for k, v in d["sources"].items())
        lines.append(f"| `{did}` | {d['asked']} | {d['model_kept_rate']:.0%} | {srcs} | {why} | {d['asked_in_failing_runs']} | {sigs} |")
    return "\n".join(lines)
