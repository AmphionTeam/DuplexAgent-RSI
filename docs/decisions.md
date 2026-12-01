# Decisions

A module does not scan keyword lists to tell a cancellation from a correction, pick a skill, or choose who does the work. It asks a **decision**: a small typed question, answered by a decision model (JEV by default), with a declared fallback for when the model abstains or cannot be reached.

Every judgment of this kind is one entry in `<genome>/<module>/decisions.json`. Every time one is asked, the trace gets one `jev` / `decision` row. The file is what you edit; the row is how you find out what to edit.

```
duplexagent decisions            # the decisions of the default genome
duplexagent decisions --full     # with instructions and criteria
```

## The catalog

The engine fixes which decisions exist, what fields each may put in its state, and which answers are legal (`duplexagent/decisions/spec.py`, `CATALOG`). A genome words them.

| decision | asked when | type | answers |
|---|---|---|---|
| `intake.control` | a call arrives while work is running | choice | `aside`, `status`, `refine`, `replace`, `cancel` |
| `intake.preempt` | a user turn settles while work is running, before any call | choice | same |
| `intake.idle` | a short call arrives with nothing running, after earlier work | choice | `request`, `cancel`, `status` |
| `intake.contradict` | the call's words may disagree with what the user said | noul | yes / no |
| `intake.kind` | a new request | choice | `compute`, `research`, `action`, `answer` |
| `intake.named` | several tasks run and a control turn means one of them | choice | task ids |
| `intake.targets` | is a control turn about this task | noul | yes / no |
| `worker.skill` | which one skill card handles the task | choice | skill names |
| `worker.route` | text model or coding agent | choice | `llm`, `agent` |
| `worker.window` | an unnamed request while one coding-agent window was used recently: continue it or start new work | choice | `continue`, `new` |
| `worker.window_pick` | an unnamed request while several coding-agent windows were used recently: pick which window to continue, or start new work | choice | window ids (`window1`, ...), `new` |

A `noul` is a yes/no probability. It counts only when it is at least `margin` away from 0.5.

## One entry

```json
{
  "schema": "duplexagent.decisions.v1",
  "decisions": {
    "control": {
      "state": "User just said: {user}\nRunning work: {running}",
      "instructions": "What does this turn do to the work that is already running?",
      "criteria": {
        "cancel": "Stops the running work and asks for nothing else.",
        "refine": "Keeps the same request and changes one detail of it."
      },
      "examples": [{"state": "scrap that", "answer": "cancel"}],
      "min_confidence": 0.4,
      "timeout_ms": 900,
      "enabled": true,
      "fallback": {
        "rules": [{"answer": "cancel", "regex": ["^(stop|cancel)\\b"], "max_words": 8}],
        "default": null
      }
    },
    "preempt": {"extends": "control"}
  }
}
```

| key | what it is |
|---|---|
| `state` | What the model sees: a template over the decision's fields. An unknown field fails validation. |
| `instructions` | The prompt: the question. |
| `criteria` | The query: one line per answer, saying what that answer means. |
| `examples` | Worked states with their answers. |
| `min_confidence`, `margin` | The gate. Under it, the model's answer is recorded and not used. |
| `timeout_ms` | How long the module waits for the model. |
| `enabled` | `false` stops asking the model for this decision. |
| `fallback.rules` | Ordered rules (`starts_with`, `contains`, `regex`, `excludes`, `max_words`, `min_words`, `field`), used only when the model's answer is not. |
| `fallback.default` | The answer when no rule matches. `null` = the module gets no decision and takes its conservative branch. |
| `extends` | Inherit another entry. |

The fallback is declared in the same file on purpose. A system that says "the model decides" and quietly runs a keyword list when the model is slow has two behaviours and shows you one. Here the second one is in the genome, in the trace, and under the same gates as everything else.

## The trace row

```json
{"stream": "jev", "kind": "decision", "decision": "intake.preempt", "module": "intake",
 "state": "actually make that Saturday", "options": ["aside", "cancel", "refine", "replace", "status"],
 "value": "refine", "choice": "refine", "confidence": 0.83, "kept": true,
 "source": "jev", "reason": "kept", "latency_ms": 212.4,
 "transport": "jev:typesafe/jev-1.14", "digest": "7064852d37", "trigger": "user_turn"}
```

- `value` is what the module acted on. `choice` and `confidence` are what the model said.
- `source` is who decided: `jev`, `cache`, `fallback`, or `none`.
- `reason` reads left to right. `below_gate>rule:2`: the model answered under the gate and fallback rule 2 decided. `empty>default`: the model gave nothing. `TimeoutError>…`, `http_503>…`, `no_key>…`, `muted>…`: the model was not reached (`muted` is the circuit breaker).
- `digest` is a hash of the spec that asked. Two rows with different digests were asked different questions.
- `call_id`, `task_id`, or `trigger: user_turn` say what the judgment was made for.

## Transports

`DUPLEXAGENT_DECISION_TRANSPORT` picks who answers.

| transport | what it is |
|---|---|
| `jev` (default) | OpenRouter System One, `typesafe/jev-1.14`. `DUPLEXAGENT_DECISION_URL` points it at a local server. Uses `OPENROUTER_API_KEY` or `DUPLEXAGENT_DECISION_API_KEY`. |
| `replay` | A cassette (JSONL) in front of JEV: a recorded answer is replayed, a miss is forwarded and recorded when a key is set. Makes a run that used the model repeatable. `DUPLEXAGENT_DECISION_CASSETTE` is the path. |
| `lexical` | Offline, no key, deterministic. Not a model: it answers only when a phrase quoted in a criterion, or a worked example, matches the state. The simulator's default. |
| `off` | Nobody answers. Every decision uses its fallback. |

Without a key, `jev` returns at once and every decision uses its fallback. `duplexagent doctor` says so.

The engine caches answers per (spec digest, state), opens a circuit breaker when the endpoint is down, and never raises into a module: a failure is a verdict with a reason.

## Editing

By hand, or through the RSI loop with a structured op that edits one decision and leaves the rest of the file alone:

```json
{"op": "decision_edit", "path": "intake/decisions.json", "decision": "control",
 "edit": {"set": {"min_confidence": 0.35},
          "criteria": {"refine": "Keeps the request and changes a detail: a date, a place, a number."},
          "add_examples": [{"state": "scrap that", "answer": "cancel"}],
          "add_rules": [{"answer": "cancel", "regex": ["^forget it\\b"], "max_words": 6}], "rules_at": 0}}
```

The result is validated against the catalog before anything runs. An unknown answer, an unknown state field, a bad regex, or a gate out of range rejects the edit and says why.

How to read a wrong verdict:

1. `source=jev`, wrong `value`. The model misread the state. Reword the criterion, add an example, or put the missing fact into `state`.
2. `kept=false`, right `choice`. The gate is too strict for this decision.
3. `source=fallback`, wrong `value`. The model abstained and the rule was wrong. Find out why it abstained first.
4. `reason` starts with `TimeoutError`, `http_` or `muted`. The service, not the judgment.
5. No row. The decision was never asked; the branch above it is in module code.

## Adding a decision

Add an entry to `CATALOG` with its fields and answers, ask it from the module with `ctx.decisions.ask("<module>.<name>", ...)`, and declare it in the genome. A decision the genome does not declare uses the module's built-in wording.
