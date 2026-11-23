# Harness

A realtime speech model hears the user and speaks. A backend does the slow work. The harness sits between them and decides, for every turn: is this a reply, a new task, a change to a running task, a cancellation; what is said while the work runs; and when a result may be spoken.

```
        speech frontend  (Qwen, OpenAI, StepFun, Gemini Live, a simulator)
              │ events: speech, transcripts, tool calls        ▲ commands: configure, receipt, result, context
              ▼                                                │
  ┌──────────────────────────── engine (core/session.py) ─────────────────────────────┐
  │  Policy ─ Intake ─ Hold ─ Worker ─ Deliver ─ Memory      + Assist, Conductor      │
  │  task ledger (versions)   guard (principles)   trace (every row, total order)     │
  │  decisions (JEV + declared fallbacks)                                             │
  └───────────────────────────────────────────────────────────────────────────────────┘
              │ worker request                                 ▲ result, partials, agent events
              ▼                                                │
        backend  (text model  +  coding agent)
```

## Modules

| Module | Decides | Surfaces |
|---|---|---|
| Policy | What the speech model is told: instructions, tools, session parameters | `policy/instructions.md`, `policy/tools.json`, `policy/session.json` |
| Intake | What a call or a user turn does: new task, refine, replace, cancel, status, nothing | `intake/decisions.json`, `intake/config.json` |
| Hold | What the speech model gets back at once, and what is said while work runs | `hold/config.json` |
| Worker | Which skill, which route (text model or coding agent), what the backend sees | `worker/decisions.json`, `worker/instructions.md`, `worker/agent.md`, `worker/skills/*` |
| Deliver | Whether the line is free for a result, and how it is handed over | `deliver/config.json` |
| Memory | What the session remembers: turns, settled user text, delivered results | `memory/config.json` |
| Assist (add-on to Policy) | Completes a delegation the speech model started and did not finish. Locked by default. | `assist/config.json` |
| Conductor (add-on to Deliver) | What is sent after a receipt or a result the model did not voice | `conductor/config.json` |

The demo genome adds Stage (face, gesture and energy of the companion).

## Genome

A genome is a directory: one folder of data per module, an optional `code/<module>.py` that subclasses the module's default, and `manifest.json`, which declares every surface.

```
duplexagent/genomes/basic/          the default genome: data only, vendor-neutral, the RSI starting point
duplexagent/genomes/qwen_realtime/  adapted to Qwen Realtime: code overrides, agent windows, Stage
```

Behaviour belongs in the genome. The engine does not contain wording, thresholds, or keyword lists. A change to how the agent behaves is a diff of genome files, which is what makes it reviewable, reversible and something the [RSI loop](rsi.md) can propose.

Judgments are [decisions](decisions.md): typed questions in `<module>/decisions.json`, answered by JEV with a declared fallback.

## Engine

`core/session.py` is protected: it is the same for every genome and the loop cannot edit it. It owns

- the **task ledger**: every task has versions. A refine is the next version of the same task; a replace cancels the old task and opens a new one; only the current version may be delivered, once.
- the **guard**: a command that would break a principle is refused and traced.
- the **trace**: every event, command, module output, decision, ledger transition and worker row, in one total order ([trace.md](trace.md)).
- concurrency: a call is parsed off the session lock, so a slow decision does not block the next event; if the ledger moved meanwhile the call is parsed again (`module` / `reparse`).

### A correction before the call

When a user turn settles while work is running, Intake judges it at once (`intake.preempt`) instead of waiting for the speech model to call a tool. On `cancel`, `refine` or `replace` the old result is held back so it cannot be spoken over the correction.

- `cancel`: the worker is stopped. If no cancelling call follows within `preempt_cancel_ms` (2.5 s), the task is cancelled anyway.
- `refine` / `replace`: the worker keeps running. If no call follows within `preempt_hold_ms` (8 s), the hold is released (`task` / `hold_released`) and the result is delivered.

A held task is never stranded: the delivery loop waits (`task` / `delivery_waiting`) and resumes.

## Principles

A genome that breaks one is rejected by the loop; a command that breaks one at run time is refused by the guard.

- **P1** Only a signal from the speech model starts a task: a tool call, a text marker, or, through Assist only, a call it began and did not finish. Never the user's words alone.
- **P2** The harness never mutes, cuts or replaces the speech model's own speech.
- **P3** Accepting a task returns to the speech model before the result exists.
- **P4** Only the current version of a task is delivered, at most once.
- **P5** A result reaches the user only through the speech model.
- **P6** Nothing derived from scenario expectations or sealed pools enters what the speech model is sent.

## Using it

```python
from duplexagent.backends import default_backend
from duplexagent.core.clock import RealClock
from duplexagent.core.session import HarnessSession
from duplexagent.core.trace import TraceLogger
from duplexagent.frontends.realtime import RealtimeFrontend
from duplexagent.harness import load_harness

clock = RealClock()
frontend = RealtimeFrontend(dialect="openai", model="gpt-realtime", clock=clock)   # or dialect="qwen"
session = HarnessSession(load_harness(), frontend, default_backend(run_dir="runs/s1"), clock=clock,
                         trace=TraceLogger("runs/s1/trace.jsonl", session_id="s1"))
await session.start()                      # connects the frontend and sends Policy's configuration
async for event in frontend.events():      # meanwhile: frontend.send_audio(pcm16) from the microphone,
    await session.on_event(event)          # and play what arrives on frontend.audio_out
```

This is a sketch of the wiring, not a program: it has no audio device code.

The browser demo (`duplexagent/demo_qwen/`) is this loop with a web page for the microphone and the speaker, renewal of long sessions, and a live view of the trace.
