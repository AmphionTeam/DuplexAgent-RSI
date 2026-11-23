"""Repair archive: exam plans, traces, candidate edits, and verdicts.

The report's repair archive is this directory. File names keep the loop's
shorter words: ``dev`` is the development set, ``protect`` the protection
set, ``gateA`` the development gate, ``gateB`` the protection gate, and
``proposer`` the Harness Editor.


    <archive>/
      genomes/g0/ g1/ ...          every accepted genome (full copy, immutable), each with
                                   QUALITY.json (objective / causes when it was accepted, gate B, lineage)
      GENOMES.md                   one row per version: parent, round, level, objective, verdicts
      HEAD                         the version the next round starts from (default: latest;
                                   `rsi rollback --to gN` moves it)
      rounds/r001/
        observe.json               metrics + signatures on dev (visible)
        diagnose.json              target module + evidence pack (visible)
        candidates/c1/ c2/ ...     patch.json, rationale.md, genome/ (built), execute.json, gateA.json
        gateB.json                 {"verdict": "PASS"|"FAIL"} only
        directed.json              scenario-RSI batch summary
        summary.md                 human-readable digest written for the proposer of the next round
      pools/
        dev.jsonl                  visible scenarios (grows with directed generation)
        protect.jsonl              sealed: read only by gate B, never shown
        sealed.jsonl               held out for the final report
      ledger.jsonl                 append-only: one line per round with verdicts and genome ids
      experience.jsonl             append-only: one line per *candidate* (reason, modules, diff path, gate
                                   verdicts, objective delta)
      EXPERIENCE.md                the same as a table + grep hints; the proposer reads this first
      VISIBLE.md                   what a proposer may read (everything except protect/, sealed/, gateB details)

Proposers get ``archive.visible_paths()``; the loop never hands them
anything else. Protect traces are written under ``rounds/rNNN/_sealed/`` and
are excluded from the visible set.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from duplexagent.sim.scenario import Scenario, load_scenarios, save_scenarios

SEALED_DIRS = ("_sealed",)
SEALED_FILES = ("protect.jsonl", "sealed.jsonl")


@dataclass
class RepairArchive:
    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        for d in ("genomes", "rounds", "pools"):
            (self.root / d).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # genomes
    # ------------------------------------------------------------------ #
    def genome_dir(self, version: str) -> Path:
        return self.root / "genomes" / version

    def genome_versions(self) -> list[str]:
        return sorted((p.name for p in (self.root / "genomes").iterdir() if p.is_dir()), key=lambda s: int(s[1:]) if s[1:].isdigit() else 0)

    def current_genome(self) -> str | None:
        """The version the next round starts from: ``HEAD`` if set (rollback), else the latest."""
        head = self.root / "HEAD"
        if head.exists():
            v = head.read_text(encoding="utf-8").strip()
            if v and self.genome_dir(v).exists():
                return v
        vs = self.genome_versions()
        return vs[-1] if vs else None

    def set_head(self, version: str, *, reason: str = "") -> None:
        """Pin the working version (rollback / cherry-pick). Nothing is deleted: every version
        stays under ``genomes/`` and the move is recorded in the ledger."""
        if not self.genome_dir(version).exists():
            raise FileNotFoundError(self.genome_dir(version))
        prev = self.current_genome()
        (self.root / "HEAD").write_text(version + "\n", encoding="utf-8")
        self.ledger_append({"verdict": "head_moved", "genome": prev, "new_genome": version, "reason": reason})
        self.write_genome_index()

    def install_genome(self, src: Path, version: str, *, parent: str | None, description: str, quality: dict[str, Any] | None = None) -> Path:
        dst = self.genome_dir(version)
        if dst.exists():
            raise FileExistsError(dst)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        manifest_p = dst / "manifest.json"
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        manifest.update({"version": version, "parent": parent, "description": description, "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        manifest_p.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if quality is not None:
            self.write_quality(version, {"version": version, "parent": parent, "description": description, **quality})
        # a new version becomes HEAD (a pinned rollback is superseded by the round that built on it)
        (self.root / "HEAD").write_text(version + "\n", encoding="utf-8")
        self.write_genome_index()
        return dst

    # quality record per version: what the dev / core / protect metrics were when it was accepted,
    # so every version can be compared and rolled back to without re-running anything
    def write_quality(self, version: str, data: dict[str, Any]) -> Path:
        p = self.genome_dir(version) / "QUALITY.json"
        p.write_text(json.dumps({"written_at": time.strftime("%Y-%m-%dT%H:%M:%S"), **data}, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        self.write_genome_index()
        return p

    def quality(self, version: str) -> dict[str, Any] | None:
        p = self.genome_dir(version) / "QUALITY.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def write_genome_index(self) -> Path:
        head = self.current_genome()
        lines = [
            "# Genomes (every accepted version; nothing is ever deleted)",
            "",
            f"HEAD = `{head}` (the version the next round starts from; `duplexagent rsi rollback gN --archive <dir>` moves it).",
            "Per version: `genomes/gN/manifest.json` (lineage, modules), `genomes/gN/QUALITY.json` (metrics at acceptance),",
            "`rounds/rNNN/candidates/<id>/diff.md` (what changed vs the parent).",
            "",
            "| version | parent | round | level | candidate | modules | obj dev before -> after | obj core after | gate B | causes after (perfect) | description |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for v in self.genome_versions():
            m = json.loads((self.genome_dir(v) / "manifest.json").read_text(encoding="utf-8"))
            q = self.quality(v) or {}
            causes = (q.get("causes_after") or {}).get("perfect") or next(iter((q.get("causes_after") or {}).values()), {})
            causes_s = ", ".join(f"{k}:{n}" for k, n in sorted(causes.items(), key=lambda kv: -kv[1]) if k != "none")[:80]
            obj = f"{q.get('objective_dev_before', '')} -> {q.get('objective_dev_after', '')}" if q.get("objective_dev_after") is not None else str(q.get("objective_dev_before", ""))
            mark = " **HEAD**" if v == head else ""
            lines.append(f"| {v}{mark} | {m.get('parent') or ''} | {q.get('round', '')} | {q.get('level', '')} | {q.get('candidate', '')} | {'+'.join(q.get('modules') or [])} | {obj} | {q.get('objective_core_after', '')} | {q.get('gate_b', '')} | {causes_s} | {(m.get('description') or '')[:90]} |")
        out = self.root / "GENOMES.md"
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out

    def next_version(self) -> str:
        # numbered after the *latest* version, not HEAD: a round run from a rolled-back HEAD
        # must never overwrite a later version (lineage is in manifest.parent)
        vs = self.genome_versions()
        return "g1" if not vs else f"g{int(vs[-1][1:]) + 1}"

    # ------------------------------------------------------------------ #
    # rounds
    # ------------------------------------------------------------------ #
    def round_dir(self, n: int) -> Path:
        d = self.root / "rounds" / f"r{n:03d}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def rounds(self) -> list[int]:
        return sorted(int(p.name[1:]) for p in (self.root / "rounds").iterdir() if p.is_dir() and p.name[1:].isdigit())

    def next_round(self) -> int:
        rs = self.rounds()
        return (rs[-1] + 1) if rs else 1

    def write_json(self, path: Path, obj: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")

    def read_json(self, path: Path, default: Any = None) -> Any:
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ #
    # pools
    # ------------------------------------------------------------------ #
    def pool_path(self, split: str) -> Path:
        return self.root / "pools" / f"{split}.jsonl"

    def load_pool(self, split: str) -> list[Scenario]:
        p = self.pool_path(split)
        return load_scenarios(p) if p.exists() else []

    def save_pool(self, split: str, scenarios: Iterable[Scenario]) -> None:
        save_scenarios(scenarios, self.pool_path(split))

    def save_pool_to(self, path: Path, scenarios: Iterable[Scenario]) -> None:
        """A scenario list that is not one of the splits (e.g. a round's curated pool)."""
        save_scenarios(scenarios, path)

    def append_pool(self, split: str, scenarios: Iterable[Scenario]) -> int:
        cur = self.load_pool(split)
        seen = {s.content_hash() for s in cur}
        new = [s for s in scenarios if s.content_hash() not in seen]
        self.save_pool(split, cur + new)
        return len(new)

    def known_hashes(self) -> set[str]:
        out: set[str] = set()
        for split in ("dev", "protect", "sealed"):
            out |= {s.content_hash() for s in self.load_pool(split)}
        return out

    # ------------------------------------------------------------------ #
    # ledger
    # ------------------------------------------------------------------ #
    def ledger_append(self, row: dict[str, Any]) -> None:
        with (self.root / "ledger.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}, ensure_ascii=False, default=str) + "\n")

    def ledger(self) -> list[dict[str, Any]]:
        p = self.root / "ledger.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    # ------------------------------------------------------------------ #
    # experience: every candidate ever tried, with reason + diff + verdicts
    # ------------------------------------------------------------------ #
    def experience_append(self, row: dict[str, Any]) -> None:
        with (self.root / "experience.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}, ensure_ascii=False, default=str) + "\n")

    def experience(self) -> list[dict[str, Any]]:
        p = self.root / "experience.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    def write_experience_index(self) -> Path:
        """Compact table of all attempts plus where the full artefacts live. This
        is the first file a proposer reads; the details (diff.md, rationale.md,
        execute.json, gateA.json, traces) are one ``cat``/``grep`` away."""
        rows = self.experience()
        lines = [
            "# Experience (all candidates, all rounds)",
            "",
            "Each row is one candidate. `Δobj` is the dev objective after minus before. Full artefacts per candidate:",
            "`rounds/rNNN/candidates/<id>/{patch.json, rationale.md, diff.md, execute.json, gateA.json, genome/}`;",
            "failing traces of the round: `rounds/rNNN/traces/`. Gate B (sealed) reports PASS/FAIL only.",
            "",
            "Useful greps: `grep -l FAIL rounds/*/candidates/*/gateA.json`, `grep -h hypothesis rounds/*/candidates/*/patch.json`,",
            "`grep -rn '<config key>' rounds/*/candidates/*/diff.md` (has this knob been tried?).",
            "",
            "`paired` = scenarios fixed / broken on the same pool (the gate judges this, not Δobj).",
            "`claimed Δ` = change in the signatures the candidate named in `addresses`; `moved` = the signatures that actually",
            "changed most (negative = fewer failures). A candidate that fixed rows it did not name is still a fix - read `moved`.",
            "",
            "| round | candidate | modules | verdict | paired w/l (net) | Δobj | claimed Δ | moved | change |",
            "|---|---|---|---|---|---|---|---|---|",
        ]

        def _moved(r: dict[str, Any]) -> str:
            mv = r.get("moved")
            if isinstance(mv, dict) and mv:
                items = sorted(mv.items(), key=lambda kv: kv[1])
                return ", ".join(f"{k.split('|')[0]}/{k.split('|')[-1]} {v:+d}" for k, v in items[:3] + [kv for kv in items[-2:] if kv[1] > 0])
            imp, reg = r.get("improved") or [], r.get("regressed") or []
            if imp or reg:
                return ", ".join([f"{k.split('|')[0]}/{k.split('|')[-1]} -" for k in imp[:3]] + [f"{k.split('|')[0]}/{k.split('|')[-1]} +" for k in reg[:2]])
            return ""

        for r in rows:
            d_obj = "" if r.get("objective_after") is None or r.get("objective_before") is None else f"{r['objective_after'] - r['objective_before']:+.4f}"
            p = r.get("paired") or {}
            paired = f"{p.get('wins')}/{p.get('losses')} ({p.get('net'):+d})" if p.get("net") is not None else ""
            claimed = f"{r['addressed_delta']:+d}" if r.get("addressed_delta") is not None else ""
            lines.append(f"| r{int(r.get('round', 0)):03d} | {r.get('candidate', '')} | {'+'.join(r.get('modules', []) or [r.get('module', '')])} | {r.get('verdict', '')} | {paired} | {d_obj} | {claimed} | {_moved(r).replace('|', '/')} | {str(r.get('change_summary', ''))[:90].replace('|', '/')} |")
        # what has been tried per module / per target: a quick map for the next proposer
        by_target: dict[str, list[str]] = {}
        for r in rows:
            by_target.setdefault(str(r.get("target", "")), []).append(f"{r.get('candidate')}={r.get('verdict')}")
        if by_target:
            lines += ["", "## Attempts per target signature", ""]
            for k, v in by_target.items():
                lines.append(f"- `{k}`: {', '.join(v)}")
        out = self.root / "EXPERIENCE.md"
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out

    # ------------------------------------------------------------------ #
    # visibility firewall
    # ------------------------------------------------------------------ #
    def is_visible(self, path: Path) -> bool:
        rel = path.relative_to(self.root).parts
        if any(part in SEALED_DIRS for part in rel):
            return False
        if rel and rel[0] == "pools" and rel[-1] in SEALED_FILES:
            return False
        return True

    def visible_paths(self) -> list[Path]:
        return [p for p in sorted(self.root.rglob("*")) if p.is_file() and self.is_visible(p)]

    def write_visible_index(self) -> Path:
        lines = ["# Visible archive", "", "Everything listed here may be read by the proposer. `pools/protect.jsonl`, `pools/sealed.jsonl` and any `_sealed/` directory are never visible; gate B reports PASS/FAIL only.", ""]
        for p in self.visible_paths():
            if p.name == "VISIBLE.md":
                continue
            lines.append(f"- {p.relative_to(self.root)}")
        out = self.root / "VISIBLE.md"
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out
