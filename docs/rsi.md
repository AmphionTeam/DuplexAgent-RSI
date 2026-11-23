# RSI: the harness improves from its own traces

The loop keeps a harness edit only if it wins on paired runs. Its roles are fixed scripts except one:

```
Exam Planner ─► Observer ─► Diagnoser ─► Harness Editor ─► Gate A ─► Gate B ─► Repair archive
 picks the       runs the    names the     proposes a        dev pool,   sealed     every attempt,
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
| `heuristic` | Offline rules. Adds worked examples for misjudged control turns, lowers a gate that rejected a right answer, adds whole-utterance fallback rules, adjusts receipts and delivery timing. Enough to exercise the loop; not a substitute for a model. |
| `llm` | One chat completion per round with the full request (`DUPLEXAGENT_PROPOSER_MODEL`). |
| `codex` | Codex CLI works in the archive directory and writes the patches. |
| `directory` | For a human or any agent. The first run writes `rounds/rNNN/request.md` and ends without candidates. Put `patch.json` files under `rounds/rNNN/candidates/<id>/`, then run again with `--round N`. |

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
  genomes/g0, g1, ...       full genome per version, with QUALITY.json
  pools/                    dev, protect, sealed (protect and sealed are never shown to an editor)
  rounds/r001/
    observe.json            metrics, signatures, the per-decision table
    diagnose.json           ranked signatures with trace evidence
    request.md              what the editor was given (llm, codex and directory editors)
    candidates/<id>/        patch.json, rationale.md, diff.md, execute.json, gateA.json, the built genome
    gateB.json              PASS or FAIL, nothing else
    traces/                 traces of the round
    summary.md, summary.json
```

A failed candidate stays in the archive with its diff and the gate's reasons. Later rounds read it: a second attempt at the same signature has to use a mechanism the first did not.

Each round also adds a few new scenarios around its failures to the development pool, so `objective before` is not comparable across rounds. `objective core` in `GENOMES.md`, measured on the fixed seed scenarios, is.

## Gates

A speech frontend does not run a conversation the same way twice, so both gates compare **paired** runs: incumbent and candidate on the same scenarios, counting flips. Gate A passes when wins exceed losses on the development pool and no failure cause regresses past tolerance. Gate B asks wins >= losses on a pool the editor never sees. Only then does the candidate become the next genome.

Signatures the loop decides are the frontend model's own behaviour (it tried several rounds, nothing was retained) are marked as ceilings and left out of later targets; Assist stays locked until Policy has failed to move `missed_delegation` for three live rounds.

## One trace, no pools

For a single conversation that went wrong:

```bash
python -m duplexagent.improve                       # bundles the newest demo trace into runs/improve/<id>/
python -m duplexagent.improve apply runs/improve/<id>/patch.json
```

The bundle has a reading of the trace, the decision rows, the editable surfaces and `EDITOR.md`. `apply` validates the patch and writes a genome copy next to it. Nothing is measured on this path.

## What was measured, and how far it goes

On the simulator (277 seed scenarios, two frontend profiles, lexical decider) the default genome scores about 0.88, and an offline round with the heuristic editor is retained when it helps. On a genome whose control decisions had their fallback rules removed, three offline rounds repaired them through `decision_edit` examples. These runs show that the loop, the gates, the evidence and the edit path work end to end. They do not show that a given wording is better for JEV or that a genome is better for a real speech model: that needs `--decider jev` or `replay`, and the live level.
