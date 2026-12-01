"""Harness Editor backed by a coding agent.

The JSON field and the workspace directory stay ``proposer`` / ``codex``.

A coding agent (the Codex CLI by default) works in a per-round workspace and
edits genome copies. The loop derives ``CandidatePatch`` objects from the
resulting diffs.

A workspace is used instead of asking for JSON patches because a coding agent
is best at reading files, running the simulator, and editing code. The contract
is file-based:

    rounds/rNNN/codex/
      INSTRUCTIONS.md      standing operating procedure (this module writes it)
      REQUEST.md           this round: diagnosis, evidence, surfaces, experience
      genome/              read-only copy of the incumbent genome
      archive/             symlinks to every *visible* archive file
      candidates/<id>/
        genome/            an edited copy of genome/ (the agent creates it)
        rationale.json     hypothesis, analysis, summary, expected gain, risks
      last_message.md      the agent's final message
      codex_stdout.log     full transcript

The agent may run the simulator on a candidate before handing it back. The loop
still re-runs the executor and both gates, so nothing the agent reports is trusted.

Requires the ``codex`` executable on ``PATH``. The model defaults to
``DUPLEXAGENT_CODEX_MODEL`` (otherwise ``gpt-5.6-sol``). The loop does not
read or write the agent's own config directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from duplexagent.rsi.patch import CandidatePatch, FileOp
from duplexagent.rsi.harness_editor import EditorContext, build_request

DEFAULT_MODEL = "gpt-5.6-sol"
PKG_ROOT = Path(__file__).resolve().parents[2]  # .../DuplexAgent

INSTRUCTIONS = """# Harness Editor: standing instructions

You are the Harness Editor of Duplex-Harness-RSI (see REQUEST.md, which
starts with the editor contract and the six invariants P1-P6). You work in
this directory only.

## Layout

- `REQUEST.md`     this round's diagnosis, evidence, current surfaces, experience digest
- `genome/`        the incumbent genome (READ ONLY - never edit it)
- `archive/`       the visible archive: `archive/EXPERIENCE.md` (every candidate ever tried),
                   `archive/rounds/rNNN/{observe.json,diagnose.json,summary.md,pool.jsonl,traces/,
                   candidates/<id>/{patch.json,rationale.md,diff.md,gateA.json}}`, `archive/pools/dev.jsonl`.
                   Do not look for protect/sealed pools or gate-B details; they are not here on purpose.
                   Do not open them by absolute path either, and never read `secrets/` or `.env` files.
- `src/duplexagent/` the DuplexAgent package (read only), for the module base classes
                   (`src/duplexagent/harness/base.py`, defaults `src/duplexagent/harness/<module>.py`)
- `candidates/`    YOUR OUTPUT (see below)

## Deliverable

For each candidate k = 1..@N@ create

    candidates/@RID@-c<k>/genome/          a full copy of `genome/` with your edits
    candidates/@RID@-c<k>/rationale.json   {"module": "<primary module>", "hypothesis": "...",
                                            "failure_analysis": "...", "change_summary": "...",
                                            "expected_gain": "...", "risks": "...",
                                            "addresses": ["cause|module|dynamic", ...]}

Start each candidate with `cp -r genome candidates/@RID@-c<k>/genome`. Edit only files that
are declared surfaces in `genome/manifest.json` (`modules.<m>.data` / `.code`); a candidate may
touch several modules when one hypothesis needs it. Code overrides go to `code/<module>.py` and
must subclass the module's base or default class. Never edit `manifest.json`. Do not write
scenario-specific strings, tokens from the pool, or anything derived from expectations (P6).

@SCOPE_NOTE@
Before proposing a knob, `grep -rn '<key>' archive/rounds/*/candidates/*/diff.md` to see whether
it was tried and what gate A said (`gateA.json`).
"""

SCOPE_NOTE = """## This round

REQUEST.md lists every actionable failure signature and the surfaces of every module that
carries failures. Work the whole table: group rows by mechanism, and let each candidate fix
as many rows as one coherent design explains. Fill `addresses` in rationale.json. Gate A
reports each one's before/after count; it does not require those rows to shrink.
"""
_INSTRUCTIONS_TAIL = """

