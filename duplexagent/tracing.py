"""Read a session trace: what happened to each task, which module decided what, and why.

A trace is one JSONL file. Every row has ``seq`` (total order), ``t_ms``, ``stream`` and
``kind``. The streams are:

    frontend   what the speech model reported (speech, transcripts, tool calls)
    command    what the harness sent to it (configure, receipts, results, injections)
    module     a module's output (Intake's parse, Hold's receipt, Deliver's plan, ...)
    jev        one row per decision asked: state, answer, who answered, why
    task       ledger transitions (accepted, running, superseded, delivered, ...)
    worker     backend requests, agent events and results
    guard      a command the engine refused because it broke a principle
    session    start / close and engine-level notes

Nothing here changes behaviour; these functions only read rows. ``duplexagent trace`` is
the command-line face of this module.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

Row = dict[str, Any]


def find_trace(path: str | Path) -> Path:
    """A trace file, or the newest ``*.jsonl`` under a directory."""
    p = Path(path)
    if p.is_file():
        return p
    if p.is_dir():
        files = sorted((f for f in p.rglob("*.jsonl") if f.is_file()), key=lambda f: f.stat().st_mtime)
        if files:
            return files[-1]
        raise FileNotFoundError(f"no .jsonl trace under {p}")
    raise FileNotFoundError(str(p))


def load(path: str | Path) -> list[Row]:
    rows: list[Row] = []
    with find_trace(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn last line of a live session
            if isinstance(row, dict):
                rows.append(row)
    rows.sort(key=lambda r: (r.get("seq", 0), r.get("t_ms", 0)))
    return rows


# --------------------------------------------------------------------------- #
# one line per row
# --------------------------------------------------------------------------- #
def _clip(text: Any, n: int = 110) -> str:
    s = " ".join(str(text if text is not None else "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _args(raw: Any) -> str:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return _clip(raw, 90)
    if isinstance(raw, dict):
        return _clip(", ".join(f"{k}={_clip(v, 60)!r}" for k, v in raw.items()), 120)
    return _clip(raw, 90)


def describe(row: Row) -> str:
    """The row as one human line (without time and stream)."""
    stream, kind = row.get("stream"), str(row.get("kind") or "")
    if stream == "frontend":
        if kind in ("agent_handoff", "agent_handoff_partial"):
            h = row.get("handoff") or {}
            extra = f" assisted={h['assisted']}" if h.get("assisted") else ""
            return f"{'call' if kind == 'agent_handoff' else 'call (partial)'} {h.get('name')}({_args(h.get('arguments'))}) id={h.get('call_id')}{extra}"
        if kind in ("user_transcript", "agent_transcript"):
            who = "user" if kind.startswith("user") else "agent"
            return f"{who} {'said' if row.get('final') else 'saying'}: {_clip(row.get('text'))}"
        if row.get("reason"):
            return f"{kind} ({row['reason']})"
        return kind + (f": {_clip(row.get('text'))}" if row.get("text") else "")
    if stream == "command":
        origin = row.get("origin") or "?"
        if kind == "handoff_result":
            pl = row.get("payload") or {}
            body = pl.get("spoken_answer") or pl.get("note") or pl.get("message") or ""
            return f"{origin} -> tool output for {row.get('call_id')}: status={pl.get('status')} {_clip(body, 90)}"
        if kind == "inject_context":
            return f"{origin} -> context: {_clip(row.get('text'), 100)}"
        if kind == "configure":
            return f"{origin} -> configure ({len(str(row.get('instructions') or ''))} chars of instructions)"
        return f"{origin} -> {kind} {_clip(row.get('instructions') or row.get('text'), 90)}".rstrip()
    if stream == "jev":
        if kind != "decision":
            return f"{kind} {_clip({k: v for k, v in row.items() if k not in _META}, 120)}"
        value = row.get("value")
        said = f"model said {row.get('choice') or '-'} @{float(row.get('confidence') or 0):.2f}" if row.get("choice") or row.get("source") in ("jev", "cache") else "model silent"
        why = f" ({row.get('reason')})" if row.get("reason") else ""
        ms = f" {float(row.get('latency_ms') or 0):.0f}ms" if row.get("latency_ms") else ""
        return f"{row.get('decision')} = {value!r} [{row.get('source')}{why}] {said}{ms} | state: {_clip(row.get('state'), 80)}"
    if stream == "module":
        module = row.get("module") or "?"
        if kind == "decision":  # Intake's parse of a call
            spec = row.get("spec") or {}
            rel = (spec.get("relation") or {}).get("kind") if isinstance(spec, dict) else ""
            bits = [f"control={row.get('control')}"]
            if rel:
                bits.append(f"relation={rel}")
            if row.get("target"):
                bits.append(f"target={row['target']}")
            if row.get("repairs"):
                bits.append(f"repairs={row['repairs']}")
            if row.get("reason"):
                bits.append(f"reason={row['reason']}")
            if not row.get("valid", True):
                bits.append("INVALID")
            return f"{module}: " + " ".join(bits)
        if kind == "receipt":
            rc = row.get("receipt") or {}
            return f"{module}: receipt status={rc.get('status')} {_clip(rc.get('note'), 80)}"
        if kind == "deliver":
            return f"{module}: deliver via {row.get('channel')} reason={row.get('reason')} waited={row.get('waited_ms')}ms"
        rest = {k: v for k, v in row.items() if k not in _META and k != "module"}
        return f"{module}: {kind} {_clip(rest, 120)}"
    if stream == "task":
        tid = f"{row.get('task_id')}.v{row.get('version')}"
        if kind == "transition":
            extra = f" ({row['relation']})" if row.get("relation") else (f" by v{row['by_version']}" if row.get("by_version") else "")
            return f"{tid} {row.get('from')} -> {row.get('to')}{extra}"
        if kind == "accepted":
            return f"{tid} accepted ({row.get('relation')}) from {row.get('call_id')}: {_clip(row.get('objective'), 90)}"
        rest = {k: v for k, v in row.items() if k not in _META and k not in ("task_id", "version", "objective")}
        return f"{tid} {kind} {_clip(rest, 110) if rest else ''}".rstrip()
    if stream == "worker":
        tid = f"{row.get('task_id')}.v{row.get('version')}"
        if kind == "request":
            return f"{tid} request route={row.get('route')} model={row.get('model') or '(default)'} tools={len(row.get('tools') or [])}"
        if kind == "result":
            tail = f"error={row.get('error')}" if row.get("error") else _clip(row.get("spoken_answer"), 90)
            fb = f" route_fallback={row['route_fallback']}" if row.get("route_fallback") else ""
            return f"{tid} result {row.get('status')} route={row.get('route')}{fb} {row.get('latency_ms')}ms {tail}"
        if kind == "event":
            return f"{tid} {row.get('event') or row.get('name') or 'event'} {_clip(row.get('text') or row.get('status') or '', 100)}".rstrip()
        rest = {k: v for k, v in row.items() if k not in _META and k not in ("task_id", "version")}
        return f"{tid} {kind} {_clip(rest, 110)}"
    rest = {k: v for k, v in row.items() if k not in _META}
    return f"{kind} {_clip(rest, 130)}".rstrip()


_META = {"seq", "t_ms", "stream", "kind", "session_id"}


def line(row: Row) -> str:
    return f"{int(row.get('t_ms') or 0):>8} {str(row.get('stream') or ''):<8} {describe(row)}"


def timeline(rows: Iterable[Row], *, streams: Iterable[str] | None = None, task: str | None = None, quiet: bool = True) -> list[str]:
    """Rows as lines. ``quiet`` drops partial transcripts and audio-level frontend rows."""
    keep = set(streams or [])
    out = []
    for row in rows:
        if keep and row.get("stream") not in keep:
            continue
        if task and not _about(row, task):
            continue
        if quiet and row.get("stream") == "frontend" and (row.get("kind") in ("user_transcript", "agent_transcript") and not row.get("final")):
            continue
        if quiet and row.get("stream") == "task" and row.get("kind") == "transition":
            continue
        out.append(line(row))
    return out


def _about(row: Row, task: str) -> bool:
    if str(row.get("task_id") or "").startswith(task):
        return True
    spec = row.get("spec")
    if isinstance(spec, dict) and str(spec.get("task_id") or "").startswith(task):
        return True
    payload = row.get("payload")
    return isinstance(payload, dict) and str(payload.get("task_id") or "").startswith(task)


# --------------------------------------------------------------------------- #
# structure
# --------------------------------------------------------------------------- #
def tasks(rows: list[Row]) -> dict[str, dict[str, Any]]:
    """Per task: objective(s), versions, final status, the calls that touched it, and timings."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("stream") not in ("task", "worker"):
            continue
        tid = str(row.get("task_id") or "")
        if not tid:
            continue
        t = out.setdefault(tid, {"task_id": tid, "versions": {}, "status": "", "calls": [], "accepted_ms": None, "delivered_ms": None, "routes": [], "errors": []})
        v = t["versions"].setdefault(int(row.get("version") or 1), {})
        kind = row.get("kind")
        if row["stream"] == "task":
            if kind == "accepted":
                v.update(objective=row.get("objective"), relation=row.get("relation"), accepted_ms=row.get("t_ms"), call_id=row.get("call_id"))
                if t["accepted_ms"] is None:
                    t["accepted_ms"] = row.get("t_ms")
                if row.get("call_id"):
                    t["calls"].append(row["call_id"])
            elif kind == "transition":
                v["status"] = row.get("to")
                t["status"] = row.get("to")
            elif kind == "delivered":
                v["delivered_ms"] = row.get("t_ms")
                t["delivered_ms"] = row.get("t_ms")
            elif kind in ("delivery_held", "hold_released", "preempt_cancel", "delivery_waiting"):
                v.setdefault("notes", []).append(f"{kind}:{row.get('reason') or row.get('held_for') or ''}")
        else:
            if kind == "request":
                v["route"] = row.get("route")
                t["routes"].append(row.get("route"))
            elif kind == "result":
                v.update(result_ms=row.get("t_ms"), worker_ms=row.get("latency_ms"), result_status=row.get("status"))
                if row.get("error"):
                    t["errors"].append(str(row["error"]))
                if row.get("route_fallback"):
                    v["route_fallback"] = row["route_fallback"]
    return out


