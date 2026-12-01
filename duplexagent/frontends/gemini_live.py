"""Google Gemini Live (``BidiGenerateContent``) as a wire codec for ``RealtimeFrontend``.

The adapter builds OpenAI-realtime-shaped events; this codec turns them into Gemini Live
messages and turns Gemini Live messages back into realtime events, so the rest of the
adapter (event translation, response queueing, handoffs) is shared with the other dialects.
The wire mapping follows Google Gemini Live's ``BidiGenerateContent`` protocol:

    session.update                -> {"setup": {...}}   (first one only: setup cannot change mid-session)
    input_audio_buffer.append     -> {"realtimeInput": {"audio": {"data", "mimeType": "audio/pcm;rate=16000"}}}
    conversation.item.create      -> {"toolResponse": ...} for a function output, else {"realtimeInput": {"text"}}
    response.create               -> {"realtimeInput": {"text": instructions}}, or nothing
    response.cancel               -> nothing (Gemini Live has no cancel)

    setupComplete                 -> session.updated
    serverContent.modelTurn       -> response.created + response.audio.delta / response.text.delta
    serverContent.inputTranscription  -> input_audio_buffer.speech_started + transcription deltas
    serverContent.outputTranscription -> response.audio_transcript.delta
    serverContent.interrupted     -> response.done (cancelled)
    serverContent.turnComplete    -> response.audio_transcript.done + response.done (completed)
    toolCall.functionCalls        -> response.function_call_arguments.done per call
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4


def _tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decls = []
    for t in tools or []:
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if fn.get("name"):
            decls.append({k: fn[k] for k in ("name", "description", "parameters") if fn.get(k)})
    return [{"functionDeclarations": decls}] if decls else []


def _item_text(item: dict[str, Any]) -> str:
    parts = item.get("content") if isinstance(item.get("content"), list) else []
    return "\n".join(str(p.get("text") or "").strip() for p in parts if isinstance(p, dict) and p.get("text")).strip()


class GeminiCodec:
    def __init__(self, *, model: str, voice: str | None = None, in_rate: int = 16000) -> None:
        self.model = model if model.startswith("models/") else f"models/{model}"
        self.voice = voice
        self.in_rate = in_rate
        self.setup_sent = False
        self._response = ""
        self._user_turn = False
        self._call_names: dict[str, str] = {}

    # adapter -> Gemini ------------------------------------------------------------------
    def encode(self, ev: dict[str, Any]) -> list[dict[str, Any]]:
        typ = ev.get("type")
        if typ == "session.update":
            if self.setup_sent:
                return []
            self.setup_sent = True
            s = ev.get("session") or {}
            setup: dict[str, Any] = {"model": self.model, "generationConfig": {"responseModalities": ["AUDIO"]}, "inputAudioTranscription": {}, "outputAudioTranscription": {}}
            if s.get("instructions"):
                setup["systemInstruction"] = {"parts": [{"text": s["instructions"]}]}
            tools = _tools(s.get("tools") or [])
            if tools:
                setup["tools"] = tools
            voice = s.get("voice") or self.voice
            if voice:
                setup["generationConfig"]["speechConfig"] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
            return [{"setup": setup}]
        if typ == "input_audio_buffer.append":
            return [{"realtimeInput": {"audio": {"data": ev.get("audio", ""), "mimeType": f"audio/pcm;rate={self.in_rate}"}}}]
        if typ == "conversation.item.create":
            item = ev.get("item") or {}
            if item.get("type") == "function_call_output":
                cid = str(item.get("call_id") or "")
                try:
                    out = json.loads(item.get("output") or "")
                except (TypeError, json.JSONDecodeError):
                    out = item.get("output")
                return [{"toolResponse": {"functionResponses": [{"id": cid, "name": self._call_names.get(cid, ""), "response": out if isinstance(out, dict) else {"result": out}}]}}]
            text = _item_text(item)
            return [{"realtimeInput": {"text": text}}] if text else []
        if typ == "response.create":
            text = str((ev.get("response") or {}).get("instructions") or "").strip()
            return [{"realtimeInput": {"text": text}}] if text else []
        return []

    # Gemini -> adapter ------------------------------------------------------------------
    def _open(self, out: list[dict[str, Any]]) -> str:
        if not self._response:
            self._response = f"resp_{uuid4().hex[:12]}"
            out.append({"type": "response.created", "response": {"id": self._response}})
        return self._response

    def _close(self, out: list[dict[str, Any]], status: str) -> None:
        if self._response:
            out.append({"type": "response.done", "response": {"id": self._response, "status": status}})
            self._response = ""

    def _end_user_turn(self, out: list[dict[str, Any]]) -> None:
        if self._user_turn:
            self._user_turn = False
            out.append({"type": "input_audio_buffer.speech_stopped"})
            out.append({"type": "conversation.item.input_audio_transcription.completed"})

    def decode(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if msg.get("error"):
            return [{"type": "error", "error": msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}}]
        if "setupComplete" in msg:
            return [{"type": "session.updated"}]
        sc = msg.get("serverContent") or {}
        if sc:
            heard = (sc.get("inputTranscription") or {}).get("text")
            if heard:
                if not self._user_turn:
                    self._user_turn = True
                    out.append({"type": "input_audio_buffer.speech_started"})
                out.append({"type": "conversation.item.input_audio_transcription.delta", "delta": heard})
            if sc.get("interrupted"):
                self._close(out, "cancelled")
            parts = (sc.get("modelTurn") or {}).get("parts") or []
            said = (sc.get("outputTranscription") or {}).get("text")
            if parts or said:
                self._end_user_turn(out)
                rid = self._open(out)
                for p in parts:
                    if isinstance(p.get("inlineData"), dict) and p["inlineData"].get("data"):
                        out.append({"type": "response.audio.delta", "response_id": rid, "delta": p["inlineData"]["data"]})
                    elif isinstance(p.get("text"), str) and p["text"] and not p.get("thought"):
                        out.append({"type": "response.text.delta", "response_id": rid, "delta": p["text"]})
                if said:
                    out.append({"type": "response.audio_transcript.delta", "response_id": rid, "delta": said})
            if sc.get("turnComplete"):
                if self._response:
                    out.append({"type": "response.audio_transcript.done", "response_id": self._response})
                self._close(out, "completed")
        calls = (msg.get("toolCall") or {}).get("functionCalls") or []
        if calls:
            self._end_user_turn(out)
            rid = self._open(out)
            for c in calls:
                cid = str(c.get("id") or f"call_{uuid4().hex[:8]}")
                self._call_names[cid] = str(c.get("name") or "")
                out.append({"type": "response.function_call_arguments.done", "response_id": rid, "call_id": cid, "name": c.get("name"), "arguments": json.dumps(c.get("args") or {}, ensure_ascii=False)})
            self._close(out, "completed")
        return out
