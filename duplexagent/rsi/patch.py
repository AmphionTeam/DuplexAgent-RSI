"""Typed candidate patches.

The Harness Editor (``proposer`` on the patch) never edits the incumbent in
place. It emits a ``CandidatePatch``: a
primary target module, a list of file operations over the genome's declared
surfaces, and a reasoning record. ``apply_patch`` materialises it into a fresh
genome directory and ``validate_patch`` enforces the contract *before* any
evaluation:

  * every path must be a declared surface of *some* module
    (``manifest.modules[<m>].data`` / ``.code``); a candidate may touch several
    modules at once. The archive keeps the reason and the diff for every attempt.
    Attribution comes from the per-module diff, not from a one-module rule.
  * JSON files must parse (and ``tools.json`` / ``result_schema.json`` must be
    well-formed tool / JSON-schema documents)
  * a ``<module>/decisions.json`` must load strictly after the patch: known
    decision ids, a state template over fields the module supplies, answers the
    code can act on, gates in range, fallback rules that compile

Decision surfaces have their own op, ``decision_edit``, so a patch states which
part of which decision it changes (the state, the prompt, a criterion, the worked
examples, the gate, the fallback rules) and the archived diff shows only that:

    {"op": "decision_edit", "path": "intake/decisions.json", "decision": "control",
     "edit": {"add_examples": [{"state": "scrap it", "answer": "cancel"}],
              "set": {"min_confidence": 0.35}}}
  * code overrides must compile and define a subclass of the owning module's base
  * size limits, no secrets, no benchmark tokens (P6)
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from duplexagent.harness.base import MODULES

MAX_FILE_BYTES = 64 * 1024
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{16,}|api[_-]?key\s*[:=]\s*['\"][^'\"]{12,})", re.I)
_LEAK_RE = re.compile(r"(objective_contains|expected_path|terminal_cause|mcq_letter|protect\.jsonl|sealed\.jsonl)", re.I)


class FileOp(BaseModel):
    op: Literal["write", "delete", "json_merge", "decision_edit"]
    path: str  # relative to the genome root, e.g. "intake/config.json" or "code/intake.py"
    content: str = ""  # for write
    merge: dict[str, Any] = Field(default_factory=dict)  # for json_merge (shallow, None deletes a key)
    decision: str = ""  # for decision_edit: the decision's name inside the file ("control")
    edit: dict[str, Any] = Field(default_factory=dict)  # for decision_edit (duplexagent.decisions.edit)


def _is_decisions_file(rel: str) -> bool:
    return rel.endswith("/decisions.json")


def _current_text(base_genome: Path, rel: str, pending: dict[str, str | None]) -> str | None:
    """The file as earlier ops of the same patch left it (None: absent), so ops on one file compose."""
    if rel in pending:
        return pending[rel]
    base_p = base_genome / rel
    return base_p.read_text(encoding="utf-8") if base_p.exists() else None


def _decision_edit_text(base_genome: Path, rel: str, op: "FileOp", pending: dict[str, str | None]) -> str:
    """The file after this op."""
    from duplexagent.decisions.edit import apply_decision_edit

    text = _current_text(base_genome, rel, pending)
    doc = json.loads(text) if text is not None else None
    return json.dumps(apply_decision_edit(doc, op.decision, op.edit), indent=2, ensure_ascii=False)


class CandidatePatch(BaseModel):
    candidate_id: str
    module: str  # primary module (the diagnosis target); ops may also touch other modules' surfaces
    ops: list[FileOp]
    # reasoning record (archived; read by later proposers)
    failure_analysis: str = ""
    hypothesis: str = ""
    change_summary: str = ""
    expected_gain: str = ""
    risks: str = ""
    target_signature: str = ""  # cause|module|dynamic this patch addresses ("*|*|*" in a global round)
    addresses: list[str] = Field(default_factory=list)  # global rounds: every signature key the patch claims to move
    proposer: str = ""  # identifier of the proposer that produced the patch


@dataclass
class ValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    touched: list[str] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)  # every module whose surfaces the patch touches


def allowed_paths(manifest: dict[str, Any], module: str) -> list[str]:
    mod = manifest["modules"][module]
    return list(mod.get("data", [])) + list(mod.get("code", []))


def _path_allowed(rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, pat) or rel == pat for pat in patterns)


def _rel(path: str) -> str:
    """The genome-relative form of an op path; validation and application both use it."""
    return path.replace("\\", "/").lstrip("/")


def owning_module(manifest: dict[str, Any], rel: str) -> str | None:
    """Which module declares ``rel`` as a surface (None if no module does)."""
    for name in manifest.get("modules", {}):
        if _path_allowed(rel, allowed_paths(manifest, name)):
            return name
    return None


def patch_modules(patch: CandidatePatch, manifest: dict[str, Any]) -> list[str]:
    """Modules touched by the patch, primary first."""
    mods: list[str] = []
    for op in patch.ops:
        m = owning_module(manifest, _rel(op.path))
        if m and m not in mods:
            mods.append(m)
    if patch.module in mods:  # primary first, but only when it is actually touched
        mods.remove(patch.module)
        return [patch.module] + mods
    return mods


def validate_patch(patch: CandidatePatch, base_genome: Path) -> ValidationResult:
    res = ValidationResult(ok=True)
    manifest = json.loads((base_genome / "manifest.json").read_text(encoding="utf-8"))
    if patch.module not in MODULES:
        res.ok = False
        res.errors.append(f"unknown module {patch.module}")
        return res
    if not patch.ops:
        res.ok = False
        res.errors.append("empty patch")
    protected = manifest.get("protected", [])
    pending: dict[str, str | None] = {}  # files as edited so far by this patch (None: deleted)
    for op in patch.ops:
        rel = _rel(op.path)
        if ".." in rel.split("/"):
            res.ok = False
            res.errors.append(f"path escape: {rel}")
            continue
        if any(fnmatch.fnmatch(rel, p) for p in protected):
            res.ok = False
            res.errors.append(f"protected path: {rel}")
            continue
        owner = owning_module(manifest, rel)
        if owner is None:
            res.ok = False
            res.errors.append(f"path {rel} is not a declared surface of any module (see manifest.modules.*.data|code)")
            continue
        if owner not in res.modules:
            res.modules.append(owner)
        res.touched.append(rel)
        if op.op == "delete":
            pending[rel] = None
            if rel.startswith("code/"):
                continue  # deleting an override = revert to package default
            if rel.endswith("config.json") or rel.endswith("manifest.json"):
                res.ok = False
                res.errors.append(f"cannot delete {rel}")
            continue
        content = op.content
        if op.op == "decision_edit":
            if not _is_decisions_file(rel):
                res.ok = False
                res.errors.append(f"{rel}: decision_edit applies only to <module>/decisions.json")
                continue
            try:
                content = _decision_edit_text(base_genome, rel, op, pending)
            except Exception as exc:  # noqa: BLE001 - SpecError, bad JSON in the base file
                res.ok = False
                res.errors.append(f"{rel}: {exc}")
                continue
        if op.op == "json_merge":
            if not rel.endswith(".json"):
                res.ok = False
                res.errors.append(f"{rel}: json_merge applies only to .json files (use write)")
                continue
            try:
                text = _current_text(base_genome, rel, pending)
                base_obj = json.loads(text) if text is not None else {}
            except Exception as exc:  # noqa: BLE001
                res.ok = False
                res.errors.append(f"{rel}: json_merge base is not valid JSON ({exc})")
                continue
            if not isinstance(base_obj, dict):
                res.ok = False
                res.errors.append(f"{rel}: json_merge needs a JSON object, the file holds {type(base_obj).__name__}")
                continue
            merged = {**base_obj, **{k: v for k, v in op.merge.items() if v is not None}}
            for k, v in op.merge.items():
                if v is None:
                    merged.pop(k, None)
            content = json.dumps(merged, indent=2, ensure_ascii=False)
        pending[rel] = content
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            res.ok = False
            res.errors.append(f"{rel}: exceeds {MAX_FILE_BYTES} bytes")
        if _SECRET_RE.search(content):
            res.ok = False
            res.errors.append(f"{rel}: looks like it contains a secret")
        if _LEAK_RE.search(content) and not rel.startswith("code/"):
            res.ok = False
            res.errors.append(f"{rel}: contains benchmark/expectation tokens (P6)")
        if rel.endswith(".json"):
            try:
                obj = json.loads(content)
            except Exception as exc:
                res.ok = False
                res.errors.append(f"{rel}: invalid JSON ({exc})")
                continue
            if rel.endswith("tools.json"):
                _check_tools(obj, rel, res)
            if _is_decisions_file(rel):
                from duplexagent.decisions import validate_decisions_file

                for problem in validate_decisions_file(owner, content):
                    res.ok = False
                    res.errors.append(f"{rel}: {problem}")
        elif rel.endswith(".jsonl"):
            for i, line in enumerate(content.splitlines()):
                if line.strip():
                    try:
                        json.loads(line)
                    except Exception as exc:
                        res.ok = False
                        res.errors.append(f"{rel}:{i + 1}: invalid JSONL ({exc})")
                        break
        elif rel.startswith("code/") and rel.endswith(".py"):
            _check_code(content, owner, rel, res)
    # locked modules (rsi.locks): every surface of a locked module is read-only until the loop
    # unlocks it in the manifest (a new genome version); enabling it is what the lock is for
    locks = manifest.get("locks") or {}
    for m in res.modules:
        if m in ("assist",) and not bool((locks.get(m) or {}).get("unlocked")):
            res.ok = False
            res.errors.append(f"module {m} is locked: it may be edited/enabled only after rule ASSIST_UNLOCK fires (3 consecutive failed live rounds on missed_delegation|policy); see rsi/locks.py")
    return res


def _check_tools(obj: Any, rel: str, res: ValidationResult) -> None:
    tools = obj.get("tools") if isinstance(obj, dict) else obj
    if not isinstance(tools, list) or not tools:
        res.ok = False
        res.errors.append(f"{rel}: 'tools' must be a non-empty list")
        return
    names = set()
    for t in tools:
        name = t.get("name") or (t.get("function") or {}).get("name")
        if not name:
            res.ok = False
            res.errors.append(f"{rel}: tool without name")
        names.add(name)
    if not names & {"spawn_task", "delegate", "do_task", "spawn_work"}:
        res.ok = False
        res.errors.append(f"{rel}: no delegation tool left (P1 requires a frontend handoff tool)")


def _check_code(content: str, module: str, rel: str, res: ValidationResult) -> None:
    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        res.ok = False
        res.errors.append(f"{rel}: syntax error {exc}")
        return
    base_name = {"policy": "PolicyModule", "intake": "IntakeModule", "hold": "HoldModule", "worker": "WorkerModule", "deliver": "DeliverModule", "memory": "MemoryModule", "assist": "AssistModule", "conductor": "ConductorModule"}.get(module)
    if base_name is None:
        res.ok = False
        res.errors.append(f"{rel}: code surface of unknown module {module!r}")
        return
    default_cls = module.capitalize()
    # names (incl. aliases) imported from the harness package that may serve as a base
    harness_names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("duplexagent.harness"):
            for a in n.names:
                if a.name in (base_name, default_cls):
                    harness_names.add(a.asname or a.name)
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]

    def _is_base(b: ast.expr) -> bool:
        if isinstance(b, ast.Name):
            return b.id in harness_names or b.id in (base_name, default_cls)
        if isinstance(b, ast.Attribute):
            return b.attr in (base_name, default_cls)
        return False

    if not any(any(_is_base(b) for b in c.bases) for c in classes):
        res.ok = False
        res.errors.append(f"{rel}: must define a subclass of {base_name} (or of the default {default_cls} class)")
    banned = {"subprocess", "socket", "os.system", "shutil.rmtree", "open(", "__import__", "eval(", "exec("}
    for tok in banned:
        if tok in content and not (tok == "open(" and "genome" in content and "read_text" in content):
            res.ok = False
            res.errors.append(f"{rel}: forbidden construct {tok!r} in a harness module")
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            mod = n.module if isinstance(n, ast.ImportFrom) else ",".join(a.name for a in n.names)
            if mod and (mod.startswith("duplexagent.sim") or mod.startswith("duplexagent.rsi")):
                res.ok = False
                res.errors.append(f"{rel}: harness code may not import {mod}")


def apply_patch(patch: CandidatePatch, base_genome: Path, out_dir: Path) -> Path:
    """Copy the base genome to ``out_dir`` and apply the ops. Caller validates first."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(base_genome, out_dir, ignore=shutil.ignore_patterns("__pycache__"))
    for op in patch.ops:
        p = out_dir / _rel(op.path)
        if op.op == "delete":
            if p.exists():
                p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        if op.op == "decision_edit":
            from duplexagent.decisions.edit import apply_decision_edit

            doc = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
            p.write_text(json.dumps(apply_decision_edit(doc, op.decision, op.edit), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            continue
        if op.op == "json_merge":
            base_obj = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            merged = dict(base_obj)
            for k, v in op.merge.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            p.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            p.write_text(op.content if op.content.endswith("\n") else op.content + "\n", encoding="utf-8")
    man_p = out_dir / "manifest.json"
    man = json.loads(man_p.read_text(encoding="utf-8"))
    man["candidate"] = patch.candidate_id
    man["candidate_module"] = patch.module
    man["candidate_modules"] = patch_modules(patch, man)
    man_p.write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_dir


def unified_diff(base_genome: Path, cand_genome: Path, *, context: int = 3) -> str:
    """Text diff of every changed surface (the archive's ``diff.md`` body).
    Binary / very large files fall back to a one-line note."""
    import difflib

    chunks: list[str] = []
    for entry in diff_summary(base_genome, cand_genome):
        rel = entry["path"]
        a, b = base_genome / rel, cand_genome / rel
        try:
            a_lines = a.read_text(encoding="utf-8").splitlines(keepends=True) if a.exists() else []
            b_lines = b.read_text(encoding="utf-8").splitlines(keepends=True) if b.exists() else []
        except UnicodeDecodeError:
            chunks.append(f"--- {rel} ({entry['change']}, binary)\n")
            continue
        if len(a_lines) + len(b_lines) > 4000:
            chunks.append(f"--- {rel} ({entry['change']}, {len(a_lines)} -> {len(b_lines)} lines; too large to inline)\n")
            continue
        chunks.append("".join(difflib.unified_diff(a_lines, b_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}", n=context)))
    return "".join(chunks)


def diff_summary(base_genome: Path, cand_genome: Path) -> list[dict[str, Any]]:
    """Cheap file-level diff for the archive."""
    out = []
    files = {p.relative_to(base_genome) for p in base_genome.rglob("*") if p.is_file()} | {p.relative_to(cand_genome) for p in cand_genome.rglob("*") if p.is_file()}
    for rel in sorted(files):
        a, b = base_genome / rel, cand_genome / rel
        if not a.exists():
            out.append({"path": str(rel), "change": "added", "bytes": b.stat().st_size})
        elif not b.exists():
            out.append({"path": str(rel), "change": "deleted"})
        elif a.read_bytes() != b.read_bytes():
            out.append({"path": str(rel), "change": "modified", "bytes_before": a.stat().st_size, "bytes_after": b.stat().st_size})
    return [o for o in out if o["path"] != "manifest.json"]
