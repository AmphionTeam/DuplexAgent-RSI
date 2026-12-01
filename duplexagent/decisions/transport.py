"""Where a decision question is answered.

A transport takes ``(state, questions)`` in the System One wire shape and returns the
``answers`` object, or raises ``TransportError`` with a short reason::

    request   {"state": "...", "questions": {"control": {"type": "choice", "instructions": "...", "criteria": {...}}}}
    answers   {"control": {"choice": "cancel", "confidence": 0.83}}      choice
              {"same": {"noul": 0.91}}                                    noul (probability of yes)

Transports:

``JevTransport``      HTTP: OpenRouter System One (``typesafe/jev-1.14``) or a local
                      JEV-compatible decision server. The production path.
``ReplayTransport``   A cassette (JSONL) in front of another transport: a recorded answer is
                      replayed, a miss is forwarded and recorded. Makes a run that used the
                      real model reproducible and free to repeat, which is what RSI gates need.
``LexicalTransport``  Offline stand-in for tests and the key-free simulator. It answers only
                      from the spec's own words (quoted phrases in the criteria and worked
                      examples) and abstains otherwise. It is not a model of JEV's accuracy.
``NullTransport``     Always abstains: every decision takes its declared fallback.
``ScriptedTransport`` Answers from a table or a function. For unit tests.
"""

from __future__ import annotations

import hashlib
import contextlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Protocol

DEFAULT_URL = "https://openrouter.ai/api/v1/systemone"
DEFAULT_MODEL = "typesafe/jev-1.14"
_LOCAL_TIMEOUT_S = 0.5
_REMOTE_TIMEOUT_S = 8.0  # through a proxy, a kept answer was measured past 4 s


class TransportError(Exception):
    """The question was not answered. ``reason`` is a short machine-readable tag."""

    def __init__(self, reason: str, *, trip: bool = False, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.trip = trip  # True: the endpoint looks down; the engine opens its circuit breaker
        self.detail = detail  # the service's own words, for diagnosis (never part of a verdict)


class Transport(Protocol):
    name: str
    blocking: bool  # True: answers over the network; the session calls it off the event loop

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]: ...


# --------------------------------------------------------------------------- #
# JEV over HTTP
# --------------------------------------------------------------------------- #


def _is_local(url: str) -> bool:
    host = url.split("/", 3)[2] if "://" in url else ""
    return host.split("@")[-1].split(":")[0] in {"127.0.0.1", "localhost", "::1"}


def request_url(base: str) -> str:
    """``http://127.0.0.1:8090`` -> ``.../v1/systemone``; a full systemone URL is kept."""
    raw = (base or "").strip().rstrip("/")
    if not raw or raw.endswith("/systemone"):
        return raw
    return raw + ("/systemone" if raw.endswith("/v1") else "/v1/systemone")


class JevTransport:
    name = "jev"
    blocking = True

    def __init__(self, url: str = DEFAULT_URL, *, model: str = DEFAULT_MODEL, api_key: str = "", timeout_s: float | None = None) -> None:
        self.url = request_url(url)
        self.model = model
        self.api_key = api_key
        self.local = _is_local(self.url)
        self.timeout_s = timeout_s if timeout_s is not None else (_LOCAL_TIMEOUT_S if self.local else _REMOTE_TIMEOUT_S)
        self.name = f"jev:{model or 'local'}"
        # without a key nothing goes on the wire: the call returns at once and needs no thread
        self.blocking = self.local or bool(api_key and model)

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]:
        if not self.url:
            raise TransportError("no_url")
        body: dict[str, Any] = {"state": state, "questions": questions}
        if self.model:
            body["model"] = self.model
        headers = {"Content-Type": "application/json"}
        if not self.local:
            if not self.api_key or not self.model:
                raise TransportError("no_key")
            headers["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s or self.timeout_s) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            # 4xx is our request (bad spec, bad key): do not mute the endpoint for everyone else
            detail = ""
            with contextlib.suppress(Exception):
                raw = exc.read().decode("utf-8", "replace")
                with contextlib.suppress(ValueError):
                    raw = str((json.loads(raw).get("error") or {}).get("message") or raw)
                detail = " ".join(raw.split())[:240]
            raise TransportError(f"http_{exc.code}", trip=exc.code >= 500 or exc.code == 429, detail=detail) from None
        except (OSError, TimeoutError) as exc:
            # urllib wraps a read timeout in URLError; name it for what it is
            inner = getattr(exc, "reason", None)
            name = "TimeoutError" if isinstance(exc, TimeoutError) or isinstance(inner, TimeoutError) else type(exc).__name__
            raise TransportError(name, trip=True, detail=str(inner or exc)[:160]) from None
        except ValueError:
            raise TransportError("bad_payload") from None
        answers = payload.get("answers") if isinstance(payload, dict) else None
        if not isinstance(answers, dict):
            raise TransportError("bad_payload")
        return answers


# --------------------------------------------------------------------------- #
# offline
# --------------------------------------------------------------------------- #


class NullTransport:
    name = "off"
    blocking = False

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]:
        raise TransportError("disabled")


