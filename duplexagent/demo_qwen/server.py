"""Demo web server: the browser dashboard, the desktop pet page and one voice session per connection.

    GET  /                       the dashboard (static/index.html)
    GET  /pet                    the desktop companion page (opened by --surface pet)
    GET  /static/*               UI assets
    GET  /api/config             what the UI needs: genome, models, audio rates, tools (no keys)
    GET  /api/health             speech API reachability (a real session round trip), which keys
                                 are present (booleans only), coding agents
    GET  /api/genome             the genome's module files and the frontend instructions
    WS   /ws                     one QwenDemoBridge per connection (?surface=pet: companion stage cues):
                                   browser -> server: binary PCM16 frames at the provider's input rate
                                                      | {"type":"text","text":...} | {"type":"interrupt"}
                                                      | {"type":"flush_playback"} | {"type":"renew"}
                                                      | {"type":"view","mode":"pet"|...} | {"type":"avatar",...}
                                                      | {"type":"status"} | {"type":"ping","t":...}
                                   server -> browser: binary PCM16 at the provider's output rate (agent)
                                                      | JSON events (see session.py)

Run:  python -m duplexagent.demo_qwen.server  (or ./scripts/run.sh)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketState

from duplexagent.core.events import FrontendCommand
from duplexagent.demo_qwen.config import DemoQwenConfig
from duplexagent.demo_qwen.session import QwenDemoBridge, load_demo_harness

log = logging.getLogger("duplexagent.demo_qwen")


def create_app(cfg: DemoQwenConfig | None = None) -> FastAPI:
    cfg = cfg or DemoQwenConfig()
    harness = load_demo_harness(cfg)
    cfg.workspace_root.mkdir(parents=True, exist_ok=True)
    cfg.trace_root.mkdir(parents=True, exist_ok=True)
    caps = cfg.provider().capabilities
    app = FastAPI(title="DuplexAgent demo")
    app.state.cfg = cfg
    app.state.harness = harness
    app.state.bridges: dict[int, QwenDemoBridge] = {}
    app.mount("/static", StaticFiles(directory=str(cfg.static_dir)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(str(cfg.static_dir / "index.html"))

    @app.get("/pet")
    async def pet_page() -> FileResponse:
        return FileResponse(str(cfg.static_dir / "pet.html"))

    @app.get("/api/config")
    async def api_config() -> JSONResponse:
        pol = harness.policy
        return JSONResponse(
            {
                "genome": harness.genome.version,
                "genome_parent": harness.genome.manifest.get("parent", ""),
                "genome_description": harness.genome.manifest.get("description", ""),
                "overrides": list(harness.overrides),
                "frontend": {"name": cfg.interaction(), "model": cfg.realtime_model, "url": cfg.redact(cfg.speech_url()), "in_rate": cfg.browser_in_rate, "out_rate": cfg.browser_out_rate, "voice": cfg.realtime_voice or ""},
                "backend": {"model": cfg.live.backend_model or harness.worker.cfg.get("model", ""), "base_url": cfg.live.backend_base_url},
                "handoff_tools": sorted(pol.handoff_tool_names()),
                "skills": [s["name"] for s in harness.worker.skills],
                "session_params": pol.session_params(caps),
                "conductor": getattr(harness.conductor, "cfg", {}),
                "assist": {"enabled": harness.new_assist().enabled, "channels": list(caps.assist_channels)},
                "greeting": cfg.greeting,
            }
        )

    @app.get("/api/genome")
    async def api_genome() -> JSONResponse:
        g = harness.genome
        out: dict[str, Any] = {"version": g.version, "parent": g.manifest.get("parent", ""), "modules": {}}
        for mod, spec in (g.manifest.get("modules") or {}).items():
            files = {}
            for rel in spec.get("data", []):
                if "*" in rel:
                    for p in sorted(g.root.glob(rel)):
                        files[str(p.relative_to(g.root))] = p.read_text(encoding="utf-8")[:6000]
                else:
                    p = g.root / rel
                    if p.exists():
                        files[rel] = p.read_text(encoding="utf-8")[:6000]
            for rel in spec.get("code", []):
                p = g.root / rel
                if p.exists():
                    files[rel] = p.read_text(encoding="utf-8")[:6000]
            out["modules"][mod] = {"decision": spec.get("decision", ""), "files": files}
        out["frontend_instructions"] = harness.policy.frontend_instructions(caps)
        return JSONResponse(out)

    @app.get("/api/health")
    async def api_health() -> JSONResponse:
        fe = await _probe_frontend(cfg)
        return JSONResponse(
            {
                "status": "ok" if fe["ok"] and cfg.live.api_key() else "degraded",
                "frontend": fe,
                "backend_key": bool(cfg.live.api_key()),
                "bocha_key": bool(cfg.bocha_key()),
                "agents": _agent_names(),
                "sessions": len(app.state.bridges),
                "genome": harness.genome.version,
            }
        )

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        # One sender, audio first. A shared lock let JSON traces (partial transcripts, pings)
        # sit in front of PCM and the browser underran — that was the choppy playback.
        audio_buf: deque[bytes] = deque()
        json_buf: deque[dict[str, Any]] = deque()
        cap_buf: deque[dict[str, Any]] = deque()  # captions / barge-in: never sit behind a PCM burst
        wake = asyncio.Event()
        _CAP = {"audio.clear", "session.ready", "session.error", "session.renewing", "session.renewed"}
        _CAP_KIND = {"user_transcript", "agent_transcript", "user_speech_started", "agent_speech_started", "barge_in"}

        def send_json(obj: dict[str, Any]) -> None:
            if ws.client_state != WebSocketState.CONNECTED:
                return
            # Frames already handed to the sender belong to the sentence being cut.
            # Drop them here, or the browser would keep them and play them as the
            # start of the next line.
            if obj.get("type") == "audio.clear":
                audio_buf.clear()
            dest = cap_buf if obj.get("type") in _CAP or obj.get("kind") in _CAP_KIND else json_buf
            if dest is json_buf and len(json_buf) > 120:
                json_buf.popleft()
            dest.append(obj)
            wake.set()

        def send_audio(pcm: bytes) -> None:
            if ws.client_state != WebSocketState.CONNECTED:
                return
            audio_buf.append(pcm)
            wake.set()

        async def _send_json(obj: dict[str, Any]) -> None:
            send_json(obj)

        async def _send_audio(pcm: bytes) -> None:
            send_audio(pcm)

        async def _flush_json(q: deque) -> None:
            if ws.client_state != WebSocketState.CONNECTED:
                return
            await ws.send_text(json.dumps(q.popleft(), ensure_ascii=False, default=str))

        def _pending_clear() -> bool:
            return any(item.get("type") == "audio.clear" for item in cap_buf)

        async def sender() -> None:
            try:
                while True:
                    # The cut has to be on the wire before any PCM queued with it.
                    # Audio is otherwise preferred, and the browser would play the
                    # new line's attack into the player that audio.clear then drops.
                    if _pending_clear():
                        if ws.client_state != WebSocketState.CONNECTED:
                            return
                        while cap_buf:
                            item = cap_buf[0]
                            await _flush_json(cap_buf)
                            if item.get("type") == "audio.clear":
                                break
                        continue
                    n = 0
                    while audio_buf and n < 3:
                        if ws.client_state != WebSocketState.CONNECTED:
                            return
                        await ws.send_bytes(audio_buf.popleft())
                        n += 1
                        if cap_buf:
                            await _flush_json(cap_buf)
                            break
                    if cap_buf:
                        await _flush_json(cap_buf)
                        continue
                    if not audio_buf and json_buf:
                        await _flush_json(json_buf)
                        continue
                    if audio_buf:
                        continue
                    wake.clear()
                    if audio_buf or json_buf or cap_buf:
                        continue
                    await wake.wait()
            except Exception:
                return

        sender_task = asyncio.create_task(sender(), name="qdemo:ws-sender")
        bridge = QwenDemoBridge(cfg, harness, send=_send_json, send_audio=_send_audio)
        if ws.query_params.get("surface") == "pet":
            bridge.companion = True
        key = id(bridge)
        app.state.bridges[key] = bridge
        try:
            await bridge.start()
        except Exception as exc:
            err = cfg.redact(f"{type(exc).__name__}: {str(exc)[:200]}")
            log.error("session start failed: %s", err)
            if not cfg.speech_key():
                hint = f"No {cfg.provider().label} key: {cfg.speech_key_hint()}."
            else:
                hint = f"Is the speech API reachable at {cfg.redact(cfg.speech_url())} and is the {cfg.provider().label} key valid?"
            send_json({"type": "session.error", "error": err, "hint": hint, "fatal": True})
            await asyncio.sleep(0.15)
            app.state.bridges.pop(key, None)
            sender_task.cancel()
            await bridge.close()
            if ws.client_state == WebSocketState.CONNECTED:
                await ws.close()
            return
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    await bridge.audio_in(msg["bytes"])
                elif msg.get("text"):
                    try:
                        obj = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    kind = obj.get("type")
                    if kind == "text" and obj.get("text"):
                        await bridge.text_in(str(obj["text"]))
                    elif kind == "interrupt":
                        await bridge.interrupt()
                    elif kind == "flush_playback":
                        await bridge.flush_playback()
                    elif kind == "status":
                        send_json(bridge.status())
                    elif kind == "renew":  # debug / UI: force a speech-session renewal (exercises the recovery path)
                        await bridge.renew("requested", force=True)
                    elif kind == "view":
                        bridge.set_companion(obj.get("mode") == "pet")
                    elif kind == "ping":
                        s = bridge.sess
                        send_json({"type": "pong", "t": obj.get("t"), "t_ms": s.clock.now_ms() if s else 0, "audio_seconds": round(s.audio_seconds, 1) if s else 0, "connected": bool(s and s.frontend.connected)})
                    elif kind == "avatar":
                        bridge.note_avatar(obj)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("ws loop")
        finally:
            app.state.bridges.pop(key, None)
            sender_task.cancel()
            await bridge.close()

    return app


async def _probe_frontend(cfg: DemoQwenConfig) -> dict[str, Any]:
    """Open a realtime session and wait for the first event. An invalid key shows up here."""
    from duplexagent.frontends.providers import realtime_args
    from duplexagent.frontends.realtime import RealtimeFrontend

    name = cfg.interaction()
    base = {"name": name, "url": cfg.redact(cfg.speech_url()), "model": cfg.realtime_model, "key_present": bool(cfg.speech_key())}
    if not base["key_present"]:
        return {"ok": False, **base, "error": f"no {cfg.provider().label} key: {cfg.speech_key_hint()}"}
    fe = RealtimeFrontend(**realtime_args(name, model=cfg.realtime_model))
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(fe.connect(), 8)
        if fe.dialect == "gemini":  # Gemini answers only after its setup message
            await fe.send(FrontendCommand(type="configure"))
        raw = json.loads(await asyncio.wait_for(fe._ws.recv(), 6))
        first = (fe._codec.decode(raw) if fe._codec else [raw]) or [{}]
        ms = int((time.monotonic() - t0) * 1000)
        if first[0].get("type") == "error":
            err = first[0].get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else err
            return {"ok": False, **base, "error": cfg.redact(str(msg or err))[:200], "ms": ms}
        return {"ok": True, **base, "first_event": first[0].get("type"), "ms": ms}
    except Exception as exc:
        return {"ok": False, **base, "error": cfg.redact(f"{type(exc).__name__}: {str(exc)[:160]}")}
    finally:
        await fe.close()


def _agent_names() -> list[str]:
    """Coding agents the worker can open windows on (``DUPLEXAGENT_AGENT`` first)."""
    from duplexagent.backends.agents.cli import agents_from_env

    try:
        return list(agents_from_env())
    except Exception:  # a misconfigured agent must not take the health check down
        return []


def main() -> None:
    import argparse

    import uvicorn

    from duplexagent.netenv import apply_proxy

    apply_proxy()
    ap = argparse.ArgumentParser(description="DuplexAgent demo server")
    ap.add_argument("--frontend", default=None, help="qwen | openai | stepfun | gemini (default: DUPLEXAGENT_FRONTEND, else qwen)")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--genome", default=None)
    ap.add_argument("--model", default=None, help="speech model id (default: the provider's)")
    ap.add_argument("--voice", default=None)
    ap.add_argument("--no-greeting", action="store_true")
    ap.add_argument("--https", action="store_true", help="serve TLS with a self-signed certificate (browsers only expose the microphone on https or localhost)")
    ap.add_argument("--surface", choices=("ui", "pet"), default=None, help="ui: browser dashboard (default). pet: desktop floating window, no browser")
    a = ap.parse_args()
    if a.frontend:
        import os

        os.environ["DUPLEXAGENT_FRONTEND"] = a.frontend
    cfg = DemoQwenConfig()
    if a.surface:
        cfg.surface = a.surface
    if a.genome:
        cfg.genome = Path(a.genome)
    if a.model:
        cfg.realtime_model = a.model
    if a.voice:
        cfg.realtime_voice = a.voice
    if a.no_greeting:
        cfg.greeting = False
    if a.port:
        cfg.port = a.port
    if a.host:
        cfg.host = a.host
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("demo_qwen config: %s", json.dumps(cfg.describe(), default=str))
    if cfg.surface == "pet":
        from duplexagent.demo_qwen.desktop import open_pet

        open_pet(cfg, {})
        return
    ssl: dict[str, str] = {}
    if a.https:
        cert_dir = cfg.trace_root.parent / "ssl"
        cert_dir.mkdir(parents=True, exist_ok=True)
        cert, key = cert_dir / "cert.pem", cert_dir / "key.pem"
        if not cert.exists():
            import subprocess

            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "825", "-subj", "/CN=duplexagent-demo-qwen"], check=True, capture_output=True)
        ssl = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, log_level="info", **ssl)


if __name__ == "__main__":
    main()
