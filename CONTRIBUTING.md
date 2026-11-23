# Contributing

Bugs and patches are welcome as GitHub issues and pull requests.

## Setup

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,demo]'
pytest            # offline: no key, no network, about ten seconds
ruff check duplexagent tests scripts
```

## Where a change goes

- **How the agent behaves** (wording, thresholds, timing, which answer a judgment gets): the genome, not the engine. A judgment is a decision in `<module>/decisions.json` ([docs/decisions.md](docs/decisions.md)). Fallback rules are the safety net, not the place to grow keyword lists.
- **A new speech model**: an adapter or a dialect in `duplexagent/frontends/` with tests on `translate` ([docs/frontends.md](docs/frontends.md)).
- **A new model provider or agent CLI**: a row in `duplexagent/backends/providers.py`, or a `CliProfile` in `duplexagent/backends/agents/cli.py`. State in the profile's `source` what you ran and what you took from documentation ([docs/backends.md](docs/backends.md)).
- **The engine** (`duplexagent/core/`): only for something no genome could express. Add a session test (`tests/test_session.py`) that fails without the change.

A behaviour change should come with the trace rows that show it. `duplexagent sim --out DIR` writes traces; `duplexagent trace FILE --task ID` reads one.

## Rules that do not bend

The principles in [docs/harness.md](docs/harness.md): the harness does not invent a task from the user's words alone, does not mute the speech model, accepts a task before the result exists, delivers the current version once, returns a result only through the speech model, and puts nothing from scenario expectations into what the model is sent.

Do not commit `.env`, anything in `secrets/` but its README, `runs/`, `local/` (your own synthesized banks and scenario sets), or `node_modules/`; `.gitignore` covers them. A trace does not contain keys, but it does contain what was said: check anything you attach to an issue.