class ScriptedTransport:
    """``table`` maps a question name to an answer object, or to a function of the state."""

    name = "scripted"
    blocking = False

    def __init__(self, table: dict[str, Any] | Callable[[str, str, dict[str, Any]], Any] | None = None) -> None:
        self.table = table or {}
        self.calls: list[dict[str, Any]] = []

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]:
        self.calls.append({"state": state, "questions": questions})
        out: dict[str, Any] = {}
        for name, spec in questions.items():
            if callable(self.table):
                ans = self.table(name, state, spec)
            else:
                ans = self.table.get(name)
                if callable(ans):
                    ans = ans(state, spec)
            if ans is None:
                continue
            if isinstance(ans, bool):
                ans = {"noul": 0.97 if ans else 0.03}
            elif isinstance(ans, (int, float)):
                ans = {"noul": float(ans)}
            elif isinstance(ans, str):
                ans = {"choice": ans, "confidence": 0.95}
            out[name] = ans
        if not out:
            raise TransportError("no_answer")
        return out


_QUOTED = re.compile(r"'([^'\n]{2,60})'|\"([^\"\n]{2,60})\"|\u201c([^\u201d\n]{2,60})\u201d|\u300c([^\u300d\n]{1,40})\u300d")
_EXAMPLE = re.compile(r'^Example: "(.*)" -> (\S+)\s*$', re.M)
_WORD = re.compile(r"[a-z0-9']+|[\u4e00-\u9fff]")


def _tokens(text: str) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def _phrases(text: str) -> list[str]:
    return [next(g for g in m.groups() if g).strip().lower() for m in _QUOTED.finditer(text or "")]


def _has_phrase(state_low: str, phrase: str) -> bool:
    if not phrase:
        return False
    if re.search(r"[\u4e00-\u9fff]", phrase):
        return phrase in state_low
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", state_low) is not None


class LexicalTransport:
    """Deterministic, key-free. Evidence for an answer is (a) a phrase quoted in that answer's
    criterion occurring in the state, or (b) a worked example for that answer whose words are
    (nearly) all in the state. No evidence, or two answers tied: it abstains, and the decision
    falls back to its declared rules. Editing the state template, the criteria or the examples
    therefore changes what the simulator sees, which is what an offline RSI round needs."""

    name = "lexical"
    blocking = False

    def __init__(self, *, example_overlap: float = 0.8) -> None:
        self.example_overlap = example_overlap

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]:
        low = " ".join((state or "").lower().split())
        toks = _tokens(low)
        out: dict[str, Any] = {}
        for name, spec in questions.items():
            instructions = str(spec.get("instructions") or "")
            examples = [(m.group(1).lower(), m.group(2)) for m in _EXAMPLE.finditer(instructions)]
            if spec.get("type") == "noul":
                yes = max([self._example_score(toks, ex) for ex, ans in examples if ans == "yes"] or [0.0])
                no = max([self._example_score(toks, ex) for ex, ans in examples if ans == "no"] or [0.0])
                if yes == no:
                    out[name] = {"noul": 0.5}
                else:
                    out[name] = {"noul": round(0.5 + 0.45 * (yes - no), 3)}
                continue
            scores: dict[str, float] = {}
            for key, meaning in (spec.get("criteria") or {}).items():
                s = 0.0
                for ph in _phrases(str(meaning)):
                    if _has_phrase(low, ph):
                        s = max(s, 0.55 + min(0.3, 0.05 * len(ph.split()) + 0.01 * len(ph)))
                for ex, ans in examples:
                    if ans == key:
                        s = max(s, 0.95 * self._example_score(toks, ex))
                scores[str(key)] = s
            if not scores:
                continue
            ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
            best, top = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 0.0
            if top <= 0.0:
                out[name] = {"choice": "", "confidence": 0.0}
            elif top - second < 0.05:
                out[name] = {"choice": best, "confidence": round(min(top, 0.3), 3)}  # a tie is not a decision
            else:
                out[name] = {"choice": best, "confidence": round(top, 3)}
        return out

    def _example_score(self, state_tokens: set[str], example: str) -> float:
        ex = _tokens(example)
        if not ex:
            return 0.0
        overlap = len(ex & state_tokens) / len(ex)
        return overlap if overlap >= self.example_overlap else 0.0


# --------------------------------------------------------------------------- #
# record / replay
# --------------------------------------------------------------------------- #


