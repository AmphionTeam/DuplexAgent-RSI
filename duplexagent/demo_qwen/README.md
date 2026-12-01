# Browser demo and desktop companion

The demo behind `./scripts/run.sh` (dashboard on port 8789), `./scripts/run-pet.sh` and
`duplexagent voice` (the front-desk voice, localhost only, port 8792). Setup, keys and ports are
in the repository README; this note describes what the package does on top of the harness.

```
browser / companion mic (PCM16) ─▶ speech API ─▶ HarnessSession (genome qwen_realtime)
browser / companion speaker    ◀──────┘   │                 │
                                          │       worker: text model (OpenAI-compatible, OpenRouter by default)
                                          │               + tools: calculate · get_weather · web_search · get_news
                                          │               + coding agents in numbered windows (DUPLEXAGENT_AGENT)
                          answered in the session, no worker task:
                          get_weather (environment function) · perform (an avatar action)
```

Nothing under `core/`, `harness/`, `frontends/`, `live/`, `rsi/` or `sim/` imports this package.
It shares the adapters and the harness, and owns its config, traces, UI and launcher. The
speech API is any provider in `frontends/providers.py` (`DUPLEXAGENT_FRONTEND`: qwen, openai,
stepfun, gemini); the browser captures and plays at that provider's rates, so the server does not
resample. The session behaviour below was built and tested on Qwen Realtime.

## Genome

The demo runs `duplexagent/genomes/qwen_realtime/` (`DUPLEXAGENT_QDEMO_GENOME` or `--genome`
to change it), the RSI-evolved genome plus a product layer:

- **Bilingual.** The agent answers in the language of the latest user message, typed or spoken;
  skill triggers, intake cues and exemplars exist in Chinese and English.
- **Session parameters** (`policy/session.json`): server VAD turn detection, and the
  instructions attached to the response after a receipt (say a receipt, not the answer) and
  after a result (relay it once, conclusion first, no field names).
- **Conductor**: no narration of its own after receipt or delivery; one nudge when a delivered
  result is met with silence.
- **Assist**: completes a partial call and guards against promises made without a call, inside
  the harness and traced like every other decision.
- **Skills**: calculator, web search, news, and weather with Chinese city names and a `day`
  argument.
- **Front desk**: a persona that hands software work to coding-agent windows, and
  window-aware intake decisions (which window a turn is about, status over several windows).
- **Stage** (`stage/questions.json`): the questions the companion's face and gesture model
  answers (see below).

## Session behaviour

Qwen Realtime has no late-result slot and no context cap (`core/capabilities.py:
QWEN_REALTIME`), so results are delivered as injected context at any time. What the session
code (`session.py`, `frontend.py`) adds:

- **Barge-in.** `input_audio_buffer.speech_started` while a response is open cancels it and
  clears the browser's playback queue, if the user is still speaking 350 ms later (a short blip
  is usually the agent's own echo). The model streams faster than real time, so that queue is
  what has to be flushed. Typing while the agent speaks is a barge-in too, and the page drops a
  finished reply's unplayed tail when the user keeps talking over it (`flush_playback`).
- **Audio pacing.** Model audio is released to the browser in ~40 ms chunks, at most 100 ms
  ahead of the playback clock, so the browser's ring never overflows and a barge-in has little
  to discard.
- **Environment functions.** `get_weather` (`tools.py`) and `perform` (`perform.py`) are
  offered to the speech model itself. The session runs them and returns the result with a
  short speaking instruction; no worker task is opened.
- **Renewal.** DashScope closes a session after about 180 s without a response, and on transport
  errors. `QwenDemoBridge` opens a new session behind the same browser connection, hands the
  harness `Memory` over and injects a recovery text (recent turns, running tasks, the user's
  language). It renews pre-emptively after 165 s of quiet (`idle_renew_s`) when nothing is in
  flight; a `response_idle_timeout` error or a closed socket is the fallback. At most
  `renew_max_attempts` renewals a minute; after that the page shows a fatal error.
  `{"type": "renew"}` on the websocket forces one.
- **Deferred `response.create`.** DashScope refuses a request while the user speaks or a
  response is open; the adapter queues it, merges requests whose items are already in the
  conversation, and drops one a server-started response has already answered. A request on an
  empty conversation is refused too, so the greeting is preceded by a user-role cue, and a
  250 ms ticker flushes the queue while the microphone produces no events.
- **Companion stage.** For the Vivi avatar (dashboard and pet window), a decision model (`DUPLEXAGENT_DECISION_URL` /
  `_MODEL`, set by `run.sh`; export an empty URL to turn it off) picks a face, a gesture clip and
  a reaction from closed lists (`stage.py`), paced and dropped on barge-in.

Errors shown in the page, the logs and the traces have keys masked (`DemoQwenConfig.redact`);
`/api/health` reports only whether each key is present. A missing speech key is reported with
the environment variable and `secrets/` file to set.

Traces: `runs/demo_qwen/traces/<session>.jsonl` (the front-desk voice:
`~/.duplexagent/dsh-voice/traces/`), one file per speech session; a renewal starts a new file.

## Layout

```
demo_qwen/
  config.py     DemoQwenConfig: paths, keys, ports, models, renewal limits (env overrides listed at the top)
  frontend.py   QwenDemoFrontend (RealtimeFrontend, any dialect): wire tap, barge-in, flush ticker
  session.py    QwenDemoSession (one speech session), QwenDemoBridge (renewal, memory carry-over)
  tools.py      QwenDemoTools (the executor with a bilingual get_weather); DEMO_ENV_TOOLS for the speech model
  env_tools.py  the shared tool executor: calculate, get_weather, web_search, get_news (Bocha search)
  perform.py    the closed list of avatar actions behind the perform tool
  stage.py      the companion's faces, gestures and reactions
  server.py     FastAPI: / · /pet · /static · /api/config · /api/health · /api/genome · /ws
  desktop.py    the macOS floating window (pet_shell/ Swift app, pet_view/ scene)
  static/       dashboard and pet pages, audio worklet, trace UI, the Vivi VRM and motion clips
```
