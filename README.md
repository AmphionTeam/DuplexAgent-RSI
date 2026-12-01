# DuplexAgent

[Paper](https://arxiv.org/abs/2610.11299) · [Demo](https://amphionteam.github.io/DuplexAgent-RSI-Demo/) · [Harness](docs/harness.md) · [Frontends](docs/frontends.md) · [Backends](docs/backends.md) · [RSI](docs/rsi.md)

[![arXiv](https://img.shields.io/badge/arXiv-2610.11299-b31b1b)](https://arxiv.org/abs/2610.11299)
[![Demo](https://img.shields.io/badge/Demo-page-2563eb?logo=googlechrome&logoColor=white)](https://amphionteam.github.io/DuplexAgent-RSI-Demo/)
[![CI](https://github.com/AmphionTeam/DuplexAgent-RSI/actions/workflows/ci.yml/badge.svg)](https://github.com/AmphionTeam/DuplexAgent-RSI/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.11-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache%202.0-16a34a?logo=apache&logoColor=white)](LICENSE)

A full-duplex voice agent. A realtime speech model stays on the live channel and keeps talking and listening; search, reasoning and coding run in the background on a text model and on coding agents such as DeepSeek Harness, Cursor CLI or Codex. The harness between them is a small set of files you can read, trace and edit, and a self-improvement loop (RSI) edits it against its own traces.

## Demo

https://github.com/user-attachments/assets/7f26e700-f18b-48e8-a5e3-b5e3e17d133e

A session in DeepSeek Harness. The companion stays on the microphone, a spoken task opens as a conversation, and the result is spoken back.

The design follows the technical report [DuplexAgent-RSI](https://arxiv.org/abs/2610.11299); this repository develops it further, with [JEV](https://openrouter.ai) as the decision model.

| Speech frontend | Harness | Backend |
|---|---|---|
| Qwen Realtime, OpenAI Realtime, StepFun Realtime, Gemini Live | Policy, Intake, Hold, Worker, Deliver, Memory | a text model on any OpenAI-compatible provider |
| events in, commands out | decisions (JEV and declared fallbacks); task ledger, guard, trace | coding agents in numbered windows (DeepSeek Harness, Cursor, Codex, Claude Code, ...) |

- **Frontends.** Realtime speech APIs from Qwen (DashScope), OpenAI, StepFun and Google Gemini Live through one adapter, plus a simulator for tests. Chinese and English.
- **Backends.** A text model from a provider registry, and any number of coding agents. Each agent conversation is a numbered **window** the user talks to by voice: "build a snake game", "in window 2, add a high score", "how are those two doing?", "stop the 2048 one".
- **Decisions.** Every judgment a module makes (is this a cancellation or a correction, which window, model or agent) is a typed question to JEV, declared in the genome with its state, prompt, criteria, examples, gate and fallback.
- **Trace.** Every event, command, decision and ledger transition of a session in one ordered file. `duplexagent trace` follows a task from the user's words to the delivery.
- **RSI.** A loop that proposes edits to the genome and keeps one only if it wins on paired runs.

## Contents

- [Demo](#demo)
- [Ways to run it](#ways-to-run-it)
- [Getting started](#getting-started): install, API keys, speech frontend, coding agents, first run
- [Voice collaboration in DeepSeek Harness](#voice-collaboration-in-deepseek-harness)
- [Talking to agent windows](#talking-to-agent-windows)
- [Offline: simulator and RSI](#offline-simulator-and-rsi)
- [Architecture](#architecture): harness, decisions, trace, RSI, layout
- [Troubleshooting](#troubleshooting) · [Status](#status) · [Citation](#citation) · [License](#license)

## Ways to run it

| | Command | What you get | Needs |
|---|---|---|---|
| Browser demo | `./scripts/run.sh` | the research demo at <http://127.0.0.1:8789>, with a live trace view | DashScope + OpenRouter keys |
| Front-desk voice | `duplexagent voice` | a desktop companion (macOS) or browser page that hands software work to coding-agent windows | the same keys, and one coding agent |
| DeepSeek Harness plugin | `./scripts/install-dsh-plugin.sh` | the front-desk voice inside DSH; every task is a DSH conversation you can watch | DSH desktop, the same keys |
| Offline | `duplexagent sim`, `duplexagent rsi` | simulated conversations, scoring, RSI rounds | nothing |

## Getting started

### 1. Install

Python 3.11 or newer (CI runs 3.11 and 3.12). On macOS leave the system `/usr/bin/python3` (3.9) alone and use a separate interpreter, e.g. from [python.org](https://www.python.org/downloads/), Homebrew or `uv python install 3.12`.

```bash
git clone https://github.com/AmphionTeam/DuplexAgent-RSI.git
cd DuplexAgent-RSI
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[demo,dev]'
duplexagent doctor          # what is configured and what is missing; never prints a key
```

The browser microphone works on `http://127.0.0.1` without HTTPS.

### 2. Get the API keys

Two accounts are enough for the default setup.

| Key | What it is used for | Where to get it | Required |
|---|---|---|---|
| `DASHSCOPE_API_KEY` | Qwen Realtime, the speech model | Alibaba Cloud Model Studio: [China console](https://bailian.console.aliyun.com/?tab=api#/api-key) or [international console](https://modelstudio.console.alibabacloud.com/) → API Key | yes, for the Qwen frontend |
| `OPENROUTER_API_KEY` | the text model (`deepseek/deepseek-v4.1-flash`), JEV decisions (`typesafe/jev-1.14`) and the simulated user's speech | [openrouter.ai/keys](https://openrouter.ai/keys); add a few dollars of credit | yes |
| `OPENAI_API_KEY` | OpenAI Realtime instead of Qwen | [platform.openai.com/api-keys](https://platform.openai.com/api-keys) | only for `DUPLEXAGENT_FRONTEND=openai` |
| `STEPFUN_API_KEY` | StepFun Realtime instead of Qwen | [platform.stepfun.com](https://platform.stepfun.com/) | only for `DUPLEXAGENT_FRONTEND=stepfun` |
| `GEMINI_API_KEY` | Gemini Live instead of Qwen | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | only for `DUPLEXAGENT_FRONTEND=gemini` |
| `DEEPSEEK_API_KEY` | the headless DeepSeek Harness CLI (`dsh`) | [platform.deepseek.com/api_keys](https://platform.deepseek.com/api_keys) | only for `DUPLEXAGENT_AGENT=dsh` |
| `BOCHA_API_KEY` | web search and news in the demo | [open.bochaai.com](https://open.bochaai.com) | optional |
| `ELEVENLABS_API_KEY` | native Mandarin voices for the simulated user in live tests | [elevenlabs.io](https://elevenlabs.io/app/settings/api-keys) | optional |

A key from the international Model Studio console also needs the international endpoint:

```bash
DUPLEXAGENT_QWEN_URL=wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime
```

Put the keys in `.env`:

```bash
cp .env.example .env
# DASHSCOPE_API_KEY=...
# OPENROUTER_API_KEY=...
```

or, if you prefer files, in `secrets/dashscope.key`, `secrets/openrouter.key`, `secrets/bocha.key`, `secrets/openai.key`, `secrets/stepfun.key`, `secrets/gemini.key` (one key per file), or anywhere else with `DUPLEXAGENT_QWEN_KEY_FILE` / `DUPLEXAGENT_KEY_FILE` pointing at them. `.env` and `secrets/` are git-ignored. `.env.example` lists every setting.

OpenRouter restricts access from some regions. Where that applies, set an HTTP proxy for outbound traffic except DashScope, DeepSeek, and localhost, which are always reached directly. If `DUPLEXAGENT_PROXY` is unset and a local HTTP proxy is listening on `127.0.0.1:7897`, it is detected and used automatically (set `DUPLEXAGENT_PROXY=off` to disable).

```bash
DUPLEXAGENT_PROXY=http://127.0.0.1:7897
```

### 3. Choose the speech frontend

| Speech API | `DUPLEXAGENT_FRONTEND` | Default model | Key | Audio in / out |
|---|---|---|---|---|
| Qwen Realtime (DashScope) | `qwen` (default) | `qwen-audio-3.0-realtime-flash` | `DASHSCOPE_API_KEY` | 16 / 24 kHz |
| OpenAI Realtime | `openai` | `gpt-realtime` | `OPENAI_API_KEY` | 24 / 24 kHz |
| StepFun Realtime | `stepfun` | `stepaudio-3-realtime-preview` | `STEPFUN_API_KEY` | 24 / 24 kHz |
| Google Gemini Live | `gemini` | `gemini-3.8-live` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | 16 / 24 kHz |

Each provider's endpoint, model and voice can be overridden (`DUPLEXAGENT_<PROVIDER>_MODEL`, `_URL`, `_VOICE`; for OpenAI `DUPLEXAGENT_OPENAI_REALTIME_MODEL` and `DUPLEXAGENT_OPENAI_REALTIME_API=beta` for the preview interface); the table lives in `duplexagent/frontends/providers.py`. `./scripts/run.sh --frontend gemini` or `DUPLEXAGENT_FRONTEND=gemini` switches the demo. The text model can come from another provider too (OpenAI, DashScope, DeepSeek, Anthropic, Gemini, Moonshot, xAI, SiliconFlow, Ollama, vLLM, or any OpenAI-compatible URL):

```bash
DUPLEXAGENT_BACKEND_PROVIDER=deepseek      # reads DEEPSEEK_API_KEY
DUPLEXAGENT_BACKEND_MODEL=deepseek-chat
```

Details: [docs/frontends.md](docs/frontends.md), [docs/backends.md](docs/backends.md).

### 4. Connect a coding agent

Software requests ("write a snake game", "fix the failing test in my project") go to a coding agent. Install at least one and log in with its own command; DuplexAgent starts it headless and never sees its credentials.

| Agent | `DUPLEXAGENT_AGENT` | Install | Log in |
|---|---|---|---|
| DeepSeek Harness desktop | `dsh-app` | the DSH app, plus [its plugin](#voice-collaboration-in-deepseek-harness) | in the app |
| DeepSeek Harness CLI | `dsh` | ships with the DSH app (`/Applications/DeepSeek Harness.app/…/bin/dsh` is found automatically) | `DEEPSEEK_API_KEY` |
| Cursor CLI | `cursor` | `curl https://cursor.com/install -fsS \| bash` | `cursor-agent login` |
| Codex | `codex` | `npm i -g @openai/codex` | `codex login` |
| Claude Code | `claude` | `npm i -g @anthropic-ai/claude-code` | run `claude` once |
| Qwen Code | `qwen` | `npm i -g @qwen-code/qwen-code` | run `qwen` once |
| Gemini CLI | `gemini` | `npm i -g @google/gemini-cli` | run `gemini` once |
| opencode | `opencode` | `npm i -g opencode-ai` | `opencode auth login` |
| anything else | `custom` | `DUPLEXAGENT_AGENT_CMD='mytool --json {prompt}'` | |

```bash
DUPLEXAGENT_AGENT=cursor                  # the default agent; auto = the first one installed
DUPLEXAGENT_AGENTS=cursor,codex           # optional: which installed agents can be named by voice
DUPLEXAGENT_AGENT_ACCESS=workspace        # read-only | workspace (default) | full
DUPLEXAGENT_AGENT_MODEL_CURSOR=...        # optional model per agent
```

`workspace` maps to each agent's own sandbox or permission flag (for Cursor, `--force`, which writes files without asking); `full` removes the agent's guard rails and belongs in a container. New windows work in `runs/workspaces/<task>/` unless you attach a project. Check the setup with:

```bash
duplexagent agents list                   # installed agents and their windows
duplexagent agents run "print hello world in python" --agent cursor --window new
duplexagent agents discover               # your own DSH / Cursor sessions; `attach` makes one addressable by voice
```

With no agent installed, software requests are answered by the text model, which says plainly that it cannot build anything here.

### 5. Run

The front-desk voice, with your agents:

```bash
duplexagent voice                         # macOS: a floating companion; click it to talk
duplexagent voice --surface ui            # any OS: http://127.0.0.1:8792
curl -s http://127.0.0.1:8792/api/health  # frontend.ok, backend_key and agents should be set
```

The browser research demo, with the live trace and genome drawer:

```bash
./scripts/run.sh                          # http://127.0.0.1:8789, press Start
./scripts/run-pet.sh                      # macOS: the same session in a borderless window
```

In `/api/health`, `frontend.ok` is a real round trip to the speech model and `backend_key` the text-model key; `bocha_key` is false until a Bocha key is set, and then only web search and news are affected.

## Voice collaboration in DeepSeek Harness

The plugin `@local/duplexagent-dsh-voice` (`integrations/dsh-voice`) embeds the front-desk voice inside the DeepSeek Harness (DSH) desktop app. DSH starts it alongside the app: saying "build a snake game" opens a new DSH conversation you can watch live, saying "in the 2048 window, add a high score" continues that session, a correction while it works steers into the running Turn, and "stop that" cancels the Turn while keeping the conversation. Both English and Chinese are supported, and results are read back once per window. A recording of this workflow is in the [demo](#demo) above.

**Requirements.** macOS, the [DeepSeek Harness desktop app](https://www.deepseek.com/en/harness/) opened at least once (so `~/.dsh/profiles/desktop` exists), this repository with its `.venv` (step 1), a DashScope and an OpenRouter key (step 2).

**Install.**

```bash
./scripts/install-dsh-plugin.sh           # or --profile DIR for another DSH profile
```

The script adds the plugin to the profile's `package.json` (dependency and bundle list), links it into the profile's `node_modules`, keeps a `package.json.bak`, and writes a settings template to `~/.duplexagent/dsh-voice.env` when there is none. It never writes a key. Fill in the template:

```bash
# ~/.duplexagent/dsh-voice.env
DASHSCOPE_API_KEY=...                     # or DUPLEXAGENT_QWEN_KEY_FILE=/path/to/dashscope.key
OPENROUTER_API_KEY=...                    # or DUPLEXAGENT_KEY_FILE=/path/to/openrouter.key
# DUPLEX_DSH_CWD=/path/to/project         # where new DSH conversations open
# DUPLEXAGENT_PROXY=http://127.0.0.1:7897 # optional HTTP proxy if OpenRouter is region-restricted (127.0.0.1:7897 is auto-detected if open)
```

Restart DSH. The companion appears; click it and talk. DSH asks for tool permissions in its own window as usual, and a Turn waiting for approval keeps the voice waiting too.

**Check.**

```bash
curl -s http://127.0.0.1:8791/health      # the plugin bridge: voice process, its last log lines, DSH events seen
curl -s http://127.0.0.1:8792/api/health  # the voice itself
ls ~/.duplexagent/dsh-voice/traces        # one trace per session: duplexagent trace <file>
```

**Update and remove.** The plugin is a link to this checkout: `git pull` and restart DSH to update. `./scripts/install-dsh-plugin.sh --uninstall` removes it from the profile.

**How it works.** Only code running inside the DSH host can create, prompt and cancel a Session, so the plugin (`index.js`) serves those operations on a token-protected bridge at `127.0.0.1:8791` and starts the voice process (`duplexagent voice`) with the bridge address and token. The voice's agent is then `dsh-app` (`duplexagent/backends/agents/dsh_app.py`); everything else (decisions, windows, ledger, trace) is the same harness as above. Its persona and rules are in the `qwen_realtime` genome and name no particular agent. Ports: `DUPLEX_DSH_BRIDGE_PORT` (8791) and `DUPLEXAGENT_QDEMO_PORT` (8792); `DUPLEX_DSH_PET_AUTOSTART=0` keeps the voice from starting with DSH.

## Talking to agent windows

Each coding-agent conversation is tracked as a numbered **window** with a topic derived from the request, e.g. `"window 2 (2048 game)"` (both English and Chinese utterances are supported). Status replies include every window so you can check or manage several tasks at once.

| You say | What happens |
|---|---|
| "Build a snake game." | Opens a new window, or continues the last one if the request extends it |
| "Open a new window and build 2048." | Opens a second window in parallel |
| "In the 2048 window, add a high score." / "In window 2, ..." | Continues that window; if it is still running, the change joins the active task |
| "How are those two doing?" / "Is everything on track?" | One concise reply covering each window; newly finished results are reported once |
| "Stop the 2048 one." / "Stop window 1." | Cancels that task while preserving the window for later continuation |
| "Which windows do I have?" | Summarizes each window: number, topic, and current or last status |
| "Ask Cursor to write..." | Opens a new window on the named coding agent |

The mechanics (resume, steer, retries, cancel, access) are in [docs/backends.md](docs/backends.md).

## Offline: simulator and RSI

No key and no network needed:

```bash
duplexagent sim --out runs/sim              # 277 simulated conversations, scored, with traces
duplexagent trace runs/sim/perfect/traces   # read one
duplexagent rsi init  --archive runs/rsi/sim
duplexagent rsi round --archive runs/rsi/sim --rounds 3
pytest                                       # the offline suite, about ten seconds
```

## Architecture

### Harness

Six modules coordinate the speech model and the backend; Assist and Conductor are add-ons. Behaviour lives in a **genome**: a directory of data files per module, optional code overrides, and a manifest.

| Module | What it decides | Files |
|---|---|---|
| Policy | What the speech model is told | `policy/instructions.md`, `policy/tools.json`, `policy/session.json` |
| Intake | New task, refine, replace, cancel, status; which task or window | `intake/decisions.json` |
| Hold | Receipt, progress and status replies while work is in flight | `hold/config.json` |
| Worker | Skill, route (model or agent), which window, what the backend sees | `worker/decisions.json`, `worker/instructions.md`, `worker/agent.md` |
| Deliver | When a result may be spoken | `deliver/config.json` |
| Memory | What the session remembers | `memory/config.json` |

Two genomes ship:

| Genome | `--genome` | What it is |
|---|---|---|
| `duplexagent/genomes/basic/` | `basic` (default) | Data files only, no code overrides, tuned to no frontend. The most adaptable starting point, and where a new RSI archive starts for any speech model. |
| `duplexagent/genomes/qwen_realtime/` | `qwen` | Adapted to Qwen Realtime: bilingual front-desk persona, software work routed to coding-agent windows, code surfaces refined by RSI against the live model, and Stage (the companion's face and gestures). The demo and the front-desk voice run it. |

More: [docs/harness.md](docs/harness.md).

### Decisions

A module asks JEV a typed question instead of scanning keywords. The question is data:

```json
"control": {
  "state": "Running work:\n{running}\n\nUser just said:\n{user}",
  "instructions": "What does this turn do to the work that is already running?",
  "criteria": {"cancel": "Stops the running work and asks for nothing else.", "refine": "..."},
  "examples": [{"state": "scrap that", "answer": "cancel"}],
  "min_confidence": 0.4,
  "fallback": {"rules": [{"answer": "cancel", "regex": ["^(stop|cancel)\\b"], "max_words": 8}], "default": null}
}
```

Each ask writes one trace row: the state that was sent, what the model said, whether it passed the gate, and what decided instead if it did not. The fallback is in the same file, so there is no second, hidden behaviour. `duplexagent decisions` lists them. More: [docs/decisions.md](docs/decisions.md).

### Trace

A session writes one JSONL file (the demo: `runs/demo_qwen/traces/`; the front-desk voice: `~/.duplexagent/dsh-voice/traces/`).

```bash
duplexagent trace runs/demo_qwen/traces              # tasks, decisions, rows worth a look, per module
duplexagent trace <file> --task 2a45                 # one task, from the user's words to the delivery
duplexagent trace <file> --decisions
```

More: [docs/trace.md](docs/trace.md).

### RSI

The loop observes a genome on a pool of conversations, diagnoses the failures, lets a Harness Editor propose a patch, and keeps the patch only if it wins on paired runs of a development pool and does not lose on a sealed one. Every attempt, kept or not, stays in the archive with its diff. With a decision model in the harness, the usual edit is to what that model is asked.

```bash
duplexagent rsi round --archive runs/rsi/sim                                  # offline: simulator, heuristic editor
duplexagent rsi round --archive runs/rsi/jev --decider replay --editor llm    # real JEV answers, recorded
python scripts/rsi.py --editor codex                                          # live speech frontend, real backend
```

The offline level proves the mechanism; whether a wording is better for JEV, or a genome better for a real speech model, needs the other two. For one trace you already have:

```bash
python -m duplexagent.improve
python -m duplexagent.improve apply runs/improve/<timestamp>/patch.json
DUPLEXAGENT_QDEMO_GENOME=runs/improve/<timestamp>/genome ./scripts/run.sh
```

More: [docs/rsi.md](docs/rsi.md).

### Layout

```
duplexagent/
  core/               engine: session, task ledger, trace, clock, capabilities
  harness/            the modules and the genome loader
  decisions/          decision specs, engine, transports (JEV, replay, lexical), structured edits
  genomes/            basic and qwen_realtime
  frontends/          provider table, realtime adapter (Qwen, OpenAI, StepFun, Gemini Live), simulator
  backends/           provider registry, OpenAI-compatible worker, coding agents and windows, routing
  integrations/       the front-desk voice entry point
  sim/                scenarios, simulator, scorer
  rsi/                observe, diagnose, Harness Editor, patch checker, gates, archive
  live/               live scenarios against the real frontend and agents
  demo_qwen/          browser demo and desktop companion: server, page, tools
  tracing.py          trace reader
  cli.py              the `duplexagent` command
  improve.py          one trace -> coding-agent request -> patch
integrations/dsh-voice/  the DeepSeek Harness plugin (Node, no dependencies)
docs/                 harness, decisions, backends, frontends, trace, rsi
tests/                offline suite
scripts/              run.sh, run-pet.sh, install-dsh-plugin.sh, rsi.py
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `frontend.ok` is false | missing or wrong key for the selected provider; for DashScope, an international key without `DUPLEXAGENT_QWEN_URL` set to the intl endpoint |
| decisions all say `fallback` in the trace | JEV unreachable: no OpenRouter key, or a region block (set `DUPLEXAGENT_PROXY`) |
| a coding task fails with `agent_not_installed` | the agent is not on `PATH`; `duplexagent doctor` shows what was found, `DUPLEXAGENT_AGENT_BIN` points at it |
| a coding task fails with `dsh_app_not_running` | `DUPLEXAGENT_AGENT=dsh-app` without DSH and its plugin running |
| no microphone in the browser | open the page on `127.0.0.1`, not a LAN address, and allow the microphone |
| the voice does not start inside DSH | `curl 127.0.0.1:8791/health` shows its log lines; usually `.venv` is missing or a port is taken |

## Status

Tested offline (`pytest`, CI): the engine, decisions, windows, backends against a fake agent CLI, the realtime adapter's translation, the trace reader, the CLI and RSI rounds. Run live by voice through Qwen Realtime: the text model on OpenRouter, DeepSeek Harness (CLI and desktop plugin) and Cursor CLI. Not yet run against the real programs or services: the StepFun and Gemini Live adapters (their wire format follows each provider's documentation and is covered by unit tests), the OpenAI GA session shape, the other agent CLI profiles, and text-model providers other than OpenRouter. [docs/backends.md](docs/backends.md) and [docs/frontends.md](docs/frontends.md) say which parts those are; expect to adjust a flag the first time you use one of them.

## Citation

If you use this in research, please cite the technical report. `CITATION.cff` has the same record.

```bibtex
@article{shen2026duplexagent,
  title   = {DuplexAgent-RSI: Recursive Harness Improvement for Full-Duplex Voice Agent Collaboration},
  author  = {Shen, Yingda and Wang, Yuxiang and Feng, Kunyu and Ni, Qinke and Li, Jiaqi and Hsu, Minghao and Zhang, Junan and Chen, Dekun and Bian, Yutong and Wu, Zhizheng},
  journal = {arXiv preprint arXiv:2610.11299},
  year    = {2026},
  url     = {https://arxiv.org/abs/2610.11299}
}
```

## License

Code is [Apache-2.0](LICENSE). Vivi's VRM and the open-annie clips are CC0-1.0; HeadAudio is MIT; those licenses sit next to the assets. JEV and the speech models are called over the network and are not in this repository.