def decisions(rows: list[Row]) -> dict[str, dict[str, Any]]:
    """Per decision id: how often it was asked, who answered, and the answers."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("stream") != "jev" or row.get("kind") != "decision":
            continue
        d = out.setdefault(str(row.get("decision")), {"asked": 0, "sources": Counter(), "values": Counter(), "reasons": Counter(), "latency_ms": [], "digest": row.get("digest")})
        d["asked"] += 1
        d["sources"][str(row.get("source"))] += 1
        d["values"][str(row.get("value"))] += 1
        if row.get("reason"):
            d["reasons"][str(row["reason"]).split(">")[0].split(":")[0]] += 1
        if row.get("source") == "jev" and row.get("latency_ms"):
            d["latency_ms"].append(float(row["latency_ms"]))
    return out


# rows worth a second look, with the module that owns them
_FLAGS: list[tuple[str, str, str]] = [
    ("guard", "violation", "engine"),
    ("module", "structural_fallback", "intake"),
    ("module", "session_params_rejected", "policy"),
    ("module", "assist_skipped", "assist"),
    ("frontend", "session_error", "frontend"),
    ("task", "delivery_waiting", "deliver"),
    ("task", "hold_released", "intake"),
    ("task", "preempt_cancel", "intake"),
    ("task", "delivery_abandoned", "deliver"),
    ("task", "delivery_refused", "deliver"),
    ("task", "dropped_result", "engine"),
    ("module", "reparse", "intake"),
    ("worker", "steer_error", "worker"),
    ("session", "background_error", "engine"),
]


def findings(rows: list[Row]) -> list[dict[str, Any]]:
    """Things in the trace that usually explain a bad session, each with the row's ``seq``."""
    out: list[dict[str, Any]] = []

    def add(row: Row, module: str, what: str) -> None:
        out.append({"seq": row.get("seq"), "t_ms": row.get("t_ms"), "module": module, "what": what})

    flagged = {(s, k): m for s, k, m in _FLAGS}
    for row in rows:
        key = (row.get("stream"), row.get("kind"))
        if key in flagged:
            add(row, flagged[key], describe(row))
        elif key == ("module", "decision") and (row.get("repairs") or not row.get("valid", True)):
            add(row, "intake", describe(row))
        elif key == ("worker", "result") and (row.get("status") not in ("ok", "completed", None) or row.get("route_fallback")):
            add(row, "worker", describe(row))
        elif key == ("jev", "decision") and row.get("source") in ("fallback", "none"):
            reason = str(row.get("reason") or "")
            head = reason.split(">")[0]
            # flagged: the model answered and was overruled, or was down; not: it was never asked, or left the answer blank
            if head and head not in ("empty", "empty_state", "single_option", "disabled", "no_key", "no_url"):
                add(row, str(row.get("module") or "decision"), describe(row))
    return out


