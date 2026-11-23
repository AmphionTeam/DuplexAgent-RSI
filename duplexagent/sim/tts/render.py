"""Place synthesised user turns on one 24 kHz PCM timeline."""

from __future__ import annotations

import array
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.sim.scenario import Scenario, UserTurn
from duplexagent.sim.taxonomy import PERSONAS
from duplexagent.sim.tts.client import RATE, SilenceTTS, TTSClient, Utterance

_LANG = {"en": "English", "zh": "Chinese", "mixed": "Chinese"}
_BACKCHANNEL_TEXT = {"mm-hmm": "Mm-hmm.", "uh-huh": "Uh-huh.", "mhm": "Mhm.", "right": "Right.", "okay yeah": "Okay, yeah."}


@dataclass
class RenderedTurn:
    index: int
    t_ms: int
    duration_ms: int
    intent: str
    text: str
    speaker: str
    instruct: str
    cache_key: str


@dataclass
class RenderedScenario:
    scenario: Scenario
    pcm: bytes
    rate: int
    turns: list[RenderedTurn]
    condition: str
    persona: str
    seed: int
    tail_ms: int
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        return int(len(self.pcm) / 2 / self.rate * 1000)

    def write(self, wav_path: str | Path) -> Path:
        import wave

        p = Path(wav_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(p), "wb") as fh:
            fh.setnchannels(1)
            fh.setsampwidth(2)
            fh.setframerate(self.rate)
            fh.writeframes(self.pcm)
        manifest = {
            "scenario_id": self.scenario.scenario_id,
            "condition": self.condition,
            "persona": self.persona,
            "seed": self.seed,
            "rate": self.rate,
            "duration_ms": self.duration_ms,
            "tail_ms": self.tail_ms,
            "turns": [t.__dict__ for t in self.turns],
            **self.extra,
        }
        p.with_suffix(".json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")
        return p


def persona_voice(persona: str, language: str) -> tuple[str, str]:
    if persona in PERSONAS:
        return PERSONAS[persona]
    return ("ara", "") if language.startswith("zh") else ("rex", "")


def utterance_for(turn: UserTurn, persona: str, language: str) -> Utterance | None:
    if turn.intent == "vocal_tic" or turn.intent == "silence" or not turn.text.strip():
        return None
    speaker, instruct = persona_voice(persona, language)
    text = _BACKCHANNEL_TEXT.get(turn.text.strip().lower(), turn.text) if turn.intent == "backchannel" else turn.text
    lang = _LANG.get(language, "English")
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        lang = "Chinese"
    return Utterance(text=text, speaker=speaker, language=lang, instruct=instruct)


def _samples(pcm: bytes) -> array.array:
    out = array.array("h")
    out.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    return out


def _mix(track: array.array, pcm: bytes, start: int) -> None:
    src = _samples(pcm)
    for i, sample in enumerate(src):
        j = start + i
        if j >= len(track):
            break
        mixed = int(track[j]) + int(sample)
        track[j] = max(-32768, min(32767, mixed))


def render_scenario(sc: Scenario, tts: TTSClient | SilenceTTS, *, tail_ms: int = 1500, lead_ms: int = 300) -> RenderedScenario:
    """Build the user track. Turn offsets stay as scripted, shifted by ``lead_ms``."""
    spec = sc.audio
    utts: list[tuple[int, Utterance | None]] = [(i, utterance_for(t, spec.persona, sc.language)) for i, t in enumerate(sc.turns)]
    voiced = [u for _, u in utts if u is not None]
    wavs = tts.synth_many(voiced) if voiced else []
    by_index: dict[int, bytes] = {}
    it = iter(wavs)
    for i, u in utts:
        if u is not None:
            by_index[i] = next(it)
        elif sc.turns[i].intent == "vocal_tic":
            by_index[i] = bytes(int(RATE * 0.4) * 2)
    new_sc = sc.model_copy(deep=True)
    rendered: list[RenderedTurn] = []
    end_ms = max([t.t_ms for t in sc.turns] + [0]) + tail_ms
    for i, t in enumerate(new_sc.turns):
        pcm = by_index.get(i)
        if pcm is None:
            rendered.append(RenderedTurn(i, t.t_ms + lead_ms, t.duration_ms or 0, t.intent, t.text, "", "", ""))
            continue
        dur = int(len(pcm) / 2 / RATE * 1000)
        t.duration_ms = dur
        u = utts[i][1]
        tag = getattr(tts, "model", "silence")
        rendered.append(RenderedTurn(i, t.t_ms + lead_ms, dur, t.intent, t.text, u.speaker if u else "", u.instruct if u else "", u.key(tag) if u else ""))
        end_ms = max(end_ms, t.t_ms + lead_ms + dur + tail_ms)
    n = max(1, int(end_ms * RATE / 1000))
    track: array.array = array.array("h", [0] * n)
    for i, pcm in by_index.items():
        start = int((sc.turns[i].t_ms + lead_ms) * RATE / 1000)
        _mix(track, pcm, start)
    for t in new_sc.turns:
        t.t_ms += lead_ms
    return RenderedScenario(
        scenario=new_sc,
        pcm=track.tobytes(),
        rate=RATE,
        turns=rendered,
        condition=spec.condition,
        persona=spec.persona,
        seed=spec.seed,
        tail_ms=tail_ms,
        extra={"tts": type(tts).__name__, "lead_ms": lead_ms},
    )


def content_key(sc: Scenario) -> str:
    return hashlib.sha1(sc.scenario_id.encode("utf-8")).hexdigest()[:8]