Do not modify anything outside `candidates/`. Do not use the network. The loop re-scores
every candidate; a run you start yourself is not the gate. When done, reply with a
short summary per candidate (id, modules touched, hypothesis) and nothing else.
"""
INSTRUCTIONS = INSTRUCTIONS + _INSTRUCTIONS_TAIL


def _fill(template: str, **kw: str) -> str:
    for k, v in kw.items():
        template = template.replace(f"@{k}@", v)
    return template


class CodexEditor:
    name = "codex"

    def __init__(self, *, model: str | None = None, timeout_s: float = 1800.0, sandbox: str | None = None, extra_args: list[str] | None = None) -> None:
        self.model = model or os.environ.get("DUPLEXAGENT_CODEX_MODEL", DEFAULT_MODEL)
        self.timeout_s = timeout_s
        # Default is no OS sandbox. Set DUPLEXAGENT_CODEX_SANDBOX to enable one.
        # Isolation is the throwaway workspace and the instruction to edit only candidates/.
        self.sandbox = sandbox or os.environ.get("DUPLEXAGENT_CODEX_SANDBOX", "danger-full-access")
        self.extra_args = extra_args or []
        self.name = f"codex/{self.model}"

    # ------------------------------------------------------------------ #
    def prepare_workspace(self, ctx: EditorContext) -> Path:
        rd = ctx.archive.round_dir(ctx.round_no).resolve()  # absolute: codex is started with -C and symlinks point here
        ws = rd / "codex"
        if ws.exists():
            shutil.rmtree(ws)
        ws.mkdir(parents=True)
        req = build_request(ctx)
        (rd / "request.md").write_text(req, encoding="utf-8")
        (ws / "REQUEST.md").write_text(req, encoding="utf-8")
        shutil.copytree(ctx.genome_dir.resolve(), ws / "genome", ignore=shutil.ignore_patterns("__pycache__"))
        (ws / "candidates").mkdir()
        # visible archive as a symlink tree (protect/sealed pools and _sealed/ dirs are not linked)
        arch = ws / "archive"
        root = ctx.archive.root.resolve()
        for p in ctx.archive.visible_paths():
            p = p.resolve()
            rel = p.relative_to(root)
            if rel.parts[:3] == ("rounds", f"r{ctx.round_no:03d}", "codex"):
                continue
            dst = arch / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(p, dst)  # absolute target
            except FileExistsError:
                pass
        # only the package: the repository root also holds runs/ (archives with protect pools),
        # local/ (banks with protect and sealed splits) and secrets/
        (ws / "src").mkdir(exist_ok=True)
        try:
            os.symlink(PKG_ROOT / "duplexagent", ws / "src" / "duplexagent")
        except FileExistsError:
            pass
        pool = rd / "pool.jsonl"
        if not pool.exists():
            pool = ctx.archive.pool_path("dev").resolve()
        (ws / "INSTRUCTIONS.md").write_text(_fill(INSTRUCTIONS, N=str(ctx.n_candidates), RID=f"r{ctx.round_no:03d}", PKG=str(PKG_ROOT), WS=str(ws), POOL=str(pool), SCOPE_NOTE=SCOPE_NOTE), encoding="utf-8")
        return ws

    async def run_codex(self, ws: Path) -> tuple[int, str]:
        prompt = (
            "Read INSTRUCTIONS.md, then REQUEST.md, then diagnose the failures and produce "
            "the requested candidate genomes and rationale.json files under candidates/."
        )
        cmd = ["codex", "exec", "--skip-git-repo-check", "-C", str(ws), "-s", self.sandbox, "-m", self.model, "-o", str(ws / "last_message.md"), *self.extra_args, prompt]
        (ws / "codex_cmd.txt").write_text(" ".join(cmd) + "\n", encoding="utf-8")
        t0 = time.monotonic()
        env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY",)}  # codex reads its own auth.json
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=str(ws), env=env)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            out = (await proc.communicate())[0] + b"\n[timeout]\n"
        text = out.decode("utf-8", "replace")
        (ws / "codex_stdout.log").write_text(text, encoding="utf-8")
        (ws / "codex_meta.json").write_text(json.dumps({"model": self.model, "returncode": proc.returncode, "seconds": round(time.monotonic() - t0, 1)}, indent=1), encoding="utf-8")
        return proc.returncode or 0, text

    def collect(self, ws: Path, ctx: EditorContext) -> list[CandidatePatch]:
        out: list[CandidatePatch] = []
        base = ws / "genome"
        for cdir in sorted((ws / "candidates").iterdir()) if (ws / "candidates").exists() else []:
            if not cdir.is_dir():
                continue
            pj = cdir / "patch.json"
            if pj.exists():  # the agent may also write the JSON form directly
                try:
                    out.append(CandidatePatch.model_validate_json(pj.read_text(encoding="utf-8")))
                    continue
                except Exception:
                    pass
            gdir = cdir / "genome"
            if not gdir.exists():
                continue
            rat: dict[str, Any] = {}
            rj = cdir / "rationale.json"
            if rj.exists():
                try:
                    rat = json.loads(rj.read_text(encoding="utf-8"))
                except Exception:
                    rat = {"hypothesis": rj.read_text(encoding="utf-8")[:2000]}
            ops = patch_ops_from_dirs(base, gdir)
            if not ops:
                continue
            out.append(
                CandidatePatch(
                    candidate_id=cdir.name,
                    module=str(rat.get("module") or ctx.diagnosis.target_module),
                    ops=ops,
                    failure_analysis=str(rat.get("failure_analysis", "")),
                    hypothesis=str(rat.get("hypothesis", "")),
                    change_summary=str(rat.get("change_summary", "")) or ", ".join(o.path for o in ops),
                    expected_gain=str(rat.get("expected_gain", "")),
                    risks=str(rat.get("risks", "")),
                    target_signature=ctx.diagnosis.target_signature.key,
                    addresses=[str(a) for a in (rat.get("addresses") or []) if isinstance(a, str)],
                    proposer=self.name,
                )
            )
        return out

    async def propose(self, ctx: EditorContext) -> list[CandidatePatch]:
        ws = self.prepare_workspace(ctx)
        if shutil.which("codex") is None:
            (ws / "codex_error.txt").write_text("codex not on PATH", encoding="utf-8")
            return []
        rc, text = await self.run_codex(ws)
        cands = self.collect(ws, ctx)
        if not cands:
            (ws / "codex_error.txt").write_text(f"no candidates collected (rc={rc}); see codex_stdout.log", encoding="utf-8")
        return cands


def patch_ops_from_dirs(base: Path, edited: Path) -> list[FileOp]:
    """File ops that turn ``base`` into ``edited`` (manifest.json and caches ignored)."""
    skip = {"manifest.json"}

    def files(root: Path) -> dict[Path, Path]:
        return {p.relative_to(root): p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.name not in skip}

    fb, fe = files(base), files(edited)
    ops: list[FileOp] = []
    for rel in sorted(set(fb) | set(fe), key=str):
        a, b = fb.get(rel), fe.get(rel)
        if b is None:
            ops.append(FileOp(op="delete", path=str(rel)))
        elif a is None or a.read_bytes() != b.read_bytes():
            ops.append(FileOp(op="write", path=str(rel), content=b.read_text(encoding="utf-8")))
    return ops
