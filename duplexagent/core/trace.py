"""Time-aligned JSONL trace: the single substrate for scoring and for the RSI
proposer. Every frontend event, harness decision, command and worker event is
one line with ``t_ms``, ``stream`` and ``kind``.

Streams: ``frontend`` (events in), ``command`` (commands out), ``module``
(decisions with module name), ``task`` (ledger transitions), ``worker``
(backend calls / partials / results), ``sim`` (scenario driver notes),
``jev`` (kind ``decision``: one row per module judgment with the module, the
decision id, the rendered state, the model's answer and confidence, whether the
gate kept it, where the final value came from, and the spec digest), ``guard``
(commands refused by the guard), ``conductor`` (hook errors and rejected hook
commands), ``session`` (start / close, background-task errors), ``avatar`` (body
state and motion requests, including ones the body did not play).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterable


class TraceLogger:
    def __init__(self, path: Path | str | None = None, *, session_id: str = "") -> None:
        path = Path(path) if path is not None else None
        self.path = path
        self.session_id = session_id
        self.rows: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._fh = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = path.open("w", encoding="utf-8")

    def log(self, t_ms: int, stream: str, kind: str, **data: Any) -> dict[str, Any]:
        row = {"t_ms": int(t_ms), "stream": stream, "kind": kind, **_jsonable(data)}
        if self.session_id:
            row["session_id"] = self.session_id
        with self._lock:
            row["seq"] = len(self.rows)  # total order, also among rows that share a millisecond
            self.rows.append(row)
            if self._fh is not None:
                self._fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                self._fh.flush()
        return row

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None

    def select(self, stream: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        return [
            r
            for r in self.rows
            if (stream is None or r["stream"] == stream) and (kind is None or r["kind"] == kind)
        ]

    @staticmethod
    def load(path: Path) -> list[dict[str, Any]]:
        with Path(path).open(encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)
