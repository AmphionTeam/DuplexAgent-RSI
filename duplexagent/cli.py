"""``duplexagent`` command line.

    duplexagent doctor                       what is configured: keys, provider, agent CLI, decisions
    duplexagent decisions [--genome DIR]     the decision surfaces of a genome
    duplexagent sim [-n 40] [--out DIR]      run simulated conversations, score them, keep traces
    duplexagent trace PATH [--task ID]       read a session trace: tasks, decisions, what to look at
    duplexagent rsi init|round|status|rollback|export --archive DIR
    duplexagent agents [list|discover|attach|rename|close|run]   coding agents and their windows
    duplexagent live [...]                   everyday scenarios through the real frontend (uses keys)
    duplexagent demo [...]                   the browser demo (Qwen realtime)
    duplexagent voice [...]                  the front-desk voice with coding-agent windows

``sim`` and ``rsi`` at the ``sim`` level need no keys and no network.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# environment
# --------------------------------------------------------------------------- #
def load_dotenv(path: Path | None = None) -> list[str]:
    """``KEY=value`` lines of ``.env`` into the environment. A variable that is already set
    wins. Returns the names that were loaded (never the values)."""
    path = path or Path.cwd() / ".env"
    if not path.is_file():
        return []
    loaded = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def _openrouter_key_file() -> Path:
    """The text model's and the decision model's key file, as the runtime reads it."""
    named = os.environ.get("DUPLEXAGENT_KEY_FILE", "").strip()
    return Path(named).expanduser() if named else ROOT / "secrets" / "openrouter.key"


def _key_state(*env_names: str, files: tuple[Path, ...] = ()) -> str:
    """Where a secret would come from. Says where, never what."""
    for name in env_names:
        if os.environ.get(name, "").strip():
            return f"set ({name})"
    for f in files:
        if f.is_file() and f.stat().st_size > 0:
            return f"set ({_rel(f)})"
    return "missing"


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(p)


def _genome(arg: str | None) -> Path:
    from duplexagent.harness import DEFAULT_GENOME, QWEN_REALTIME_GENOME

    if not arg or arg == "basic":
        return DEFAULT_GENOME
    if arg in ("qwen", "qwen_realtime", "qwen-realtime"):
        return QWEN_REALTIME_GENOME
    p = Path(arg)
    if not (p / "manifest.json").is_file():
        raise SystemExit(f"{p} is not a genome (no manifest.json); use basic, qwen or a genome directory")
    return p


def _out(args: argparse.Namespace, data: Any, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str) if getattr(args, "json", False) else text)


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #
def doctor(args: argparse.Namespace) -> int:
    from duplexagent.backends import PROVIDERS, resolve_provider
    from duplexagent.backends.agents.cli import PROFILES, agent_from_env, installed
    from duplexagent.decisions import load_specs, transport_from_env

    secrets = ROOT / "secrets"
    report: dict[str, Any] = {"python": sys.version.split()[0]}
    lines = [f"python      {report['python']}"]
    problems: list[str] = []

    mods = {}
    for mod, need in (("pydantic", "core"), ("httpx", "core"), ("websockets", "live frontends"), ("fastapi", "demo"), ("uvicorn", "demo")):
        try:
            __import__(mod)
            mods[mod] = "ok"
        except Exception:
            mods[mod] = f"missing (needed for: {need})"
            if need == "core":
                problems.append(f"python package {mod} is missing")
    report["packages"] = mods
    lines.append("packages    " + ", ".join(f"{k} {v}" for k, v in mods.items()))

    # speech frontends
    from duplexagent.frontends.providers import PROVIDERS as SPEECH
    from duplexagent.frontends.providers import provider_name

    try:
        fe = provider_name()
    except ValueError as exc:
        fe = "?"
        problems.append(str(exc))
    fronts: dict[str, dict[str, str]] = {}
    for name, prov in SPEECH.items():
        files = (Path(os.environ[f"DUPLEXAGENT_{name.upper()}_KEY_FILE"]),) if os.environ.get(f"DUPLEXAGENT_{name.upper()}_KEY_FILE") else (secrets / prov.key_file,)
        fronts[name] = {"key": _key_state(*prov.key_env, files=files), "model": prov.model_id()}
    fronts["openai"]["api"] = os.environ.get("DUPLEXAGENT_OPENAI_REALTIME_API", "ga")
    report["frontend"] = {"selected": fe, **fronts}
    lines += ["", f"frontend    selected: {fe}"]
    for name, f in fronts.items():
        lines.append(f"  {name:<8} key {f['key']:<28} model {f['model']}" + (f"  api {f['api']}" if "api" in f else ""))
    if fe in fronts and fronts[fe]["key"] == "missing":
        problems.append(f"the selected speech frontend ({fe}) has no API key")

    # backend: text model
    rp = resolve_provider(key_file=str(_openrouter_key_file()))
    llm = {"provider": rp.provider.name, "base_url": rp.base_url, "model": rp.model or "(the genome's worker/config.json)", "key": "set" if rp.api_key else ("not needed" if not rp.provider.needs_key else "missing"), "usable": rp.usable}
    report["backend_llm"] = llm
    lines += ["", f"backend     text model: provider {llm['provider']}  model {llm['model']}", f"  url {llm['base_url']}   key {llm['key']}"]
    if not rp.usable:
        problems.append(f"backend text model: {rp.problem()}")
    lines.append(f"  providers known: {', '.join(sorted(PROVIDERS))}  (DUPLEXAGENT_BACKEND_PROVIDER, or any OpenAI-compatible DUPLEXAGENT_BACKEND_BASE_URL)")

    # backend: coding agent
    found = installed()
    try:
        agent = agent_from_env()
        agent_desc = agent.describe() if agent is not None else None
        agent_err = ""
    except Exception as exc:  # a bad DUPLEXAGENT_AGENT_* value
        agent_desc, agent_err = None, f"{type(exc).__name__}: {exc}"
    report["backend_agent"] = {"selected": agent_desc, "installed": found, "error": agent_err, "known": sorted(PROFILES)}
    lines.append("")
    if agent_desc and agent is not None and agent.available:
        lines.append(f"coding agent  {agent_desc.get('agent')}  ({agent_desc.get('binary')})  access {agent_desc.get('access')}  model {agent_desc.get('model')}")
    elif agent_err:
        lines.append(f"coding agent  misconfigured: {agent_err}")
        problems.append(f"coding agent: {agent_err}")
    else:
        wanted = os.environ.get("DUPLEXAGENT_AGENT", "auto")
        lines.append(f"coding agent  none (DUPLEXAGENT_AGENT={wanted}). Software requests fall back to the text model, which says it cannot build here.")
        if wanted not in ("auto", "off", "none", ""):
            problems.append(f"coding agent {wanted!r} was asked for and its program was not found")
    lines.append(f"  installed: {', '.join(f'{k} ({v})' for k, v in found.items()) or 'none'}   known: {', '.join(sorted(PROFILES))}, or DUPLEXAGENT_AGENT_CMD")
    if len(found) > 1 and agent_desc:
        lines.append("  every installed agent can be named by voice (\"ask cursor to ...\"); DUPLEXAGENT_AGENTS limits the set")
    if "dsh" in found and (agent_desc or {}).get("agent") == "dsh" or os.environ.get("DUPLEXAGENT_AGENT", "") == "dsh":
        state = _key_state("DEEPSEEK_API_KEY")
        lines.append(f"  dsh needs DEEPSEEK_API_KEY: {state}")
        if state == "missing":
            problems.append("DeepSeek Harness (dsh) is the coding agent and DEEPSEEK_API_KEY is not set")
    from duplexagent.backends.agents.windows import WindowRegistry, default_windows_path

    wins = WindowRegistry(default_windows_path()).windows
    lines.append(f"  windows: {len(wins)} in {_rel(default_windows_path())}  (duplexagent agents)")
    report["backend_agent"]["windows"] = len(wins)

    from duplexagent.sim.tts import default_tts

    tts = default_tts()
    report["tts"] = {"engine": type(tts).__name__, "model": tts.model, "key": "set" if tts.available() else "missing"}
    lines += ["", f"exam speech {type(tts).__name__} {tts.model}  key {'set' if tts.available() else 'missing (live exams fall back to silence)'}"]

    # decisions
    kind = (os.environ.get("DUPLEXAGENT_DECISION_TRANSPORT") or "jev").strip().lower()
    try:
        transport = transport_from_env()
        transport_name = getattr(transport, "name", type(transport).__name__)
    except ValueError as exc:
        transport, transport_name = None, f"misconfigured ({exc})"
        problems.append(f"decisions: {exc}")
    reaches = bool(getattr(transport, "blocking", False))
    dec: dict[str, Any] = {"transport": transport_name, "kind": kind, "reaches_model": reaches, "key": _key_state("DUPLEXAGENT_DECISION_API_KEY", "OPENROUTER_API_KEY", files=(_openrouter_key_file(),))}
    genome = _genome(args.genome)
    try:
        specs = load_specs(genome, strict=True)
        dec["genome"] = {"path": str(genome), "decisions": sorted(specs)}
        spec_line = f"  genome {_rel(genome)}: {len(specs)} decisions declared, all valid"
    except Exception as exc:
        dec["genome"] = {"path": str(genome), "error": str(exc)}
        spec_line = f"  genome {_rel(genome)}: INVALID decision surface: {exc}"
        problems.append(f"genome decisions: {exc}")
    report["decisions"] = dec
    lines += ["", f"decisions   transport {dec['transport']}   key {dec['key']}", spec_line]
    if kind == "jev" and transport is not None and not reaches:
        lines.append("  JEV is not reachable with this configuration (no key or no URL): every decision uses its declared fallback.")

    if args.probe:
        probe = _probe(genome)
        report["probe"] = probe
        lines += ["", "probe"] + [f"  {k}: {v}" for k, v in probe.items()]
        if "service said:" in probe.get("decision worker.route", ""):
            problems.append("the decision model did not answer (see probe); every decision uses its fallback rules. A region block needs DUPLEXAGENT_PROXY")
        if not probe.get("backend text model", "").startswith("ok"):
            problems.append("the backend text model did not answer (see probe)")

    report["problems"] = problems
    lines += ["", ("problems\n" + "\n".join(f"  - {p}" for p in problems)) if problems else "no problems found"]
    _out(args, report, "\n".join(lines))
    return 1 if problems else 0


def _probe(genome: Path) -> dict[str, str]:
    """One real decision and one real completion. Costs a fraction of a cent; opt-in."""
    from duplexagent.backends import OpenAICompatBackend
    from duplexagent.decisions import DecisionEngine, load_specs
    from duplexagent.decisions.spec import build_spec
    from duplexagent.decisions.transport import TransportError
    from duplexagent.harness.base import WorkerRequest
    from duplexagent.harness.worker import Worker

    out: dict[str, str] = {}
    try:
        engine = DecisionEngine.from_env()
        spec = load_specs(genome).get("worker.route") or build_spec("worker.route", Worker._ROUTE_DEFAULT, strict=False)
        values = {"objective": "Write a Python script that renames my photos by date.", "user": "", "kind": "action"}
        v = engine.decide(spec, values)
        line = f"value={v.value!r} source={v.source} reason={v.reason or '-'} confidence={v.confidence:.2f} {v.latency_ms:.0f}ms"
        if not v.by_model:
            try:
                engine.transport.ask(spec.render_state(values), {spec.name: spec.question()}, timeout_s=10)
            except TransportError as exc:
                line += f"  (service said: {exc.detail or exc.reason})"
        out["decision worker.route"] = line
    except Exception as exc:
        out["decision worker.route"] = f"failed: {type(exc).__name__}: {exc}"
    try:
        backend = OpenAICompatBackend(key_file=str(_openrouter_key_file()))
        req = WorkerRequest(objective="probe", messages=[{"role": "user", "content": "Reply with the single word: ready"}], timeout_ms=30_000)
        raw = asyncio.run(backend.run(req))
        out["backend text model"] = f"error: {raw['error']}" if raw.get("error") else f"ok: {str(raw.get('content') or '')[:60]!r}"
    except Exception as exc:
        out["backend text model"] = f"failed: {type(exc).__name__}: {exc}"
    return out


# --------------------------------------------------------------------------- #
# decisions
# --------------------------------------------------------------------------- #
def decisions_cmd(args: argparse.Namespace) -> int:
    from duplexagent.decisions import load_specs
    from duplexagent.decisions.spec import CATALOG

    genome = _genome(args.genome)
    try:
        specs = load_specs(genome, strict=True)
    except ValueError as exc:  # SpecError, or a decisions.json that is not JSON
        raise SystemExit(f"{_rel(genome)}: invalid decision surface: {exc}") from None
    data = {}
    lines = [f"genome {_rel(genome)}", ""]
    for did in sorted(set(CATALOG) | set(specs)):
        spec = specs.get(did)
        entry = CATALOG.get(did)
        if spec is None:
            data[did] = {"declared": False, "doc": entry.doc if entry else ""}
            lines += [f"{did}  (not declared: the module's built-in question is used)", f"    {entry.doc if entry else ''}", ""]
            continue
        d = {
            "declared": True,
            "type": spec.type,
            "digest": spec.digest(),
            "enabled": spec.enabled,
            "min_confidence": spec.min_confidence,
            "margin": spec.margin,
            "timeout_ms": spec.timeout_ms,
            "state": spec.state,
            "instructions": spec.instructions,
            "criteria": dict(spec.criteria),
            "examples": len(spec.examples),
            "fallback_rules": len(spec.rules),
            "fallback_default": spec.default,
        }
        data[did] = d
        gate = f"margin {spec.margin}" if spec.type == "noul" else f"min_confidence {spec.min_confidence}"
        lines.append(f"{did}  [{spec.type}] digest {d['digest']}  {gate}  {'on' if spec.enabled else 'OFF (fallback only)'}")
        if entry:
            lines.append(f"    {entry.doc}")
        lines.append(f"    state: {spec.state!r}   fields available: {', '.join(entry.fields) if entry else '?'}")
        if args.full:
            lines.append(f"    instructions: {spec.instructions}")
            for answer, meaning in spec.criteria.items():
                lines.append(f"      {answer}: {meaning}")
        else:
            answers = ", ".join(spec.criteria) or ("yes / no" if spec.type == "noul" else "")
            if entry and entry.dynamic:
                answers = f"{answers} + options given per ask" if answers else "(given per ask)"
            lines.append(f"    answers: {answers}")
        lines.append(f"    examples {len(spec.examples)}   fallback rules {len(spec.rules)}   default {spec.default!r}")
        lines.append("")
    _out(args, data, "\n".join(lines).rstrip())
    return 0


# --------------------------------------------------------------------------- #
# sim
# --------------------------------------------------------------------------- #
def sim(args: argparse.Namespace) -> int:
    from duplexagent.rsi.decision_report import render_md
    from duplexagent.rsi.levels import Level, observe_at, set_level
    from duplexagent.sim.generate.directed import outcome_key
    from duplexagent.sim.generate.seed import generate_seed_pool

    genome = _genome(args.genome)
    pool = generate_seed_pool(seed=args.pool_seed, per_cell=args.per_cell)
    if args.filter:
        pool = [sc for sc in pool if args.filter in sc.scenario_id or args.filter in " ".join(sc.dynamics)]
    if args.n:
        pool = pool[: args.n]
    if not pool:
        raise SystemExit("no scenario matches")
    profiles = [p for p in args.profiles.split(",") if p]
    seeds = [int(s) for s in args.seeds.split(",") if s]
    out_dir = Path(args.out) if args.out else None
    set_level(Level("sim", args.decider, args.cassette))
    obs = asyncio.run(observe_at(genome, pool, pool_name="cli", profiles=profiles, seeds=seeds, trace_dir=out_dir, keep_runs=True))
    causes: Counter[tuple[str, str]] = Counter()
    failing: list[dict[str, Any]] = []
    for prof, runs in obs.runs.items():
        for r in runs:
            if r.outcome.terminal_cause != "none":
                key = outcome_key(r.outcome)
                causes[(prof, key)] += 1
                failing.append({"profile": prof, "scenario": r.scenario.scenario_id, "seed": r.seed, "signature": key})
    report = obs.decision_report()
    data = {"genome": str(genome), "scenarios": len(pool), "profiles": profiles, "seeds": seeds, "decider": args.decider, "objective": obs.objective(), "failures": [{"profile": p, "signature": k, "count": n} for (p, k), n in causes.most_common()], "failing_runs": failing, "decisions": report, "traces": str(out_dir) if out_dir else None}
    lines = [f"genome {_rel(genome)}   {len(pool)} scenarios x {len(profiles)} profile(s) x {len(seeds)} seed(s)   decider {args.decider}", f"objective {obs.objective():.4f}   ({len(failing)} failing run(s))", ""]
    if causes:
        lines.append("failures (cause | module | dynamic)")
        for (prof, key), n in causes.most_common(args.top):
            lines.append(f"  {n:>4}  {prof:<16} {key}")
        lines.append("")
    lines.append(render_md(report))
    if out_dir:
        (out_dir / "sim.json").write_text(json.dumps(data, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        lines += ["", f"traces under {_rel(out_dir)}; read one with: duplexagent trace <file>"]
    _out(args, data, "\n".join(lines))
    return 0


# --------------------------------------------------------------------------- #
# trace
# --------------------------------------------------------------------------- #
def trace(args: argparse.Namespace) -> int:
    from duplexagent import tracing

    path = tracing.find_trace(args.path)
    rows = tracing.load(path)
    if not rows:
        raise SystemExit(f"{path} has no rows")
    if args.task:
        text = "\n".join(tracing.explain_task(rows, args.task))
        _out(args, {"task": args.task, "lines": text.splitlines()}, text)
        return 0
    if args.timeline or args.stream:
        streams = [s for s in (args.stream or "").split(",") if s]
        lines = tracing.timeline(rows, streams=streams or None, quiet=not args.all)
        _out(args, {"lines": lines}, "\n".join(lines))
        return 0
    if args.decisions:
        dec = [r for r in rows if r.get("stream") == "jev" and r.get("kind") == "decision"]
        _out(args, dec, "\n".join(tracing.line(r) for r in dec))
        return 0
    s = tracing.summary(rows)
    _out(args, s, f"{_rel(path)}\n" + tracing.render_summary(s) + "\n\nnext: --task <id> for one task, --timeline for every row, --decisions for the judgments")
    return 0


# --------------------------------------------------------------------------- #
# rsi
# --------------------------------------------------------------------------- #
def _editor(name: str, model: str | None):
    from duplexagent.rsi import harness_editor as he

    if name == "heuristic":
        return he.HeuristicEditor()
    if name == "llm":
        return he.LLMEditor(model=model)
    if name == "directory":
        return he.DirectoryEditor()
    if name == "codex":
        from duplexagent.rsi.harness_editor.codex import CodexEditor

        return CodexEditor(model=model)
    raise SystemExit(f"unknown editor {name!r}: heuristic | llm | codex | directory")


def rsi(args: argparse.Namespace) -> int:
    from duplexagent.rsi.loop import RoundConfig, init_archive, run_round
    from duplexagent.rsi.repair_archive import RepairArchive

    root = Path(args.archive)
    if args.action == "init":
        ar = init_archive(root, per_cell=args.per_cell, seed=args.pool_seed, genome_src=_genome(args.genome))
        sizes = {split: len(ar.load_pool(split)) for split in ("dev", "protect", "sealed")}
        _out(args, {"archive": str(root), "genome": ar.current_genome(), "pools": sizes}, f"archive {_rel(root)}: genome {ar.current_genome()}, pools {sizes}")
        return 0
    if not (root / "genomes").is_dir():
        raise SystemExit(f"{root} is not an archive; run: duplexagent rsi init --archive {root}")
    ar = RepairArchive(root)
    if args.action == "status":
        ledger = ar.ledger()
        data = {"archive": str(root), "head": ar.current_genome(), "genomes": ar.genome_versions(), "rounds": ar.rounds(), "quality": {v: (ar.quality(v) or {}).get("objective") for v in ar.genome_versions()}, "last": ledger[-5:]}
        lines = [f"archive {_rel(root)}   HEAD {data['head']}   {len(data['rounds'])} round(s)", ""]
        index = root / "GENOMES.md"
        if index.is_file():
            lines.append(index.read_text(encoding="utf-8").rstrip())
        lines += ["", "last ledger rows"] + [f"  {json.dumps({k: row.get(k) for k in ('round', 'verdict', 'genome', 'new_genome', 'candidate', 'reason') if row.get(k) is not None}, ensure_ascii=False)}" for row in data["last"]]
        _out(args, data, "\n".join(lines))
        return 0
    if args.action == "rollback":
        ar.set_head(args.version, reason=args.reason or "cli rollback")
        _out(args, {"head": ar.current_genome()}, f"HEAD is now {ar.current_genome()} (nothing was deleted)")
        return 0
    if args.action == "export":
        version = args.version or ar.current_genome()
        dst = Path(args.to)
        if dst.exists():
            raise SystemExit(f"{dst} exists; choose a new directory")
        shutil.copytree(ar.genome_dir(version), dst, ignore=shutil.ignore_patterns("__pycache__", "QUALITY.json"))
        _out(args, {"genome": version, "to": str(dst)}, f"{version} copied to {_rel(dst)}; run it with --genome {dst} (sim, live) or DUPLEXAGENT_QDEMO_GENOME={dst} (demo)")
        return 0
    # round
    cfg = RoundConfig(
        level=args.level,
        decider=args.decider,
        cassette=args.cassette,
        profiles=["live"] if args.level == "live" else [p for p in args.profiles.split(",") if p],
        seeds=[int(s) for s in args.seeds.split(",") if s],
        n_candidates=args.candidates,
        directed_budget=args.directed,
        curator="llm" if args.llm_curator else "default",
        pool_size=args.pool_size,
        protect_size=args.protect_size,
    )
    editor = _editor(args.editor, args.model)
    rounds = []
    for _ in range(args.rounds):
        s = asyncio.run(run_round(ar, editor, cfg, round_no=args.round))
        rounds.append(s)
        before, after = s.get("objective_before"), s.get("objective_after")
        moved = f"{before:.4f} -> {after:.4f}" if isinstance(before, float) and isinstance(after, float) else f"{before}"
        if not getattr(args, "json", False):
            print(f"round {s.get('round')}: {s.get('verdict')}  genome {s.get('genome')} -> {s.get('new_genome') or s.get('genome')}  objective {moved}  candidate {s.get('candidate') or '-'}", flush=True)
        if s.get("verdict") in ("clean", "no_actionable_failures"):
            break
    if getattr(args, "json", False):
        print(json.dumps(rounds, indent=2, ensure_ascii=False, default=str))
    else:
        print(f"\nHEAD {ar.current_genome()}. Read {_rel(root / 'EXPERIENCE.md')} and {_rel(root / 'GENOMES.md')}; each round keeps its request, patches, diffs and gate verdicts under {_rel(root / 'rounds')}.")
    return 0


# --------------------------------------------------------------------------- #
def agents_cmd(args: argparse.Namespace) -> int:
    """Coding agents and their windows, from the terminal: the same registry the voice
    session uses, so a session attached here is one the user can talk to."""
    from duplexagent.backends.agents.cli import agents_from_env
    from duplexagent.backends.agents.windows import WindowRegistry, default_windows_path, discover

    path = Path(args.windows).expanduser() if args.windows else default_windows_path()
    reg = WindowRegistry(path)
    if args.action == "list":
        agents = agents_from_env()
        report = {"agents": {n: a.describe() for n, a in agents.items()}, "registry": str(path), "windows": reg.list()}
        lines = ["agents      " + (", ".join(f"{n} (model {a.describe().get('model')})" for n, a in agents.items()) or "none installed (DUPLEXAGENT_AGENT)")]
        lines.append(f"windows     {_rel(path)}")
        for v in report["windows"]:
            lines.append(f"  {v['n']:>2}  {v['window']:<16} {v['agent']:<7} {v['state']:<8} idle {v['idle_min']} min  {v['title'][:60]}")
        if not report["windows"]:
            lines.append("  none yet. A coding request by voice opens one; `duplexagent agents discover` lists sessions to attach.")
        _out(args, report, "\n".join(lines))
        return 0
    if args.action == "discover":
        found = [d for d in discover(500) if not args.agent or d["agent"] == args.agent][: args.n]
        lines = [f"{i:>2}  {d['agent']:<6} {d['session'][:44]:<44} {time.strftime('%m-%d %H:%M', time.localtime(d['updated']))}  {_rel(Path(d['workspace'])) if d['workspace'] else '?'}  {d['title']}" for i, d in enumerate(found, 1)]
        lines.append("attach one: duplexagent agents attach <session> --name <what you will call it>")
        _out(args, found, "\n".join(lines))
        return 0
    if args.action == "attach":
        if not args.target:
            raise SystemExit("attach needs a session id (see `duplexagent agents discover`)")
        hit = next((d for d in discover(500) if d["session"] == args.target or d["session"].startswith(args.target)), None)
        agent = args.agent or (hit["agent"] if hit else "")
        workspace = args.workspace or (hit["workspace"] if hit else "")
        if not agent or not workspace:
            raise SystemExit("attach needs --agent and --workspace for a session this machine's agent stores do not list")
        w = reg.attach(agent=agent, session=hit["session"] if hit else args.target, workspace=workspace, name=args.name, title=args.title or (hit or {}).get("title", ""))
        _out(args, w.view(), f"attached {w.agent} session as {w.name!r} (window {w.n}) in {workspace}")
        return 0
    w = reg.find(args.target) if args.target else None
    if args.action in ("rename", "close"):
        if w is None:
            raise SystemExit(f"no window matches {args.target!r}")
        if args.action == "rename":
            reg.rename(w, args.name)
        else:
            reg.close(w)
        _out(args, {"ok": True}, f"{args.action}d window {w.n}")
        return 0
    if args.action == "run":
        return asyncio.run(_agents_run(args, path))
    return 1


async def _agents_run(args: argparse.Namespace, path: Path) -> int:
    """One instruction to a window (or a new one), with each agent step printed."""
    from duplexagent.backends import AgentBackend
    from duplexagent.backends.agents.cli import agents_from_env
    from duplexagent.harness.base import WorkerRequest
    from duplexagent.harness.worker import _DEFAULT_AGENT_BRIEF

    agents = agents_from_env(log_dir=Path("runs") / "agent")
    if not agents:
        raise SystemExit("no coding agent installed (DUPLEXAGENT_AGENT)")
    backend = AgentBackend(agents, workspace_root=Path(args.workspace_root), windows=path)
    prompt = " ".join([args.target, *args.prompt]).strip()
    if not prompt:
        raise SystemExit('run needs an instruction: duplexagent agents run "add a test" --window 1')
    task_id = f"cli-{int(time.time())}"
    req = WorkerRequest(task_id=task_id, route="agent", objective=prompt, agent={k: v for k, v in (("window", args.window), ("agent", args.agent)) if v}, timeout_ms=args.timeout * 1000,
                        messages=[{"role": "system", "content": _DEFAULT_AGENT_BRIEF.replace("{language}", "the user's language").replace("{max_words}", "60")}, {"role": "user", "content": f"Task: {prompt}"}])

    async def on_event(kind: str, **data: Any) -> None:
        if kind in ("agent.window", "agent.tool", "agent.error"):
            print(f"  {kind[6:]:<7} {data.get('text', '')}", flush=True)

    raw = await backend.run(req, on_event=on_event)
    meta = raw.get("agent") or {}
    if raw.get("error"):
        print(f"failed: {raw['error']}")
        return 1
    print(f"\n{json.loads(raw['content'])['spoken_answer']}\n({meta.get('name')} in {meta.get('window', {}).get('window')}, {meta.get('seconds')} s, files {', '.join(meta.get('files') or []) or '-'})")
    return 0


# --------------------------------------------------------------------------- #
def live_cmd(args: argparse.Namespace) -> int:
    """Everyday scenarios through a real speech frontend, text model and coding agents."""
    from duplexagent.live import product

    out = Path(args.out or f"runs/live/product-{time.strftime('%Y%m%d-%H%M%S')}")
    scenarios = product.load_scenarios(args.scenarios or None)
    if args.list:
        for sc in scenarios:
            print(f"{sc.scenario_id:<18} " + " / ".join(t.text for t in sc.turns))
        return 0
    rows = asyncio.run(product.run(out, only=args.only, scenarios=scenarios, genome=_genome(args.genome) if args.genome else None, max_after_s=args.max_after))
    print(f"\nreport: {_rel(out / 'REPORT.md')}")
    return 1 if any(r["error"] for r in rows) else 0


# --------------------------------------------------------------------------- #
def demo(args: argparse.Namespace) -> int:
    try:
        from duplexagent.demo_qwen import server
    except ImportError as exc:
        raise SystemExit(f"the demo needs its extras: pip install 'duplexagent[demo]'  ({exc})")
    sys.argv = ["duplexagent demo", *args.rest]
    server.main()
    return 0


def voice(args: argparse.Namespace) -> int:
    try:
        from duplexagent.integrations import dsh_voice
    except ImportError as exc:
        raise SystemExit(f"the voice needs the demo extras: pip install 'duplexagent[demo]'  ({exc})")
    dsh_voice.main(args.rest)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="duplexagent", description="A harness between a real-time speech frontend and a backend agent, with a self-improvement loop over its own traces.")
    ap.add_argument("--env-file", default=None, help="load this .env first (default: ./.env when present)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="what is configured and what is missing")
    p.add_argument("--genome", default=None, help="genome directory, 'basic' (default) or 'qwen'")
    p.add_argument("--probe", action="store_true", help="also make one real decision call and one real completion (uses your keys)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=doctor)

    p = sub.add_parser("decisions", help="list the decision surfaces of a genome")
    p.add_argument("--genome", default=None, help="genome directory, 'basic' (default) or 'qwen'")
    p.add_argument("--full", action="store_true", help="print instructions and criteria")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=decisions_cmd)

    p = sub.add_parser("sim", help="run simulated conversations (no keys needed)")
    p.add_argument("--genome", default=None, help="genome directory, 'basic' (default) or 'qwen'")
    p.add_argument("-n", type=int, default=0, help="first N scenarios of the pool (0 = all)")
    p.add_argument("--filter", default="", help="substring of the scenario id or a dynamic (refine, cancel, barge_in, ...)")
    p.add_argument("--profiles", default="perfect,noisy", help="simulated frontends: perfect, noisy, text_marker")
    p.add_argument("--seeds", default="0", help="comma-separated simulator seeds")
    p.add_argument("--decider", default="lexical", choices=["lexical", "replay", "jev", "off"], help="who answers decisions (jev and replay-with-key call the service)")
    p.add_argument("--cassette", default=None, help="replay: cassette path")
    p.add_argument("--per-cell", type=int, default=1, help="scenarios per cell of the seed pool")
    p.add_argument("--pool-seed", type=int, default=1, help="seed of the scenario pool generator")
    p.add_argument("--out", default=None, help="write traces and sim.json here")
    p.add_argument("--top", type=int, default=20, help="failure signatures to list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=sim)

    p = sub.add_parser("trace", help="read a session trace")
    p.add_argument("path", help="a .jsonl trace, or a directory (its newest trace)")
    p.add_argument("--task", default="", help="everything that touched one task (id prefix)")
    p.add_argument("--timeline", action="store_true", help="every row as one line")
    p.add_argument("--stream", default="", help="comma-separated streams: frontend,command,module,jev,task,worker,guard,conductor,session")
    p.add_argument("--decisions", action="store_true", help="only the decision rows")
    p.add_argument("--all", action="store_true", help="timeline: keep partial transcripts and ledger transitions")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=trace)

    p = sub.add_parser("rsi", help="the self-improvement loop")
    p.add_argument("action", choices=["init", "round", "status", "rollback", "export"], help="init an archive, run a round, show status, move HEAD back, or copy a genome out")
    p.add_argument("version", nargs="?", default="", help="rollback / export: genome version (g3)")
    p.add_argument("--archive", default="runs/rsi/archive", help="archive directory: pools, genomes, rounds, ledger")
    p.add_argument("--genome", default=None, help="init: the seed genome")
    p.add_argument("--per-cell", type=int, default=1, help="init: scenarios per cell of the seed pool")
    p.add_argument("--pool-seed", type=int, default=20260915, help="init: seed of the scenario pool generator")
    p.add_argument("--level", default="sim", choices=["sim", "live"], help="sim: simulator, no keys; live: the real speech frontend (uses your keys)")
    p.add_argument("--decider", default="lexical", choices=["lexical", "replay", "jev", "off"], help="who answers decisions (jev and replay-with-key call the service)")
    p.add_argument("--cassette", default=None, help="replay: cassette path")
    p.add_argument("--editor", default="heuristic", help="heuristic (offline) | llm | codex | directory (a human or an agent writes the patch)")
    p.add_argument("--model", default=None, help="editor model")
    p.add_argument("--rounds", type=int, default=1, help="rounds to run; stops early when nothing is left to fix")
    p.add_argument("--round", type=int, default=None, help="run this round number again (directory editor: after the patches were written)")
    p.add_argument("--candidates", type=int, default=3, help="patches the editor proposes per round")
    p.add_argument("--profiles", default="perfect,noisy", help="simulated frontends: perfect, noisy, text_marker")
    p.add_argument("--seeds", default="0", help="comma-separated simulator seeds")
    p.add_argument("--directed", type=int, default=0, help="new scenarios generated around this round's failures")
    p.add_argument("--llm-curator", action="store_true", help="let a model curate the round pool (needs a key)")
    p.add_argument("--pool-size", type=int, default=None, help="scenarios in the round pool (default: the whole dev pool)")
    p.add_argument("--protect-size", type=int, default=None, help="scenarios of the protect pool the gate replays")
    p.add_argument("--reason", default="", help="rollback: why, kept in the ledger")
    p.add_argument("--to", default="", help="export: destination directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=rsi)

    p = sub.add_parser("agents", help="coding agents and their windows (the conversations voice talks to)")
    p.add_argument("action", nargs="?", default="list", choices=["list", "discover", "attach", "rename", "close", "run"])
    p.add_argument("target", nargs="?", default="", help="attach: a session id; rename / close: a window name or number; run: the instruction")
    p.add_argument("prompt", nargs="*", help="run: the instruction")
    p.add_argument("--agent", default="", help="dsh, cursor, codex, ...")
    p.add_argument("--window", default="", help="run: the window to send to (name or number; new for a fresh one)")
    p.add_argument("--name", default="", help="attach / rename: what you will call the window")
    p.add_argument("--title", default="")
    p.add_argument("--workspace", default="", help="attach: the session's directory when it cannot be discovered")
    p.add_argument("--workspace-root", default="runs/workspaces", help="run: where a new window's directory goes")
    p.add_argument("--windows", default="", help="registry file (default ~/.duplexagent/agent_windows.json)")
    p.add_argument("--timeout", type=int, default=600, help="run: seconds the agent may take")
    p.add_argument("-n", type=int, default=20, help="discover: sessions to list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=agents_cmd)

    p = sub.add_parser("live", help="everyday scenarios, spoken into the real frontend (uses your keys)")
    p.add_argument("--scenarios", default="", help="JSONL file of scenarios (default: DUPLEXAGENT_LIVE_SCENARIOS, else the built-in examples)")
    p.add_argument("--only", default="", help="scenario ids containing this")
    p.add_argument("--list", action="store_true", help="list the scenarios and exit")
    p.add_argument("--genome", default=None, help="genome directory, 'basic' or 'qwen' (default: DUPLEXAGENT_LIVE_GENOME, else qwen on Qwen, basic otherwise)")
    p.add_argument("--out", default="", help="report directory (default runs/live/product-<time>)")
    p.add_argument("--max-after", type=int, default=300, help="seconds to wait for work after the last user turn")
    p.set_defaults(fn=live_cmd)

    p = sub.add_parser("demo", help="the browser demo")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=demo)
    p = sub.add_parser("voice", help="the front-desk voice: text model plus coding-agent windows (DSH, Cursor, Codex, ...)")
    p.add_argument("rest", nargs=argparse.REMAINDER, help="--surface pet|ui, --port N")
    p.set_defaults(fn=voice)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # demo and voice parse their own flags (--surface, --port): everything after them is theirs
    cut = next((i for i, a in enumerate(argv) if a in ("demo", "voice")), None)
    rest = argv[cut + 1 :] if cut is not None else []
    args = build_parser().parse_args(argv[: cut + 1] if cut is not None else argv)
    if cut is not None:
        args.rest = rest
    load_dotenv(Path(args.env_file) if args.env_file else None)
    from duplexagent.netenv import apply_proxy

    apply_proxy()
    if args.cmd == "rsi" and args.action in ("rollback",) and not args.version:
        raise SystemExit("rollback needs a version: duplexagent rsi rollback g2 --archive DIR")
    if args.cmd == "rsi" and args.action == "export" and not args.to:
        raise SystemExit("export needs --to DIR")
    try:
        return int(args.fn(args) or 0)
    except BrokenPipeError:  # piped into head
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