def cassette_key(state: str, name: str, spec: dict[str, Any], model: str = "") -> str:
    blob = json.dumps({"s": " ".join(state.split()).lower(), "n": name, "q": spec, "m": model}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode()).hexdigest()


class ReplayTransport:
    """Cassette in front of ``inner``. ``mode``:

    ``auto``    replay a hit, forward and record a miss (default)
    ``replay``  never call ``inner``: a miss abstains (fully offline, reproducible)
    ``record``  always call ``inner`` and overwrite
    """

    def __init__(self, path: str | Path, inner: Transport | None = None, *, mode: str = "auto", model: str = "") -> None:
        self.path = Path(path)
        self.inner = inner
        self.mode = mode if inner is not None else "replay"
        self.model = model or str(getattr(inner, "model", "") or "")
        self.name = f"replay({getattr(inner, 'name', 'none')})"
        self.blocking = bool(inner is not None and getattr(inner, "blocking", False) and self.mode != "replay")
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._tape: dict[str, Any] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    self._tape[row["key"]] = row["answer"]

    def ask(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        missing: dict[str, Any] = {}
        keys = {name: cassette_key(state, name, spec, self.model) for name, spec in questions.items()}
        with self._lock:
            for name, spec in questions.items():
                if self.mode != "record" and keys[name] in self._tape:
                    out[name] = self._tape[keys[name]]
                    self.hits += 1
                else:
                    missing[name] = spec
        if missing:
            self.misses += len(missing)
            if self.inner is None or self.mode == "replay":
                if not out:
                    raise TransportError("cassette_miss")
                return out
            fresh = self.inner.ask(state, missing, timeout_s=timeout_s)
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    for name, answer in fresh.items():
                        self._tape[keys[name]] = answer
                        fh.write(json.dumps({"key": keys[name], "name": name, "state": state[:400], "answer": answer}, ensure_ascii=False) + "\n")
            out.update(fresh)
        return out


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #


def _api_key(repo_root: Path | None = None) -> str:
    for name in ("DUPLEXAGENT_DECISION_API_KEY", "OPENROUTER_API_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    named = os.environ.get("DUPLEXAGENT_KEY_FILE", "").strip()
    path = Path(named) if named else (repo_root or Path(__file__).resolve().parents[2]) / "secrets" / "openrouter.key"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


def transport_from_env(kind: str | None = None) -> Transport:
    """Build a transport from the environment.

    ``DUPLEXAGENT_DECISION_TRANSPORT``  jev (default) | lexical | replay | off
    ``DUPLEXAGENT_DECISION_URL``        unset: OpenRouter System One. Empty: off. Else a server URL.
    ``DUPLEXAGENT_DECISION_MODEL``      default ``typesafe/jev-1.14``
    ``DUPLEXAGENT_DECISION_TIMEOUT``    seconds; default 0.5 local, 8 remote
    ``DUPLEXAGENT_DECISION_API_KEY``    else ``OPENROUTER_API_KEY``, else ``secrets/openrouter.key``
    ``DUPLEXAGENT_DECISION_CASSETTE``   cassette path for ``replay`` (JEV answers a miss when a key is set)
    """
    kind = (kind or os.environ.get("DUPLEXAGENT_DECISION_TRANSPORT") or "jev").strip().lower()
    if kind in {"off", "none", "rules", "null"}:
        return NullTransport()
    if kind == "lexical":
        return LexicalTransport()
    url = os.environ.get("DUPLEXAGENT_DECISION_URL", DEFAULT_URL).strip() if "DUPLEXAGENT_DECISION_URL" in os.environ else DEFAULT_URL
    model = os.environ.get("DUPLEXAGENT_DECISION_MODEL", DEFAULT_MODEL).strip() if "DUPLEXAGENT_DECISION_MODEL" in os.environ else DEFAULT_MODEL
    timeout_raw = os.environ.get("DUPLEXAGENT_DECISION_TIMEOUT", "").strip()
    try:
        timeout_s = float(timeout_raw) if timeout_raw else None
    except ValueError:
        raise ValueError(f"DUPLEXAGENT_DECISION_TIMEOUT must be a number of seconds, got {timeout_raw!r}") from None
    jev: Transport | None = None
    if url:
        jev = JevTransport(url, model=model, api_key=_api_key(), timeout_s=timeout_s)
    if kind == "replay":
        cassette = os.environ.get("DUPLEXAGENT_DECISION_CASSETTE", "runs/decisions/cassette.jsonl")
        return ReplayTransport(cassette, jev, model=model)
    if kind != "jev":
        raise ValueError(f"unknown decision transport {kind!r} (DUPLEXAGENT_DECISION_TRANSPORT): jev | lexical | replay | off")
    return jev or NullTransport()
