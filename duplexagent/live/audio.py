"""Audio plumbing for a live exam: play user PCM into the frontend, capture the agent."""

from __future__ import annotations

import array
import asyncio
import time
import wave
from pathlib import Path
from typing import Any, Awaitable, Callable


def pcm_duration_ms(pcm: bytes, rate: int = 24000) -> int:
    return int(len(pcm) / 2 / rate * 1000)


def write_wav(path: str | Path, pcm: bytes, rate: int = 24000) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(pcm)


class RealtimeDriver:
    """Streams PCM into the frontend at wall-clock rate, then keeps the line open
    with silence until :meth:`stop`. A duplex model needs a continuous input clock."""

    def __init__(self, send_audio: Callable[[bytes], Awaitable[None]], *, rate: int = 24000, frame_ms: int = 80) -> None:
        self.send_audio = send_audio
        self.rate = rate
        self.frame_ms = frame_ms
        self.frame_bytes = rate * frame_ms // 1000 * 2
        self.audio_done = asyncio.Event()
        self.t_audio_end_ms: int | None = None
        self._stop = asyncio.Event()
        self._t0: float | None = None
        self.frames_sent = 0

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - (self._t0 or time.monotonic())) * 1000)

    async def run(self, pcm: bytes) -> None:
        self._t0 = time.monotonic()
        silence = bytes(self.frame_bytes)
        n_frames = (len(pcm) + self.frame_bytes - 1) // self.frame_bytes
        i = 0
        while not self._stop.is_set():
            if i < n_frames:
                chunk = pcm[i * self.frame_bytes : (i + 1) * self.frame_bytes]
                if len(chunk) < self.frame_bytes:
                    chunk = chunk + bytes(self.frame_bytes - len(chunk))
            else:
                if self.t_audio_end_ms is None:
                    self.t_audio_end_ms = self.elapsed_ms()
                    self.audio_done.set()
                chunk = silence
            try:
                await self.send_audio(chunk)
            except Exception:
                if self.t_audio_end_ms is None:
                    self.t_audio_end_ms = self.elapsed_ms()
                self.audio_done.set()
                break
            self.frames_sent += 1
            i += 1
            target = self._t0 + (i * self.frame_ms) / 1000
            delay = target - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        self.audio_done.set()


class SegmentDriver(RealtimeDriver):
    """Continuous frame clock. User turns are enqueued while the session runs, with
    silence between them, so a barge-in can wait until the agent is actually speaking."""

    def __init__(self, send_audio: Callable[[bytes], Awaitable[None]], *, rate: int = 24000, frame_ms: int = 80, filler: bytes = b"") -> None:
        super().__init__(send_audio, rate=rate, frame_ms=frame_ms)
        self.filler = filler if len(filler) >= self.frame_bytes else bytes(self.frame_bytes)
        self._queue: list[tuple[bytes, asyncio.Event]] = []
        self._finish = False

    async def play(self, pcm: bytes) -> None:
        done = asyncio.Event()
        self._queue.append((pcm, done))
        await done.wait()

    def finish(self) -> None:
        self._finish = True

    async def run(self, pcm: bytes = b"") -> None:
        self._t0 = time.monotonic()
        i = 0
        n_fill = max(1, len(self.filler) // self.frame_bytes)
        cur: bytes | None = None
        cur_done: asyncio.Event | None = None
        pos = 0
        while not self._stop.is_set():
            if cur is None and self._queue:
                cur, cur_done = self._queue.pop(0)
                pos = 0
            if cur is not None:
                chunk = cur[pos : pos + self.frame_bytes]
                pos += self.frame_bytes
                if len(chunk) < self.frame_bytes:
                    chunk = chunk + bytes(self.frame_bytes - len(chunk))
                if pos >= len(cur):
                    if cur_done is not None:
                        cur_done.set()
                    cur, cur_done = None, None
            else:
                if self._finish and self.t_audio_end_ms is None:
                    self.t_audio_end_ms = self.elapsed_ms()
                    self.audio_done.set()
                k = (i % n_fill) * self.frame_bytes
                chunk = self.filler[k : k + self.frame_bytes]
                if len(chunk) < self.frame_bytes:
                    chunk = chunk + bytes(self.frame_bytes - len(chunk))
            try:
                await self.send_audio(chunk)
            except Exception:
                if self.t_audio_end_ms is None:
                    self.t_audio_end_ms = self.elapsed_ms()
                self.audio_done.set()
                break
            self.frames_sent += 1
            i += 1
            target = self._t0 + (i * self.frame_ms) / 1000
            delay = target - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        for _, ev in self._queue:
            ev.set()
        if cur_done is not None:
            cur_done.set()


class AudioCapture:
    """Drains ``frontend.audio_out`` into a buffer aligned to the session clock."""

    def __init__(self, queue: asyncio.Queue[bytes], now_ms: Callable[[], int], *, rate: int = 24000) -> None:
        self.queue = queue
        self.now_ms = now_ms
        self.rate = rate
        self.chunks: list[tuple[int, bytes]] = []
        self.n_bytes = 0

    async def run(self) -> None:
        while True:
            pcm = await self.queue.get()
            self.chunks.append((self.now_ms(), pcm))
            self.n_bytes += len(pcm)

    def render(self, total_ms: int) -> bytes:
        n = max(int(total_ms * self.rate / 1000), 1)
        buf = array.array("h", [0] * n)
        cursor = 0
        for t_ms, pcm in self.chunks:
            x = array.array("h")
            x.frombytes(pcm[: len(pcm) - len(pcm) % 2])
            start = max(int(t_ms * self.rate / 1000), cursor)
            if start >= n:
                break
            end = min(start + len(x), n)
            buf[start:end] = array.array("h", x[: end - start])
            cursor = start + len(x)
        return buf.tobytes()

    def summary(self) -> dict[str, Any]:
        return {"chunks": len(self.chunks), "audio_ms": int(self.n_bytes / 2 / self.rate * 1000)}
