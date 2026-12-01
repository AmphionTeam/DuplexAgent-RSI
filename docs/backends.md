# Backends

The default backend is one text model plus one coding agent. The Worker module decides which of the two a task goes to (`worker.route`); the backend runs it.

```
            worker.route = llm      OpenAICompatBackend   any OpenAI-compatible chat endpoint
task  ──►   RoutedBackend  ──┤
            worker.route = agent    AgentBackend          a coding agent CLI in a per-task workspace
```

```python
from duplexagent.backends import default_backend
backend = default_backend(run_dir="runs/session-1")   # reads the environment
```

`duplexagent doctor` prints what the environment resolves to, without printing a key.

## Text model

`DUPLEXAGENT_BACKEND_PROVIDER` names a provider; each has a base URL and the environment variable its key is read from. `DUPLEXAGENT_BACKEND_MODEL` names the model. An empty model means the genome's `worker/config.json` decides, and failing that the provider's default.

| provider | base URL | key |
|---|---|---|
| `openrouter` (default) | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| `openai` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `dashscope`, `dashscope-intl` | DashScope compatible mode | `DASHSCOPE_API_KEY` |
| `deepseek` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |
| `anthropic` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` |
| `moonshot`, `xai`, `siliconflow` | the vendor's endpoint | the vendor's variable |
| `ollama` | `http://127.0.0.1:11434/v1` | none |
| `vllm` | `http://127.0.0.1:8000/v1` | none |
| `custom` | `DUPLEXAGENT_BACKEND_BASE_URL` | `DUPLEXAGENT_BACKEND_API_KEY`, optional |

`DUPLEXAGENT_BACKEND_BASE_URL` and `DUPLEXAGENT_BACKEND_API_KEY` override any provider. Setting only a base URL selects `custom`. Only OpenRouter was used during development; the other rows are the vendors' published OpenAI-compatible endpoints and have not been called from this code.

## Coding agent

`DUPLEXAGENT_AGENT` picks the default agent: `codex`, `claude`, `dsh` (DeepSeek Harness), `cursor`, `qwen`, `gemini`, `opencode`, `custom`, `auto` (default: the first of those installed), or `off`. Every other installed agent is loaded too, so the user can name one by voice ("let cursor write…"); `DUPLEXAGENT_AGENTS=dsh,cursor` limits the set. An agent not on `PATH` is also looked for where its app installs it (`~/.local/bin/cursor-agent`, `/Applications/DeepSeek Harness.app/…/bin/dsh`).

| variable | meaning |
|---|---|
| `DUPLEXAGENT_AGENT_MODEL` | model id handed to the default agent |
| `DUPLEXAGENT_AGENT_MODEL_<NAME>` | model id for one agent, e.g. `DUPLEXAGENT_AGENT_MODEL_CURSOR=grok-4.7-medium-fast` |
| `DUPLEXAGENT_AGENT_WINDOWS` | the window registry (default `~/.duplexagent/agent_windows.json`) |
| `DUPLEXAGENT_AGENT_ACCESS` | `read-only`, `workspace` (default), or `full` |
| `DUPLEXAGENT_AGENT_BIN` | path to the program when it is not on `PATH` |
| `DUPLEXAGENT_AGENT_ARGS` | extra arguments, shell-quoted |
| `DUPLEXAGENT_AGENT_CMD` | a whole command line for a tool that has no profile; `{prompt}` marks where the task goes |

### DeepSeek Harness desktop (`dsh-app`)

With the DSH plugin installed (`integrations/dsh-voice`, see the README), the agent is the DeepSeek Harness desktop app itself rather than its headless CLI. Each window is a DSH conversation the user can watch; a correction while it runs joins the running Turn (a real steer, not a restart); a cancel stops the Turn and keeps the conversation. Only code inside the DSH host can drive a Session, so the plugin serves a token-protected bridge on `127.0.0.1:8791` and `duplexagent/backends/agents/dsh_app.py` talks to it. Tool permissions are asked and granted in the DSH window, with the app's own settings. `DUPLEXAGENT_AGENT=dsh-app` selects it; `duplexagent voice` selects it by itself when the plugin is running.

### Windows: the agent conversations voice talks to

A window is one agent session and its workspace, numbered and named, kept in the registry across runs. It is what the user addresses by voice:

| the user says | what happens |
|---|---|
| "build a snake game" | a new window (or the window used last, when `worker.window` says the request continues it) |
| "in window 1, make it green" / "in the snake window, add a score" | that window's session is resumed with the instruction |
| the same while window 1 is still working | the instruction joins the running task as a refine: the step is stopped (or steered in `dsh-app`) and the session continues with both instructions |
| "stop window 1" | that window's task is cancelled |
| "what is window 1 doing?" / "which coding windows do I have?" | `task_status` with `window` / `list_windows` |
| "open a new window for ..." / "ask cursor to write..." | a new window, on the named agent |

