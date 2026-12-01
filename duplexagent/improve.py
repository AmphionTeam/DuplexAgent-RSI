"""Turn one live session trace into an edit request for a coding agent, then apply its patch.

The improvement path for a single conversation that went wrong, without pools or gates:
the request carries a reading of the trace (tasks, decisions, flagged rows), the decision
rows themselves, and copies of the editable surfaces. The agent answers with one
``patch.json``; ``apply`` validates it (decision surfaces strictly) and writes a genome copy.
For a measured change, use ``duplexagent rsi`` instead.

    python -m duplexagent.improve
    python -m duplexagent.improve apply runs/improve/<id>/patch.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from duplexagent import tracing
from duplexagent.harness import QWEN_REALTIME_GENOME, load_harness
from duplexagent.rsi.patch import CandidatePatch, apply_patch, validate_patch

_REPO = Path(__file__).resolve().parent.parent
_SURFACES = (
    "policy/instructions.md",
    "policy/session.json",
    "intake/decisions.json",
    "worker/decisions.json",
    "worker/instructions.md",
    "stage/questions.json",
    "hold/config.json",
    "deliver/config.json",
    "memory/config.json",
    "conductor/config.json",
)


def _latest_trace(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    files = sorted(root.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def _excerpt(trace: Path, limit: int = 80) -> str:
    keep = []
    for line in trace.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        stream = row.get("stream")
        kind = row.get("kind")
        if kind in {"user_transcript", "agent_transcript"} and not row.get("final"):
            continue
        if stream in {"task", "jev", "demo", "module", "worker", "guard"} or kind in {
            "user_transcript",
            "agent_transcript",
            "agent_handoff",
            "handoff_result",
            "inject_context",
            "session_error",
        }:
            keep.append(line)
    shown = keep[-limit:]
    return "\n".join(shown) if shown else "(no harness rows in this trace)"


def bundle(trace: Path | None, genome: Path, out: Path | None) -> Path:
    harness = load_harness(genome)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = out or (_REPO / "runs" / "improve" / stamp)
    surfaces = dest / "surfaces"
    surfaces.mkdir(parents=True, exist_ok=True)
    copied = []
    for rel in _SURFACES:
        src = genome / rel
        if not src.is_file():
            continue
        target = surfaces / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied.append(rel)
    if trace is not None and trace.is_file():
        shutil.copy2(trace, dest / "trace.jsonl")
        excerpt = _excerpt(trace)
        trace_name = trace.name
        reading = tracing.render_summary(tracing.summary(tracing.load(trace)))
    else:
        excerpt = "(no trace yet — talk to the demo first, then run this again)"
        trace_name = ""
        reading = "(no trace)"
    request = f"""# Harness edit request

Genome `{harness.genome.version}` at `{genome}`. `EDITOR.md` in this directory is the
contract: what a decision surface is, how to read a `jev` row, the `decision_edit` op,
and the frozen principles. Read it first.

Edit target: the copies under `surfaces/`. Answer with `patch.json` in this directory.

{chr(10).join(f"- `{rel}`" for rel in copied)}

## Reading of the trace

Source: `{trace_name or "none"}` (the full file is `trace.jsonl` when one was copied;
`duplexagent trace trace.jsonl --task <id>` follows one task).

```
{reading}
```

## Rows

Final transcripts, calls, module outputs, decisions (`jev`), ledger and worker rows.

```jsonl
{excerpt}
```

## patch.json

One candidate. Prefer `decision_edit` for a decision surface and `json_merge` for a
config; `write` replaces a whole file. Paths are relative to the genome root.

```json
{{
  "candidate_id": "{stamp}",
  "module": "intake",
  "target_signature": "live-trace",
  "ops": [
    {{"op": "decision_edit", "path": "intake/decisions.json", "decision": "control",
      "edit": {{"add_examples": [{{"state": "<state from a jev row>", "answer": "cancel"}}]}}}}
  ],
  "failure_analysis": "",
  "hypothesis": "",
  "change_summary": "",
  "expected_gain": "",
  "risks": "",
  "proposer": "coding-agent"
}}
```

Apply with:

```bash
python -m duplexagent.improve apply {dest}/patch.json
```
"""
    (dest / "REQUEST.md").write_text(request, encoding="utf-8")
    editor = Path(__file__).resolve().parent / "rsi" / "harness_editor" / "EDITOR.md"
    if editor.is_file():
        shutil.copy2(editor, dest / "EDITOR.md")
    print(dest)
    return dest


def apply(patch_path: Path, genome: Path, install: bool) -> Path:
    patch = CandidatePatch.model_validate_json(patch_path.read_text(encoding="utf-8"))
    verdict = validate_patch(patch, genome)
    if not verdict.ok:
        raise SystemExit("patch rejected:\n- " + "\n- ".join(verdict.errors))
    out = patch_path.parent / "genome"
    apply_patch(patch, genome, out)
    load_harness(out)
    print(out)
    if install:
        for path in out.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                rel = path.relative_to(out)
                dest = genome / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
        print(f"installed into {genome}")
    return out


def main() -> None:
    # the traces bundled by default are the demo's, so the default genome is the one the demo runs
    demo_genome = Path(os.environ.get("DUPLEXAGENT_QDEMO_GENOME") or QWEN_REALTIME_GENOME)
    ap = argparse.ArgumentParser(description="Bundle a live trace for a coding agent, or apply its patch.")
    sub = ap.add_subparsers(dest="cmd")
    bund = sub.add_parser("bundle", help="write runs/improve/<id> from the latest trace (default)")
    bund.add_argument("--trace", type=Path, default=None, help="trace to bundle (default: the newest under runs/demo_qwen/traces)")
    bund.add_argument("--genome", type=Path, default=demo_genome, help="the genome the trace ran with (default: the demo's)")
    bund.add_argument("--out", type=Path, default=None)
    appl = sub.add_parser("apply", help="validate patch.json and write a genome copy")
    appl.add_argument("patch", type=Path)
    appl.add_argument("--genome", type=Path, default=demo_genome, help="the genome the patch was written against (default: the demo's)")
    appl.add_argument("--install", action="store_true", help="copy the candidate onto the source genome")
    args = ap.parse_args()
    if args.cmd == "apply":
        apply(args.patch, args.genome, args.install)
        return
    trace = getattr(args, "trace", None)
    genome = getattr(args, "genome", demo_genome)
    out = getattr(args, "out", None)
    if trace is None:
        trace = _latest_trace(_REPO / "runs" / "demo_qwen" / "traces")
    bundle(trace, genome, out)


if __name__ == "__main__":
    main()
