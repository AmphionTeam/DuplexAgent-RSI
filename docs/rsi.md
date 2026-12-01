# RSI: the harness improves from its own traces

The loop keeps a harness edit only if it wins on paired runs. Its roles are fixed scripts except one:

```
Exam Planner ─► Observer ─► Diagnoser ─► Harness Editor ─► Gate A ─► Gate B ─► Repair archive
 picks the       runs the    names the     proposes a        dev pool,   protect    every attempt,
 conversations   genome,     failure       patch on the      wins >      pool,      its diff and
                 keeps the   signatures    declared          losses      wins >=    its verdict
                 traces      and evidence  surfaces                      losses
```

The Harness Editor is the only learned part: a heuristic, a model, or a coding agent. It can change the **genome** (data surfaces and module overrides) and nothing else. The engine, the scorer and the gates are protected code. The design follows the report ([arXiv:2610.11299](https://arxiv.org/abs/2610.11299)); the implementation here has moved on from it.

## What an edit targets

With a decision model in the harness, the first thing to edit is what that model is asked: the **state** it sees, the **instructions** (prompt), the **criteria** (query), the worked **examples**, the confidence **gate**, and the declared **fallback**. One structured op edits one decision:

```json
{"op": "decision_edit", "path": "intake/decisions.json", "decision": "preempt",
 "edit": {"add_examples": [{"state": "ok forget that one", "answer": "cancel"}]}}
```

The evidence an editor receives carries the `jev` rows of the failing runs (the state that was sent, what the model said, whether it was kept, what decided instead) and a per-decision table for the whole pool: how often each decision was asked, who answered, how often the model's answer was kept, which failure signatures it sits in. See [decisions.md](decisions.md).

Everything else is still editable: Policy text and session parameters, timings and templates in each module's `config.json`, the Worker's prompts and skill cards, and a `code/<module>.py` override when no data surface reaches the behaviour. The contract the editor reads is `duplexagent/rsi/harness_editor/EDITOR.md`.

## Two levels

| | `sim` | `live` |
|---|---|---|
| Frontend | scripted model (`perfect`, `noisy`, `text_marker`) | any provider in `frontends/providers.py`, user speech synthesized |
| Backend | mock, scripted latency and faults | the real backend |
| Clock | virtual | real |
| Cost | seconds, no keys | minutes and money per round |
| Moves with | Intake, Hold, Worker, Deliver, Memory, Conductor | all of those, and Policy |

A scripted frontend does not read prose, so Policy signatures are left out of a sim round's targets.

In `sim`, `--decider` says who answers decisions:

| decider | |
|---|---|
| `lexical` (default) | Offline and deterministic. Not a model: it answers only when a quoted phrase in a criterion, or a worked example, matches the state, and abstains otherwise. Under it a round measures the declared fallbacks and the examples. |
| `replay` | Recorded JEV answers from a cassette; a miss asks JEV when a key is set. Repeatable, and judges wording. |
| `jev` | The real service. |
| `off` | Fallbacks only. |

A change to `instructions` or `criteria` wording can only be judged with `jev` or `replay`. The per-decision table shows how often the decider actually answered; read it before trusting a number.

## Running it

```bash
duplexagent rsi init   --archive runs/rsi/sim                 # pools and g0 (the default genome)
duplexagent rsi round  --archive runs/rsi/sim --rounds 3      # offline: sim level, lexical decider, heuristic editor
duplexagent rsi status --archive runs/rsi/sim
duplexagent rsi rollback g1 --archive runs/rsi/sim            # move HEAD; nothing is deleted
duplexagent rsi export g3 --archive runs/rsi/sim --to my-genome
```

Editors (`--editor`):

| | |
|---|---|
| `heuristic` | Offline rules, no model and no scenario knowledge (see below). Enough to exercise the loop; not a substitute for a model. |
| `llm` | One chat completion per round with the full request (`DUPLEXAGENT_PROPOSER_MODEL`, else the backend model). The key is `DUPLEXAGENT_PROPOSER_API_KEY`, else the text model's key (`DUPLEXAGENT_KEY_FILE` or `secrets/openrouter.key`). |
| `codex` | Codex CLI works in the archive directory and writes the patches. |
| `directory` | For a human or any agent. The first run writes `rounds/rNNN/request.md` and ends without candidates. Put `patch.json` files under `rounds/rNNN/candidates/<id>/`, then run again with `--round N`. |

How the heuristic editor proposes without a model: it walks the round's ranked signatures and, for the first signature of each distinct `cause|module`, takes the first recipe its rule book has for that pair, until it has `--candidates` patches (ids `rNNN-g1`, `-g2`, ...; `addresses` is that one signature). The recipes are fixed per pair, for example:

| signature | recipes, in order |
|---|---|
| `control_ignored\|intake` | from the failing runs' `jev` rows on control turns: worked examples with the meant answer; a lower `min_confidence` where the model's own choice was right but under the gate; whole-utterance fallback rules (one candidate per mechanism) |
| `speech_tool_conflict\|hold` | a receipt with an explicit short `say` string |
| `handoff_storm\|hold` | a duplicate-call template that says "do not call again" |
| `delivery_while_user_speaking\|deliver` | a longer `max_wait_ms`, or `never_over_user` (then a code override once that is set) |
| `delivery_late`, `not_verbalized`, `failure_not_surfaced`, `progress_missing` | one timing or speak-hint knob each |

A pair with no recipe gets nothing. The editor is deterministic and stateless: a refine attempt proposes the same patches again, the loop drops them as already tried, and the attempt ends with `no_new_candidates`. A recipe can be retained twice in a row: `max_wait_ms` is raised from its current value each time.

With a real decider:

```bash
duplexagent rsi round --archive runs/rsi/jev --decider replay --cassette runs/decisions/cassette.jsonl --editor llm
```

On the live frontend (every scenario is a real speech session):

```bash
python scripts/rsi.py --editor codex
```

## The archive

```
runs/rsi/sim/
  HEAD                      the version the next round starts from
  GENOMES.md                every accepted version: parent, round, level, objective before -> after
  EXPERIENCE.md             one row per candidate ever tried: modules, verdict, paired wins/losses, what moved
  VISIBLE.md                which paths an editor may read
  ledger.jsonl              one row per round verdict and per HEAD move
  experience.jsonl          one row per candidate (EXPERIENCE.md is its table)
  ceilings.json             signatures declared ceilings or stuck
  genomes/g0, g1, ...       full genome per version, with QUALITY.json
  pools/                    dev, protect, sealed (protect and sealed are never shown to an editor)
  rounds/r001/
    observe.json            metrics, signatures, the per-decision table
    diagnose.json           ranked signatures with trace evidence
    request.md              what the editor was given (llm, codex and directory editors)
    candidates/<id>/        patch.json, rationale.md, diff.md, execute.json, gateA.json, the built genome
    gateB.json              PASS or FAIL, nothing else
    _sealed/                gate B's traces and detail (hidden from editors)
    directed.json           new dev scenarios of the round (uncurated rounds)
    pool.jsonl, curation.*  the round pool (with --pool-size)
    traces/                 traces of the round
    summary.md, summary.json
```

A failed candidate stays in the archive with its diff and the gate's reasons. Later rounds read it: a second attempt at the same signature has to use a mechanism the first did not.

Nothing is resumed mid-round. `rsi round` starts the next round number from HEAD; `--round N` runs round N again in the same directory (the directory editor's second pass) and appends new ledger and experience rows.

### Why a round's `objective before` can differ from the previous round's result

The simulator is deterministic: the same genome on the same pool, profiles and seeds gives the same objective. With the defaults (`--directed 0`, no `--pool-size`) every round observes the whole fixed dev pool, so round n+1 starts exactly where round n ended. The number moves between rounds only when the pool does:

- `--directed N` appends up to N new scenarios per round to `pools/dev.jsonl`: variants of the round's failing scenarios, probed against the new HEAD and kept mostly when they still fail. The next round's `objective before` is then measured on a larger, harder pool and is usually lower.
- `--pool-size K` draws a fresh round pool every round: a fixed core (40%), a weighted sample of the rest, and new items around the previous round's failures.

In both cases compare `objective core` in `GENOMES.md` instead: it is measured on the seed (or bank) scenarios, or on the fixed core of a curated pool.

## Gates

A speech frontend does not run a conversation the same way twice, so both gates compare **paired** runs: incumbent and candidate on the same scenarios, counting flips (failing to clean is a win, the reverse a loss). Gate A passes when wins exceed losses on the dev pool, the principles hold, and no failure cause grows by more than the larger of 3 runs and a tenth of the failures the candidate fixed, per profile. Among the passers, the best paired net goes to Gate B; exact ties all go, and the higher protect objective breaks the tie. Gate B asks wins >= losses on the protect pool (a stratified 48 of its scenarios by default, `--protect-size`, on seeds offset by 100). Only then does the candidate become the next genome.

The sealed pool is held out: nothing in the loop reads it, and it stays available for a final report on a genome.

The split is by scenario. In the seed pool the request templates and control phrases are shared across dev, protect and sealed; in a bank pool the requests are split but the control phrases are shared. So Gate B tests a change on unseen combinations of request, interaction pattern and timing, not on unseen control wordings: a worked example or a fallback rule copied from a dev control turn can match a protect turn word for word.

Signatures the loop decides are the frontend model's own behaviour (several candidates over several rounds, nothing retained) are marked as ceilings and left out of later targets. Assist is locked: rule ASSIST_UNLOCK opens it after three consecutive rounds that targeted `missed_delegation|policy|*` without a retained candidate. Rounds run in global scope, whose target is `*|*|*`, so the shipped loop never counts toward that rule and Assist stays locked unless a genome declares it unlocked.

`duplexagent/rsi` imports `duplexagent.live` only on the live level's code paths (the live observer, its pool filter, the live frontend's Assist channels). A sim round never imports it.

## One trace, no pools

For a single conversation that went wrong:

```bash
python -m duplexagent.improve                       # bundles the newest demo trace into runs/improve/<id>/
python -m duplexagent.improve apply runs/improve/<id>/patch.json
```

The bundle has a reading of the trace, the decision rows, the editable surfaces and `EDITOR.md`. `apply` validates the patch and writes a genome copy next to it. Nothing is measured on this path.

## What was measured, and how far it goes

On the simulator (276 seed scenarios split 171 / 51 / 54, profiles `perfect` and `noisy`, seed 0, lexical decider) the default genome scores 0.8714 on the dev pool. Two offline rounds with the heuristic editor are retained: a receipt with an explicit `say` string (0.8714 -> 0.9006), then a longer `max_wait_ms` (0.9006 -> 0.9064). On a genome whose control decisions had their fallback rules removed, three offline rounds repaired them through `decision_edit` examples. These runs show that the loop, the gates, the evidence and the edit path work end to end. They do not show that a given wording is better for JEV or that a genome is better for a real speech model: that needs `--decider jev` or `replay`, and the live level.
