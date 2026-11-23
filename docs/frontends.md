# Speech frontends

The harness does not speak. A realtime speech model does. The harness sends it instructions, tools and results, and reads back speech activity, transcripts and tool calls. The adapter between the two is the only code that knows a wire format.

## What a frontend must provide

A frontend is an object with `connect()`, `send(FrontendCommand)`, `events() -> AsyncIterator[FrontendEvent]`, `close()` and a `capabilities` record (`duplexagent/core/capabilities.py`).

Events in: `user_speech_started/stopped`, `user_transcript`, `agent_speech_started/stopped`, `agent_transcript`, `agent_handoff` (a tool call), `agent_handoff_partial`, `agent_response_done`, `session_ready`, `session_error`.

Commands out: `configure` (instructions, tools, session parameters), `handoff_result` (a tool output: the receipt, later the result), `inject_context`, `request_response`, `interrupt`.

`capabilities` says what the model can do (take a tool output long after the call, accept context mid-session, honour a `tool_choice`), and modules adapt to it: on a frontend without a late tool-output slot, Deliver hands a result over as injected context instead.

## Providers

`duplexagent/frontends/providers.py` is one table of the supported realtime speech APIs: endpoint, default model, key, audio rates and capabilities. `DUPLEXAGENT_FRONTEND` selects one for the demo, the front-desk voice, live scenarios and live RSI.

| | Qwen Realtime | OpenAI Realtime | StepFun Realtime | Gemini Live |
|---|---|---|---|---|
| `DUPLEXAGENT_FRONTEND` | `qwen` | `openai` | `stepfun` | `gemini` |
| Default model | `qwen-audio-3.0-realtime-flash` | `gpt-realtime` | `stepaudio-3-realtime-preview` | `gemini-3.8-live` |
| Model / URL / voice | `DUPLEXAGENT_QWEN_MODEL`, `_URL`, `_VOICE` | `DUPLEXAGENT_OPENAI_REALTIME_MODEL`, `_URL`, `_VOICE` | `DUPLEXAGENT_STEPFUN_MODEL`, `_URL`, `_VOICE` | `DUPLEXAGENT_GEMINI_MODEL`, `_URL`, `_VOICE` |
| Key | `DASHSCOPE_API_KEY` | `OPENAI_API_KEY` | `STEPFUN_API_KEY` | `GEMINI_API_KEY` / `GOOGLE_API_KEY` |
| Audio in / out | 16 / 24 kHz | 24 / 24 kHz | 24 / 24 kHz | 16 / 24 kHz |
| Turn detection | `smart_turn` (audio models), `semantic_vad` (omni models) | `server_vad`, `semantic_vad` | `server_vad` | the server's own |
| Result channel | user-role text item | system item or tool output | user-role text item | text |

A key can also be read from `secrets/<name>.key` or the file named by `DUPLEXAGENT_<PROVIDER>_KEY_FILE`. The browser captures at the provider's input rate and plays its output rate, so the demo server does not resample; live runs synthesize the user at 24 kHz and resample to the input rate.

## Realtime adapter

One class, `duplexagent/frontends/realtime.py`, speaks the OpenAI realtime protocol and its dialects:

- **Qwen** (DashScope): bearer token, `model` as a query parameter, `pcm` formats, user-role items for mid-session text.
- **OpenAI**: the GA and beta interfaces below.
- **StepFun**: the beta session shape with `pcm16` at 24 kHz. It takes no per-response `instructions` or `tool_choice`, so an instruction is sent as a user-role item before a `response.create` that carries only `modalities`. `response.cancelled` closes the utterance like a cancelled `response.done`.
- **Gemini Live**: a different protocol (`BidiGenerateContent`), handled by a codec (`frontends/gemini_live.py`) that turns the adapter's outbound events into Gemini messages and Gemini messages back into realtime events. The first `session.update` becomes the `setup` message; later ones are dropped, because setup cannot change mid-session. Tool outputs become `toolResponse`, text and response instructions become `realtimeInput.text`, and there is no response cancel. Gemini reports whole function calls only, so Assist's partial-call form has nothing to complete there.

The StepFun and Gemini wire formats follow the qwen-audio-agent project's provider implementations and each provider's documentation. They are covered by unit tests on both directions of the translation and have not yet been run against the live APIs from this code.

### OpenAI: GA and beta

OpenAI has two interfaces. `DUPLEXAGENT_OPENAI_REALTIME_API` (or the `api` argument) picks one.

| | `ga` (default) | `beta` |
|---|---|---|
| For | `gpt-realtime` and later | the `gpt-4o-realtime-preview` models |
| Header | none | `OpenAI-Beta: realtime=v1` |
| `session.update` | `type: "realtime"`, audio settings nested under `audio.input` / `audio.output`, `output_modalities` | flat: `input_audio_format`, `turn_detection`, `voice`, `modalities` |
| Event names | `response.output_audio.delta`, `response.output_audio_transcript.*` | `response.audio.delta`, `response.audio_transcript.*` |

Inbound events of both are understood whichever is selected. The GA session shape was written from OpenAI's documentation and is covered by unit tests on the translation; it has not been run against the live API from this code. If the server rejects a field, the `session_error` row in the trace names it.

### Behaviour the adapter owns

- A `response.create` is held back while the user is speaking or another response is open, and sent when the line is free. DashScope and StepFun reject it otherwise.
- A tool call reported twice (on `function_call_arguments.done` and again on `response.done`) is one handoff.
- A call whose `.done` event carries no function name takes it from the item that opened the call.
- Genome session parameters (`policy/session.json`: turn detection, voice, the response requests after a receipt and after a result) are whitelisted. A key the dialect does not take is dropped and traced as `session_params_rejected`.
- DashScope is connected with `proxy=None` and without websocket pings; both were measured to break audio sessions.

## Simulator

`duplexagent/frontends/sim.py` is a scripted speech model on a virtual clock, with profiles: `perfect` (always calls the right tool), `noisy` and `text_marker` (miss delegations, talk over tool outputs, mishear). It makes the engine, the modules and the decisions testable in seconds without a key. It does not read Policy text.

## Adding a frontend

Implement the five methods and a `FrontendCapabilities`. `translate(wire_event, t_ms) -> list[FrontendEvent]` in the realtime adapter is the model: a pure function, tested without a socket (`tests/test_frontends.py`). A dialect of the same protocol family is usually a branch in that class; a different protocol is a codec like `gemini_live.GeminiCodec`, plus a row in `providers.py`.