def summary(rows: list[Row]) -> dict[str, Any]:
    start = next((r for r in rows if r.get("stream") == "session" and r.get("kind") == "start"), {})
    close = next((r for r in reversed(rows) if r.get("stream") == "session" and r.get("kind") == "close"), {})
    by_stream = Counter(str(r.get("stream")) for r in rows)
    ts = tasks(rows)
    return {
        "session_id": (rows[0].get("session_id") if rows else ""),
        "frontend": start.get("frontend"),
        "genome": start.get("genome"),
        "backend": start.get("backend"),
        "decision_transport": (start.get("decisions") or {}).get("transport") if isinstance(start.get("decisions"), dict) else None,
        "duration_ms": (rows[-1].get("t_ms", 0) - rows[0].get("t_ms", 0)) if rows else 0,
        "rows": dict(by_stream),
        "closed": bool(close),
        "tasks": {tid: {"status": t["status"], "versions": len(t["versions"]), "routes": sorted({r for r in t["routes"] if r}), "errors": t["errors"]} for tid, t in ts.items()},
        "decisions": {k: {"asked": v["asked"], "sources": dict(v["sources"]), "values": dict(v["values"])} for k, v in decisions(rows).items()},
        "findings": findings(rows),
    }


def explain_task(rows: list[Row], task_id: str) -> list[str]:
    """Everything that touched one task, in order, grouped per version."""
    ts = tasks(rows)
    match = [tid for tid in ts if tid.startswith(task_id)]
    if not match:
        return [f"no task {task_id!r} in this trace (tasks: {', '.join(ts) or 'none'})"]
    tid = match[0]
    t = ts[tid]
    calls = set(t["calls"])
    out = [f"task {tid}: {t['status'] or 'unknown'}, {len(t['versions'])} version(s)"]
    for n, v in sorted(t["versions"].items()):
        wait = f", worker {v['worker_ms']}ms" if v.get("worker_ms") is not None else ""
        end = f", delivered at {v['delivered_ms']}ms" if v.get("delivered_ms") is not None else ""
        out.append(f"  v{n} [{v.get('relation') or '?'}] {v.get('status') or '?'} route={v.get('route') or '?'}{wait}{end}: {_clip(v.get('objective'), 100)}")
        for note in v.get("notes", []):
            out.append(f"     note: {note}")
    out.append("")
    # rows that name the task or one of its calls, plus the user's final words just before each call
    call_times = sorted(r.get("seq", 0) for r in rows if r.get("stream") == "frontend" and r.get("kind") == "agent_handoff" and (r.get("handoff") or {}).get("call_id") in calls)
    last_user: dict[int, Row] = {}
    prev = None
    for r in rows:
        if r.get("stream") == "frontend" and r.get("kind") == "user_transcript" and r.get("final"):
            prev = r
        if r.get("seq", 0) in call_times and prev is not None:
            last_user[prev.get("seq", 0)] = prev
    # a hold placed by a settled user turn: the judgment that placed it and the words it judged
    turn_rows: set[int] = set()
    pending: list[Row] = []
    for r in rows:
        if r.get("stream") == "frontend" and r.get("kind") == "user_transcript" and r.get("final"):
            pending = [r]
        elif r.get("stream") == "jev" and r.get("trigger") == "user_turn":
            pending.append(r)
        elif r.get("stream") == "task" and r.get("kind") == "delivery_held" and r.get("task_id") == tid:
            turn_rows.update(x.get("seq", 0) for x in pending)
    for r in rows:
        mine = _about(r, tid) or r.get("call_id") in calls or (r.get("stream") == "frontend" and (r.get("handoff") or {}).get("call_id") in calls) or r.get("seq", 0) in last_user or r.get("seq", 0) in turn_rows
        if not mine:
            continue
        if r.get("stream") == "task" and r.get("kind") == "transition":
            continue
        out.append(line(r))
    return out


