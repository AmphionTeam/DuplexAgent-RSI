# Trace

A session writes one JSONL file. Every row has `seq` (a total order across the session), `t_ms`, `stream`, and `kind`. Nothing the harness does to the conversation is missing from it.

| stream | what it records |
|---|---|
| `frontend` | what the speech model reported: speech start and stop, transcripts, tool calls |
| `command` | what the harness sent to it: configure, receipts, results, context injections |
| `module` | a module's output: Intake's parse of a call, Hold's receipt, Deliver's plan |
| `jev` | one row per decision asked: state, answer, who answered, why ([decisions.md](decisions.md)) |
| `task` | ledger transitions: accepted, running, superseded, held, delivered, cancelled |
| `worker` | backend requests, coding-agent events, results |
| `guard` | a command the engine refused because it broke a principle |
| `session` | start (frontend, genome, backend, decision transport) and close |

## Reading one

```
duplexagent trace runs/demo_qwen/traces            # the newest trace under a directory
```

The output has this shape (an illustration, not a recorded session):

```
session   demo_qwen:20261117-101502-3fa9c1
frontend  qwen   genome g0   backend routed   decisions jev:typesafe/jev-1.14
duration  84.2s   rows 412 (command 31, frontend 264, jev 22, module 41, session 2, task 38, worker 14)

tasks
  2a45e8a2ad63  delivered  versions=2 route=llm
  7fda60919a19  cancelled  versions=1 route=agent

decisions
  intake.kind          asked 3   by: jev 3                 answers: research 2, action 1
  intake.preempt       asked 4   by: fallback 1, jev 3     answers: aside 2, refine 1, cancel 1
  worker.route         asked 3   by: jev 3                 answers: llm 2, agent 1

worth a look
  intake (2)
    seq 118      31204ms  intake.preempt = 'aside' [fallback (below_gate>default)] model said cancel @0.38 | state: ok forget that one
    seq 131      33910ms  7fda60919a19.v1 hold_released {'held_for': 'refine', 'reason': 'no_followup_call'}
```

"Worth a look" groups, per module, the rows that usually explain a bad session: a model answer that was overruled or never arrived, an Intake repair, a hold that was released because no call followed, a delivery that waited or was refused, a worker error, a route fallback, a guard violation.

Follow one task from the user's words to the delivery (again an illustration):

```
duplexagent trace <file> --task 2a45
```

```
task 2a45e8a2ad63: delivered, 2 version(s)
  v1 [new] superseded route=llm: flights to Tokyo on Friday
     note: delivery_held:refine
  v2 [refine] delivered route=llm, worker 1500ms, delivered at 15050ms: make that Saturday ...

    3200 frontend user said: find flights to Tokyo on Friday
    3500 frontend call spawn_task(objective='flights to Tokyo on Friday') id=call_001
    3500 jev      intake.kind = 'research' [jev (kept)] model said research @0.91 212ms | state: flights to Tokyo on Friday
    3500 module   intake: control=delegate relation=new
    3500 task     2a45e8a2ad63.v1 accepted (new) from call_001: flights to Tokyo on Friday
    3500 command  hold -> tool output for call_001: status=accepted Working on it ...
    8750 frontend user said: actually make that Saturday
    8750 jev      intake.preempt = 'refine' [jev (kept)] model said refine @0.83 190ms | state: actually make that Saturday
    8750 task     2a45e8a2ad63.v1 delivery_held {'reason': 'refine'}
    9050 frontend call refine_task(objective='make that Saturday') id=call_002
    ...
   15050 command  deliver -> tool output for call_002: status=completed ...
   15050 task     2a45e8a2ad63.v2 delivered {'waited_ms': 0}
```

Other views:

```
duplexagent trace <file> --decisions          # only the judgments
duplexagent trace <file> --timeline           # every row, one line each
duplexagent trace <file> --stream task,worker
duplexagent trace <file> --json               # the summary as JSON
```

The same functions are importable: `duplexagent.tracing.load`, `summary`, `tasks`, `decisions`, `findings`, `explain_task`.

## From a row to a fix

| what the trace shows | owner | where to edit |
|---|---|---|
| The speech model never called a tool, or called one for small talk | Policy | `policy/instructions.md`, `policy/tools.json` |
| A decision row with the wrong `value` | the module in the row | that decision in `<module>/decisions.json` |
| Intake `repairs=[…]` on a call that was fine, or `INVALID` | Intake | `intake/config.json`, `code/intake.py` |
| The receipt made the model talk too long or re-delegate | Hold, Policy | `hold/config.json`, `policy/session.json` (`handoff_response`) |
| `worker result … error=` or `route_fallback` | Worker / backend | `worker/*`, the backend's configuration ([backends.md](backends.md)) |
| A result was spoken over the user, or late, or twice | Deliver | `deliver/config.json` |
| A result was sent and the model stayed silent | Conductor | `conductor/config.json` |
| `guard violation` | a module override | the override in `code/` |

A fix you want measured rather than believed goes through the loop: [rsi.md](rsi.md).

## What is not in a trace

Audio is not recorded. API keys never enter a row. The backend's raw request body is summarised (`n_messages`, `system_chars`, tool names), not copied; a coding agent's raw event stream is kept in a separate log file next to the trace.
