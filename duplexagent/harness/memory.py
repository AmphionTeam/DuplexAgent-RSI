"""Memory: shared conversational context and duplex state.

Both the frontend and the backend rely on shared conversational context. In a
black-box speech API the frontend's internal state is unreadable, so Memory
reconstructs it from the event stream: user transcripts, agent transcripts,
delivered results, and live duplex state (who is speaking now). Worker packages
context from it, Deliver times result delivery with it, and on a frontend
``context_reset`` it can re-inject a compact recovery summary.

Editable data surface: ``genome/memory/config.json``
  recent_turns            how many turns go into the worker context package
  settle_window_ms        how long after the last user transcript ASR is "settled"
  compaction_max_turns    when to summarise older turns
  reset_reinject          whether to inject a summary after context_reset
"""

from __future__ import annotations

from typing import Any

from duplexagent.core.events import FrontendEvent
from duplexagent.harness.base import Genome, MemoryModule


class Memory(MemoryModule):
    name = "memory"

    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        cfg = genome.json("memory")
        self.recent_turns_n: int = int(cfg.get("recent_turns", 6))
        self.settle_window_ms: int = int(cfg.get("settle_window_ms", 400))
        self.compaction_max_turns: int = int(cfg.get("compaction_max_turns", 40))
        self.reset_reinject: bool = bool(cfg.get("reset_reinject", True))

        self.turns: list[dict[str, Any]] = []  # {role, text, t_ms, final}
        self.delivered: list[dict[str, Any]] = []  # {task_id, version, spoken_answer, t_ms}
        self.summary: str = ""
        # duplex state
        self.user_speaking = False
        self.agent_speaking = False
        self.last_user_audio_ms = -10_000
        self.last_user_text_ms = -10_000
        self.last_agent_ms = -10_000
        self._user_partial = ""
        self._agent_partial = ""
        self.context_resets = 0
        # when the user's current (or last) utterance began; a frontend can call a tool on it
        # before its transcript arrives
        self.user_turn_start_ms = -10_000

    # ------------------------------------------------------------------ #
    # event ingestion
    # ------------------------------------------------------------------ #
    def observe(self, ev: FrontendEvent) -> None:
        t = ev.t_ms
        if ev.type == "user_speech_started":
            if not self._user_partial and self.last_user_turn_ms() >= self.user_turn_start_ms:
                self.user_turn_start_ms = t
            self.user_speaking = True
            self.last_user_audio_ms = t
        elif ev.type == "user_speech_stopped":
            self.user_speaking = False
            self.last_user_audio_ms = t
        elif ev.type == "user_transcript":
            self.last_user_text_ms = t
            if ev.final:
                text = _join_transcript(self._user_partial, ev.text)
                self._user_partial = ""
                if text:
                    self._append("user", text, t)
            else:
                self._user_partial = _join_transcript(self._user_partial, ev.text)
        elif ev.type == "agent_speech_started":
            self.agent_speaking = True
            self.last_agent_ms = t
        elif ev.type == "agent_transcript":
            self.last_agent_ms = t
            self.agent_speaking = True
            if ev.final:
                text = ev.text or self._agent_partial
                self._agent_partial = ""
                if text:
                    self._append("agent", text, t)
            else:
                self._agent_partial = (self._agent_partial + ev.text).strip()
        elif ev.type == "agent_speech_stopped":
            self.agent_speaking = False
            self.last_agent_ms = t
            if self._agent_partial:
                self._append("agent", self._agent_partial, t, interrupted=(ev.reason == "interrupted"))
                self._agent_partial = ""
        elif ev.type == "context_reset":
            self.context_resets += 1
        if len(self.turns) > self.compaction_max_turns:
            self.compact()

    def _append(self, role: str, text: str, t_ms: int, **extra: Any) -> None:
        self.turns.append({"role": role, "text": text, "t_ms": t_ms, **extra})

    def record_delivery(self, task_id: str, version: int, spoken_answer: str, t_ms: int) -> None:
        self.delivered.append({"task_id": task_id, "version": version, "spoken_answer": spoken_answer, "t_ms": t_ms})

    # ------------------------------------------------------------------ #
    # views used by other modules
    # ------------------------------------------------------------------ #
    def settled_user_text(self, now_ms: int) -> str:
        """Latest *final* user utterance. Partial text is included only if the
        settle window has elapsed since the last transcript event."""
        last = next((t["text"] for t in reversed(self.turns) if t["role"] == "user"), "")
        if self.last_user_turn_ms() < self.user_turn_start_ms:
            # the user has begun a new utterance whose transcript is not in yet: the last
            # final one answers an earlier request and must not stand in for this one
            last = ""
        if self._user_partial and now_ms - self.last_user_text_ms >= self.settle_window_ms:
            return (last + " " + self._user_partial).strip()
        return last

    def user_text_since(self, t_ms: int) -> str:
        """Join every final user transcript from ``t_ms`` onward, recovering an utterance
        that ASR split across segments (e.g. "in window 2, add a" / "add a high score")."""
        out = ""
        for t in self.turns:
            if t["role"] == "user" and t["t_ms"] >= t_ms:
                out = _join_transcript(out, t["text"]) if out else t["text"]
        return out

    def last_user_turn_ms(self) -> int:
        return next((t["t_ms"] for t in reversed(self.turns) if t["role"] == "user"), -1)

    def recent_turns(self, n: int | None = None) -> list[dict[str, str]]:
        n = n or self.recent_turns_n
        return [{"role": t["role"], "text": t["text"]} for t in self.turns[-n:]]

    def prior_results(self, n: int = 3) -> list[dict[str, Any]]:
        return self.delivered[-n:]

    def quiet_for_ms(self, now_ms: int) -> int:
        """Milliseconds since anyone last produced speech/audio."""
        last = max(self.last_user_audio_ms, self.last_user_text_ms, self.last_agent_ms)
        return now_ms - last

    def is_quiet(self, now_ms: int, quiet_ms: int) -> bool:
        return (not self.user_speaking) and (not self.agent_speaking) and self.quiet_for_ms(now_ms) >= quiet_ms

    # ------------------------------------------------------------------ #
    # compaction & reset recovery
    # ------------------------------------------------------------------ #
    def compact(self) -> None:
        keep = self.recent_turns_n * 2
        old, self.turns = self.turns[:-keep], self.turns[-keep:]
        lines = [f"{t['role']}: {t['text'][:120]}" for t in old[-12:]]
        self.summary = (self.summary + "\n" + "\n".join(lines)).strip()[-2000:]

    def reset_recovery_text(self) -> str:
        if not self.reset_reinject:
            return ""
        parts = []
        if self.summary:
            parts.append("Earlier in this conversation: " + self.summary.replace("\n", " ")[:600])
        for d in self.delivered[-2:]:
            parts.append(f"You already told the user: {d['spoken_answer'][:200]}")
        return " ".join(parts)

    def snapshot(self) -> dict[str, Any]:
        return {
            "turns": len(self.turns),
            "delivered": len(self.delivered),
            "user_speaking": self.user_speaking,
            "agent_speaking": self.agent_speaking,
            "context_resets": self.context_resets,
        }


def _norm(text: str) -> str:
    return " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in text).split())


def _join_transcript(earlier: str, later: str) -> str:
    """Two pieces of one user turn as one text.

    Frontends stream transcripts two ways. Some send segments ("what is the" then
    "weather in Paris"): the pieces are joined. Some send the utterance so far, again and
    again, and then the whole of it as the final ("Actually stop, I" then "Actually stop, I
    don't need that"): the later piece already contains the earlier one and replaces it.
    Joining those would repeat the opening words in the text every module reads."""
    earlier, later = (earlier or "").strip(), (later or "").strip()
    if not earlier or not later:
        return earlier or later
    a, b = _norm(earlier), _norm(later)
    if not a:
        return later
    if b.startswith(a) or a in b:
        return later
    if a.startswith(b) or b in a:
        return earlier
    return f"{earlier} {later}"