def render_summary(s: dict[str, Any]) -> str:
    backend = s.get("backend")
    backend_name = backend.get("name") if isinstance(backend, dict) else backend
    out = [
        f"session   {s.get('session_id') or '-'}",
        f"frontend  {s.get('frontend') or '-'}   genome {s.get('genome') or '-'}   backend {backend_name or '-'}   decisions {s.get('decision_transport') or '-'}",
        f"duration  {s.get('duration_ms', 0) / 1000:.1f}s   rows {sum(s.get('rows', {}).values())} ({', '.join(f'{k} {v}' for k, v in sorted(s.get('rows', {}).items()))})" + ("" if s.get("closed") else "   [no close row: the session did not end cleanly]"),
        "",
        "tasks",
    ]
    for tid, t in s.get("tasks", {}).items():
        err = f"  errors: {'; '.join(t['errors'])}" if t["errors"] else ""
        out.append(f"  {tid}  {t['status']:<10} versions={t['versions']} route={','.join(t['routes']) or '-'}{err}")
    if not s.get("tasks"):
        out.append("  (none)")
    out += ["", "decisions"]
    for name, d in sorted(s.get("decisions", {}).items()):
        src = ", ".join(f"{k} {v}" for k, v in sorted(d["sources"].items()))
        vals = ", ".join(f"{k} {v}" for k, v in sorted(d["values"].items(), key=lambda kv: -kv[1])[:5])
        out.append(f"  {name:<20} asked {d['asked']:<3} by: {src:<28} answers: {vals}")
    if not s.get("decisions"):
        out.append("  (none asked)")
    out += ["", "worth a look"]
    by_module: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in s.get("findings", []):
        by_module[f["module"]].append(f)
    for module, items in sorted(by_module.items(), key=lambda kv: -len(kv[1])):
        out.append(f"  {module} ({len(items)})")
        for f in items[:8]:
            out.append(f"    seq {f['seq']:<5} {int(f['t_ms'] or 0):>8}ms  {f['what']}")
        if len(items) > 8:
            out.append(f"    ... {len(items) - 8} more")
    if not by_module:
        out.append("  nothing flagged")
    return "\n".join(out)
