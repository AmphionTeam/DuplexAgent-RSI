# macOS

## Dashboard

`./scripts/run.sh`, then <http://127.0.0.1:8789>. The page captures the microphone at the rate reported by `/api/config` (16 kHz for Qwen and Gemini, 24 kHz for OpenAI and StepFun) and plays 24 kHz PCM.

DashScope sends audio faster than realtime and in uneven bursts. The server releases it to the browser at about 40 ms per packet, at most 100 ms ahead, so the playback ring does not overflow and drop the middle of a sentence. That pacing is in `duplexagent/demo_qwen/session.py` (`_pump_audio`). Restart the server after changing it.

## Floating window

`./scripts/run-pet.sh` compiles a small Swift window on first launch (`duplexagent/demo_qwen/pet_shell/`) and opens Vivi. Dragging her moves the window. The next launch keeps the position. Closing the window stops the process.

The dashboard and the window are separate websockets. A conversation in one is not the conversation in the other.

## Proxy

OpenRouter is sometimes only reachable through a local HTTP proxy. DashScope should not use that proxy: the extra buffer makes the voice stutter.

If `DUPLEXAGENT_PROXY` is set, or if something is already listening on `127.0.0.1:7897`, `run-pet.sh` exports `http_proxy` / `https_proxy` and puts `aliyuncs.com` on `NO_PROXY`. Leave the variable unset when OpenRouter is reachable directly. Do not set `ALL_PROXY` to a SOCKS URL for this process.
