"""Speech for a rendered test conversation.

``default_tts()`` picks ElevenLabs (``ElevenLabsTTS``) when ``ELEVENLABS_API_KEY`` is set,
else OpenRouter; ``DUPLEXAGENT_TTS=elevenlabs | openrouter`` chooses explicitly.

The OpenRouter engine is ``x-ai/grok-voice-tts-1.0``
(``POST /api/v1/audio/speech``). The same OpenRouter key as the worker is
used. Results are cached as 24 kHz mono PCM16 wavs under ``runs/tts_cache``.

``DUPLEXAGENT_TTS_MODEL`` and ``DUPLEXAGENT_TTS_VOICE`` override the model and
the voice used when a persona does not name one. ``eve``, ``ara``, ``rex``,
``sal``, and ``leo`` are the voices this model accepts.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import wave
from dataclasses import dataclass
from pathlib import Path

import httpx

DEFAULT_MODEL = "x-ai/grok-voice-tts-1.0"
DEFAULT_VOICE = "eve"
DEFAULT_URL = "https://openrouter.ai/api/v1/audio/speech"
RATE = 24_000
_VOICES = {"eve", "ara", "rex", "sal", "leo"}
# Qwen3-TTS speaker names that older persona rows still carry.
_SPEAKER_VOICE = {
    "ryan": "rex",
    "aiden": "sal",
    "serena": "eve",
    "vivian": "ara",
}


class TTSUnavailable(RuntimeError):
    pass


@dataclass
class Utterance:
    text: str
    speaker: str = DEFAULT_VOICE
    language: str = "English"
    instruct: str = ""

    def voice(self) -> str:
        raw = (self.speaker or DEFAULT_VOICE).strip()
        key = raw.lower()
        if key in _VOICES:
            return key
        return _SPEAKER_VOICE.get(key, os.environ.get("DUPLEXAGENT_TTS_VOICE", DEFAULT_VOICE).strip().lower() or DEFAULT_VOICE)

    def key(self, tag: str) -> str:
        return hashlib.sha1("|".join([self.text.strip(), self.voice(), self.language, self.instruct, tag]).encode("utf-8")).hexdigest()


def _openrouter_key() -> str:
    key = os.environ.get("DUPLEXAGENT_BACKEND_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or ""
    if key.strip():
        return key.strip()
    path = Path(os.environ.get("DUPLEXAGENT_KEY_FILE", "secrets/openrouter.key"))
    if not path.is_file():
        root = Path(__file__).resolve().parents[3]
        path = root / "secrets" / "openrouter.key"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


def _pcm16(data: bytes) -> tuple[bytes, int]:
    """Return mono PCM16 bytes and the source rate. A wav container is unpacked. Raw PCM is 24 kHz."""
    if data[:4] == b"RIFF":
        with wave.open(io.BytesIO(data), "rb") as fh:
            if fh.getsampwidth() != 2:
                raise TTSUnavailable(f"wav sample width {fh.getsampwidth()} is not 16-bit")
            raw = fh.readframes(fh.getnframes())
            if fh.getnchannels() == 2:
                import array
                stereo = array.array("h")
                stereo.frombytes(raw)
                mono = array.array("h", (stereo[i] for i in range(0, len(stereo), 2)))
                raw = mono.tobytes()
            return raw, fh.getframerate()
    return data, RATE


def _resample_pcm16(raw: bytes, src: int, dst: int) -> bytes:
    if src == dst or not raw:
        return raw
    import array
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if not samples:
        return b""
    n_out = max(1, int(round(len(samples) * dst / src)))
    out = array.array("h")
    last = len(samples) - 1
    for i in range(n_out):
        pos = i * last / max(n_out - 1, 1)
        j = int(pos)
        frac = pos - j
        a = samples[j]
        b = samples[min(j + 1, last)]
        out.append(int(a + (b - a) * frac))
    return out.tobytes()


def _write_wav(path: Path, pcm: bytes, rate: int = RATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(pcm)


class TTSClient:
    """OpenRouter speech. ``synth`` returns 24 kHz mono PCM16 bytes."""

    def __init__(self, *, model: str | None = None, api_key: str | None = None, base_url: str | None = None, cache_dir: str | Path | None = None, timeout_s: float = 60.0) -> None:
        self.model = model or os.environ.get("DUPLEXAGENT_TTS_MODEL", DEFAULT_MODEL)
        self.api_key = api_key if api_key is not None else _openrouter_key()
        root = (base_url or os.environ.get("DUPLEXAGENT_BACKEND_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
        self.url = root + "/audio/speech" if not root.endswith("/audio/speech") else root
        self.cache_dir = Path(cache_dir or os.environ.get("DUPLEXAGENT_TTS_CACHE", "runs/tts_cache"))
        self.timeout_s = timeout_s
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.n_hits = 0
        self.n_synth = 0

    def available(self) -> bool:
        return bool(self.api_key)

    def _path(self, u: Utterance) -> Path:
        return self.cache_dir / f"{u.key(self.model)}.wav"

    def cached(self, u: Utterance) -> bytes | None:
        p = self._path(u)
        if not p.is_file():
            return None
        raw, rate = _pcm16(p.read_bytes())
        return _resample_pcm16(raw, rate, RATE)

    def synth(self, u: Utterance) -> bytes:
        hit = self.cached(u)
        if hit is not None:
            self.n_hits += 1
            return hit
        if not self.api_key:
            raise TTSUnavailable("no OpenRouter key (OPENROUTER_API_KEY or secrets/openrouter.key)")
        text = u.text.strip()
        if not text:
            raise TTSUnavailable("empty text")
        try:
            response = httpx.post(
                self.url,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json={"model": self.model, "input": text, "voice": u.voice(), "response_format": "pcm"},
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise TTSUnavailable(f"{self.url}: {exc}") from exc
        if response.status_code != 200:
            raise TTSUnavailable(f"{self.url}: HTTP {response.status_code} {response.text[:200]}")
        raw, rate = _pcm16(response.content)
        pcm = _resample_pcm16(raw, rate, RATE)
        if not pcm:
            raise TTSUnavailable("speech response was empty")
        _write_wav(self._path(u), pcm)
        self.n_synth += 1
        return pcm

    def synth_many(self, utts: list[Utterance]) -> list[bytes]:
        return [self.synth(u) for u in utts]


ELEVENLABS_MODEL = "eleven_flash_v2_5"  # multilingual (Chinese included), ~75 ms model latency
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
# persona voice -> premade ElevenLabs voice (available on every account)
ELEVENLABS_VOICES = {
    "eve": "EXAVITQu4vr4xnSDxMaL",  # Sarah
    "ara": "cgSgspJ2msm6clMCkdW9",  # Jessica
    "rex": "CwhRBWXzGAHq8TQ4Fs17",  # Roger
    "sal": "cjVigY5qzO86Huf0OWal",  # Eric
    "leo": "nPczCjzI2devNBz1zQrb",  # Brian
}
# Chinese text goes to native Mandarin library voices: an English voice speaking Chinese was
# misheard by Qwen ASR ("要不要带伞" -> "有没有大风"); library voices need no voice slot.
ELEVENLABS_VOICES_ZH = {
    "eve": "hkfHEbBvdQFNX4uWHqRF",  # Stacy
    "ara": "ByhETIclHirOlWnWKhHc",  # Shan Shan
    "rex": "4VZIsMPtgggwNg7OXbPY",  # James Gao
    "sal": "MI36FIkp9wRP7cpWKPTl",  # Evan Zhao
    "leo": "pU9NaAwkoR3v0Mrg3uKz",  # Haoran
}
_HAN = re.compile(r"[\u3400-\u9fff]")


def _elevenlabs_key() -> str:
    key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("DUPLEXAGENT_ELEVENLABS_KEY_FILE", "").strip()
    if path and Path(path).expanduser().is_file():
        return Path(path).expanduser().read_text(encoding="utf-8").strip()
    return ""


class ElevenLabsTTS(TTSClient):
    """ElevenLabs speech, same cache and output as ``TTSClient``: 24 kHz mono PCM16.

    ``DUPLEXAGENT_ELEVENLABS_MODEL`` picks the model; a persona voice (eve, ara, rex, sal,
    leo) maps to a premade voice, and ``DUPLEXAGENT_ELEVENLABS_VOICE`` sets a voice id for
    every utterance instead."""

    def __init__(self, *, model: str | None = None, api_key: str | None = None, cache_dir: str | Path | None = None, timeout_s: float = 60.0) -> None:
        super().__init__(model=model or os.environ.get("DUPLEXAGENT_ELEVENLABS_MODEL", ELEVENLABS_MODEL), api_key=api_key if api_key is not None else _elevenlabs_key(), cache_dir=cache_dir, timeout_s=timeout_s)
        self.voice_override = os.environ.get("DUPLEXAGENT_ELEVENLABS_VOICE", "").strip()
        self.url = ELEVENLABS_URL

    def voice_id(self, u: Utterance) -> str:
        if self.voice_override:
            return self.voice_override
        han = len(_HAN.findall(u.text))
        table = ELEVENLABS_VOICES_ZH if han and han * 3 >= sum(c.isascii() and c.isalpha() for c in u.text) else ELEVENLABS_VOICES
        return table.get(u.voice(), table["eve"])

    def _path(self, u: Utterance) -> Path:
        return self.cache_dir / f"{u.key('elevenlabs:' + self.model + ':' + self.voice_id(u))}.wav"

    def synth(self, u: Utterance) -> bytes:
        hit = self.cached(u)
        if hit is not None:
            self.n_hits += 1
            return hit
        if not self.api_key:
            raise TTSUnavailable("no ElevenLabs key (ELEVENLABS_API_KEY or DUPLEXAGENT_ELEVENLABS_KEY_FILE)")
        text = u.text.strip()
        if not text:
            raise TTSUnavailable("empty text")
        url = f"{self.url}/{self.voice_id(u)}"
        last = ""
        for attempt in range(3):
            try:
                response = httpx.post(url, params={"output_format": f"pcm_{RATE}"}, headers={"xi-api-key": self.api_key, "Content-Type": "application/json"}, json={"text": text, "model_id": self.model}, timeout=self.timeout_s)
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
                continue
            if response.status_code == 429 or response.status_code >= 500:
                last = f"HTTP {response.status_code}"
                import time

                time.sleep(1.5 * (attempt + 1))
                continue
            if response.status_code != 200:
                raise TTSUnavailable(f"elevenlabs: HTTP {response.status_code} {response.text[:200]}")
            pcm = response.content[: len(response.content) - (len(response.content) % 2)]
            if not pcm:
                raise TTSUnavailable("speech response was empty")
            _write_wav(self._path(u), pcm)
            self.n_synth += 1
            return pcm
        raise TTSUnavailable(f"elevenlabs: {last}")


class SilenceTTS:
    """Same timeline as speech, with silence in place of each utterance."""

    model = "silence"
    n_hits = 0
    n_synth = 0

    def available(self) -> bool:
        return True

    def synth(self, u: Utterance) -> bytes:
        words = max(1, len(u.text.split()))
        n = int(RATE * words * 0.08)
        return bytes(max(n, RATE // 10) * 2)

    def synth_many(self, utts: list[Utterance]) -> list[bytes]:
        return [self.synth(u) for u in utts]


def default_tts() -> TTSClient:
    """``DUPLEXAGENT_TTS=elevenlabs | openrouter``; unset: ElevenLabs when its key is
    present, else OpenRouter."""
    choice = os.environ.get("DUPLEXAGENT_TTS", "").strip().lower()
    if choice in ("openrouter", "grok"):
        return TTSClient()
    if choice == "elevenlabs" or _elevenlabs_key():
        return ElevenLabsTTS()
    return TTSClient()