`duplexagent agents list | discover | attach | rename | close | run` manages windows from the shell; `discover` finds the user's own dsh and Cursor sessions, and `attach` makes one addressable by voice.

### What an agent run is

- **Workspace.** Each new window gets `runs/workspaces/<task_id>/` (or the attached directory). A refine or a continued window runs in the same directory.
- **Retry.** A run that fails on a network error before its first step (`ETIMEDOUT`, `[unavailable]`, 429/5xx) is run once more.
- **Session.** When the CLI reports a session id, the refine resumes it. A CLI that refuses the resume is run again as a fresh session in the same workspace, and the trace says so (`resume_fallback`).
- **Events.** The CLI's JSON stream is normalised to `session`, `message`, `tool`, `result`, `error`, `usage` and written as `worker` / `event` rows. Tool events become progress notes ("editing snake.py") that Hold may have the speech model say, at most one every few seconds. The raw stream is kept as `<log_dir>/<task>.v<version>.jsonl`.
- **Result.** The agent is asked to end with one line `SPOKEN: …`. That line is what the user hears; the files it changed are listed in the trace.
- **Failure.** A non-zero exit, a timeout, or empty output is a failed task with the reason. Text the agent wrote before failing is kept in the trace and is never spoken as the result.
- **Cancel.** The process group is terminated, then killed.
- **Steer.** A headless CLI cannot take a correction mid-run. `steer` declines, and the engine cancels and resumes instead.

### Access

`DUPLEXAGENT_AGENT_ACCESS` is passed to the agent as its own sandbox or permission flags.

| | `read-only` | `workspace` (default) | `full` |
|---|---|---|---|
| codex | `--sandbox read-only` | `--sandbox workspace-write` | `--sandbox danger-full-access` |
| claude | `--permission-mode plan` | `--permission-mode acceptEdits` and an allowed-tools list | `--dangerously-skip-permissions` |
| qwen | `--approval-mode plan` | `--approval-mode auto-edit` | `--yolo` |
| gemini | `--approval-mode default` | `--approval-mode auto_edit` | `--yolo` |
| cursor | `--mode ask` | `--force` (writes files without asking) | `--force --sandbox disabled` |
| dsh, dsh-app | not mapped (the app's own permission settings apply) | | |
| opencode | not mapped | not mapped | not mapped |

`workspace` means what the agent's own flag means; this project adds no sandbox of its own. `full` removes the agent's guard rails. Use it in a container.

### What has been run and what has not

`dsh` (DeepSeek Harness, `--profile headless --json`) and `cursor` (Cursor CLI, `-p --output-format stream-json`, model `grok-4.7-medium-fast`) were run for real, by voice through Qwen Realtime, in `duplexagent live --only code_`: a new script, a refine mid-run, a cancel, a status question, a continued window, a window list and a second window. `dsh-app` was run for real through the DSH plugin, including several windows at once (`duplexagent live --only windows_`). A typical dsh task took 25 to 80 s; Cursor took about 20 s for a one-word reply and up to 3 minutes when it went looking for a missing toolchain. Their recorded streams are in `tests/fixtures/agents/`.

The other profiles were written on a machine without those CLIs. They were tested against a fake CLI that speaks the Claude-style and the Codex-style JSON streams (`tests/fixtures/fake_agent.py`), which covers argv assembly, event normalisation, resume, the refused-resume fallback, timeout, failure and cancel. They were not run against the real programs. Each profile carries a `source` line saying which of its flags came from the vendor's documentation and which from memory:

```python
from duplexagent.backends.agents.cli import PROFILES
print(PROFILES["codex"].source)
```

Expect to adjust a flag the first time you run a given CLI. A profile is data (`CliProfile`); `DUPLEXAGENT_AGENT_ARGS` and `DUPLEXAGENT_AGENT_CMD` change the command line without touching code.

### No agent installed

`worker.route` may still say `agent`. The backend then answers on the text model with an instruction to say plainly that it cannot build or run anything here, and the trace row carries `route_fallback: no_agent_installed`. It does not pretend to have written a file.

### Demo and genome settings

Both `basic` and `qwen_realtime` enable the coding-agent route by default (`worker/config.json`: `"agent": {"enabled": true}`). Set `DUPLEXAGENT_AGENT` to choose a coding agent (or `off` to keep all tasks on the text model). Both the browser demo (`./scripts/run.sh`) and front-desk voice (`duplexagent voice`) run the `qwen_realtime` genome by default.

## Writing a backend

A backend is an object with `async run(request, *, on_partial=None, on_event=None) -> dict`. Optional: `accepts_events = True`, `async steer(task_id, request) -> bool`, `describe() -> dict`. `MockBackend` (`duplexagent/backends/mock.py`) is the smallest one. A new agent that is not a CLI implements the `CodingAgent` protocol (`duplexagent/backends/agents/base.py`) and is wrapped in `AgentBackend`.
