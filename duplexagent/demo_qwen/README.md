# Browser demo and desktop companion

The demo behind `./scripts/run.sh`, `./scripts/run-pet.sh` and `duplexagent voice`. Setup, keys
and ports are in the repository README; this note describes what the package does on top of
the harness.

```
browser / companion mic (PCM16) ─▶ speech API ─▶ HarnessSession (genome qwen-realtime-v1)
browser / companion speaker    ◀──────┘                     │
                              text model (OpenRouter) + tools: calculator · weather · search · news
                              coding agents in numbered windows
```

Nothing under `core/`, `harness/`, `frontends/`, `live/`, `rsi/` or `sim/` imports this package.
It shares the adapters and the harness, and owns its config, traces, UI and launcher. The
speech API is any provider in `frontends/providers.py` (`DUPLEXAGENT_FRONTEND`); the session
behaviour below was built and measured on Qwen Realtime.

## Genome

The demo runs `duplexagent/genomes/qwen_realtime/`, the RSI-evolved genome plus a product layer:

- **Bilingual.** The agent answers in the language of the latest user message, typed or spoken;
  skill triggers, intake cues and exemplars exist in Chinese and English.
- **Session parameters** (`policy/session.json`): `smart_turn` turn detection, and the
  instructions attached to the response after a receipt (say a receipt, not the answer) and
  after a result (narrate it, conclusion first, no field names).
- **Conductor**: no narration of its own after receipt or delivery; one nudge when a delivered
  result is met with silence.
- **Assist**: completes a partial call and guards against promises made without a call, inside
  the harness and traced like every other decision.
- **Skills**: news, and weather with Chinese city names and a `day` argument.
- **Front desk**: a persona that hands software work to coding-agent windows, and
  window-aware intake decisions (which window a turn is about, status over several windows).

## Session behaviour

Qwen Realtime has no late-result slot and no context cap (`core/capabilities.py:
QWEN_REALTIME`), so results are delivered as injected context at any time. What the session
code (`session.py`, `frontend.py`) adds:

- **Barge-in.** `input_audio_buffer.speech_started` while a response is open cancels it and
  clears the browser's playback queue; the model streams faster than real time, so that queue
  is what has to be flushed. Typing while the agent speaks is a barge-in too.
- **Renewal.** DashScope closes a session after about 180 s without a response, and on transport
  errors. `QwenDemoBridge` opens a new session behind the same browser connection, hands the
  harness `Memory` over and injects a recovery text (recent turns, running tasks, the user's
  language). It renews pre-emptively after 165 s of quiet (`idle_renew_s`) when nothing is in
  flight; the error path is the fallback. `{"type": "renew"}` on the websocket forces one.
- **Deferred `response.create`.** DashScope refuses a request while the user speaks or a
  response is open; the adapter queues it, merges requests whose items are already in the
  conversation, and drops one a server-started response has already answered. A request on an
  empty conversation is refused too, so the greeting is preceded by a user-role cue, and a
  250 ms ticker flushes the queue while the microphone produces no events.

Traces: `runs/demo_qwen/traces/<session>.jsonl` (the front-desk voice:
`~/.duplexagent/dsh-voice/traces/`), one file per speech session; a renewal starts a new file.

## Layout

```
demo_qwen/
  config.py    DemoQwenConfig: paths, keys, ports, models, renewal limits
  frontend.py  QwenDemoFrontend (RealtimeFrontend, any dialect): wire tap, barge-in, flush ticker
  session.py   QwenDemoSession (one DashScope session), QwenDemoBridge (renewal, memory carry-over)
  stage.py     the companion's expressions and gestures
  tools.py     environment tools: bilingual weather (env_tools.py: calculator, search, news)
  server.py    FastAPI: / · /static · /api/config · /api/health · /api/genome · /ws
  desktop.py   the macOS floating window (pet_shell/, pet_view/)
  static/      page, audio worklet, trace UI, the Vivi VRM and motion clips
```
