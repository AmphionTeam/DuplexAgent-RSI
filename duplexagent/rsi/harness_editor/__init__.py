"""Harness Editor (``HarnessEditor``): a candidate patch for one diagnosis.

Three implementations share one interface:

* :class:`LLMEditor`       calls a coding LLM (OpenAI-compatible chat API) with
                              ``EDITOR.md`` + module surfaces + diagnosis + a
                              digest of the visible archive; parses JSON patches.
* :class:`DirectoryEditor` an external coding agent: the loop writes
                              ``request.md`` into the round directory and
                              collects ``candidates/*/patch.json``.
* :class:`HeuristicEditor` rule-of-thumb candidates for the known signature
                              vocabulary. Used for tests, for rounds without API
                              access, and as the *non-learned baseline* in
                              ablations. It only knows the failure vocabulary,
                              not the scenarios.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from duplexagent.rsi.repair_archive import RepairArchive
from duplexagent.rsi.observe import Diagnosis, Observation
from duplexagent.rsi.patch import CandidatePatch, FileOp

EDITOR_MD = Path(__file__).resolve().parent / "EDITOR.md"


@dataclass
class EditorContext:
    round_no: int
    archive: RepairArchive
    genome_dir: Path
    observation: Observation
    diagnosis: Diagnosis
    n_candidates: int = 3
    feedback: list[dict[str, Any]] | None = None  # prior attempts this round (gate failures) for refine loops


ROUND_NOTE = (
    "Live speech frontend and real backend. Policy (including `policy/session.json`), intake, hold, "
    "worker, deliver, memory and the conductor hooks can all move the trace. Each candidate costs a live run."
)
SIM_NOTE = (
    "Simulated round ({level}). The frontend is a scripted model and the backend a mock, so the "
    "trace moves with intake, hold, worker, deliver, memory and the conductor hooks; Policy text does not move a "
    "scripted frontend and `policy` signatures are left out of the table. Decisions were answered by the `{decider}` "
    "decider. `lexical` is an offline stand-in, not a model: it answers only when a phrase quoted in an answer's "
    "criterion occurs in the state, or a worked example (nearly) matches it, and abstains otherwise. On a genome "
    "without quoted phrases or examples it abstains on almost every ask, so the round measures the declared fallbacks "
    "plus whatever examples exist; the 'Decisions on this pool' table shows how often it answered. `replay` answers "
    "from a recorded cassette of real JEV calls and falls back on a miss; `jev` asks the service; `off` uses only the "
    "declared fallbacks. What a candidate proves here is the mechanism. Wording changes to `instructions` and "
    "`criteria` can only be judged with `jev` or `replay`; re-check a retained genome there, and on the live level, "
    "before shipping it."
)


def round_note() -> str:
    """The note that opens a request: which level the evidence came from and what can move it."""
    from duplexagent.rsi.levels import current_level

    lvl = current_level()
    if lvl.name == "live":
        return ROUND_NOTE
    return SIM_NOTE.format(level=lvl.describe(), decider=lvl.decider)


def _decision_section(ctx: "EditorContext") -> list[str]:
    """Per-decision statistics of the observed pool (who answered, how often the model's answer
    was kept, what it saw on failing runs). The table an editor reads before touching a
    ``decisions.json``."""
    from duplexagent.rsi.decision_report import render_md

    try:
        report = ctx.observation.decision_report()
    except Exception:
        return []
    if not report:
        return []
    return ["", "## Decisions on this pool", "", render_md(report)]
ORCHESTRATION_NOTE = """## Orchestration surfaces (always editable, whatever the failing modules)

Two surfaces reach behaviour that prompt text cannot:

- `policy/session.json` -> `Policy.session_params`: what the *frontend session* is configured with.
  Realtime session dialects honour `turn_detection` {`type`: server_vad | smart_turn |
  semantic_vad, `threshold`, `prefix_padding_ms`, `silence_duration_ms`, `eagerness`, `create_response`,
  `interrupt_response`}, `voice`, `input_audio_transcription`, `handoff_response` {`instructions`,
  `tool_choice`} = the `response.create` the adapter sends after every tool output (the receipt
  narration: this is where a frontend that re-delegates or over-talks after a receipt is steered),
  `result_response` {`instructions`, `tool_choice`} = the `response.create` after a result injection
  (the narration of `[TASK RESULT]`; when unset, the adapter's default request is used). A `by_frontend.<name>` block
  overrides per frontend. Unknown keys are dropped and traced as `session_params_rejected`.
- `conductor/config.json` + `code/conductor.py` -> `Conductor` (subclass `duplexagent.harness.conductor.Conductor`):
  an add-on to Deliver, outside the six modules. The engine's orchestration hooks at re-entry.
  `after_receipt` / `after_progress` / `after_delivery` return the
  commands sent after those payloads (speech requests, extra context); `delivery_watch_ms` +
  `on_delivery_silent` handle a delivered result the frontend never voiced (a nudge: `request_response`
  or a re-injection with its own narration instruction); `on_frontend_event` sees every frontend
  event. Hooks return `FrontendCommand`s (`request_response`, `inject_context`, `handoff_result` on a
  call the frontend opened); `interrupt` is a P2 violation and a hook can never open a task (P1).
  The defaults are the engine's historical behaviour - an empty config changes nothing.

Look at the trace excerpts for `command` rows (`origin`) and the frontend's reaction to them before
deciding whether a failure is content (instructions, receipt, result text) or orchestration (what was
requested, when, and whether the frontend was asked at all)."""
ASSIST_NOTE = (
    "The target module is `assist`, an add-on to Policy (not one of the six modules), unlocked because three consecutive live rounds could not move "
    "missed_delegation through `policy`. The `decoder_trigger` form is `assist/config.json` -> "
    "`decoder_trigger` is a positive-trigger `tool_choice` spec (`cues`, `negative_cues`, `option_letters`, `min_words`) "
    "that the frontend's own decoder applies to its own ASR; when a cue matches and the model's function head stayed idle "
    "the frontend opens a real function call (tagged `assisted=decoder_trigger`, provenance `constrained-native`), Intake "
    "binds the objective to the settled ASR, and the result rides the frontend's own slot. First candidate: `enabled: true` "
    "with the default cues. Then tune the cue regexes against the evidence: a missed_delegation whose user text matches no "
    "cue needs a cue; an extra_delegation / `assist.trigger_on_direct` on a DIRECT turn needs a narrower cue or a "
    "negative cue. Gate A rejects a candidate whose extra_delegation regresses more than the tolerance, so widen with care. "
    "You may also subclass duplexagent.harness.assist.Assist in `code/assist.py` (e.g. a smarter `trigger_spec()`), "
    "but the module may never start a task from user ASR itself: it only configures the frontend or completes a call / "
    "spoken commitment the frontend emitted. `promise_patterns` and `partial_timeout_ms` are the other two forms; "
    "on a frontend with no channel for them (`assist_channels` in the evidence) they are skipped."
)


class HarnessEditor(Protocol):
    name: str

    async def propose(self, ctx: EditorContext) -> list[CandidatePatch]: ...


# --------------------------------------------------------------------------- #
# shared: what a proposer is shown
# --------------------------------------------------------------------------- #


def module_surfaces(genome_dir: Path, module: str) -> dict[str, str]:
    manifest = json.loads((genome_dir / "manifest.json").read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    mod = manifest["modules"][module]
    for rel in mod.get("data", []):
        if "*" in rel:
            for p in sorted(genome_dir.glob(rel)):
                out[str(p.relative_to(genome_dir))] = p.read_text(encoding="utf-8")
        else:
            p = genome_dir / rel
            if p.exists():
                out[rel] = p.read_text(encoding="utf-8")
    for rel in mod.get("code", []):
        p = genome_dir / rel
        if p.exists():
            out[rel] = p.read_text(encoding="utf-8")
    default = Path(__file__).resolve().parents[2] / "harness" / f"{module}.py"
    if default.exists():
        out[f"(package default) duplexagent/harness/{module}.py"] = default.read_text(encoding="utf-8")
    return out


def archive_digest(archive: RepairArchive, *, max_rounds: int = 6) -> str:
    """Short history for the proposer: what was tried, what happened."""
    lines: list[str] = []
    for row in archive.ledger()[-max_rounds * 4 :]:
        lines.append(json.dumps({k: v for k, v in row.items() if k in ("round", "candidate", "module", "target", "gate_a", "gate_b", "verdict", "genome", "objective_before", "objective_after")}, ensure_ascii=False))
    for n in archive.rounds()[-max_rounds:]:
        rd = archive.round_dir(n)
        for cdir in sorted((rd / "candidates").glob("*")) if (rd / "candidates").exists() else []:
            pj = archive.read_json(cdir / "patch.json")
            ga = archive.read_json(cdir / "gateA.json")
            ex = archive.read_json(cdir / "execute.json")
            if pj:
                det = (ga or {}).get("detail") or {}
                p = det.get("paired") or {}
                paired = f" paired={p.get('wins')}/{p.get('losses')} net={p.get('net'):+d}" if p.get("net") is not None else ""
                moved = f" moved={det['moved']}" if det.get("moved") else ""
                lines.append(f"- r{n:03d} {pj.get('candidate_id')} [{pj.get('module')}] {pj.get('change_summary', '')[:160]} -> gateA={'PASS' if ga and ga.get('passed') else 'FAIL'}{paired} {(ga or {}).get('reasons', '')}{moved} exec_err={(ex or {}).get('error', '')}")
    return "\n".join(lines) if lines else "(empty archive)"


def genome_surface_index(genome_dir: Path) -> str:
    """One line per module: which files a patch may touch (the proposer may edit any of them)."""
    manifest = json.loads((genome_dir / "manifest.json").read_text(encoding="utf-8"))
    lines = []
    for name, mod in manifest.get("modules", {}).items():
        lines.append(f"- `{name}`: data {mod.get('data', [])}  code {mod.get('code', [])}")
    return "\n".join(lines)


GLOBAL_NOTE = """## What this round asks you to move

The table below lists *every* actionable failure signature of this round's observation, ranked
by weighted count, with a couple of failing traces each. Your job is to move the **whole
objective**:

- Read all signatures first; group them by root cause (several rows often share one mechanism,
  e.g. a receipt wording that both invites a re-fire and hides the result).
- Each candidate may touch **several modules** (any declared surface). Keep one coherent design
  per candidate, but let it address as many signatures as the evidence justifies. Span the
  candidates conservative -> bold (fix the two biggest rows -> fix every row you can explain ->
  restructure).
- In each candidate set `"addresses": ["cause|module|dynamic", ...]` - the signature keys you
  expect to shrink. Gate A reports the before/after count of each; it is not enforced.
- **Gate A** is the paired rule in the contract above (`wins > losses`, no cause
  regression, principles). Which rows moved is reported in `detail.moved` and
  `addressed_delta`, not required. The best `wins - losses` goes to **Gate B**
  (`wins >= losses` on the protect pool, which you never see).
- Do not "fix" a signature by gaming its measurement (e.g. lengthening an acknowledgement so it
  outlasts a timing window): the scorer is protected code and such tricks are reverted.
- `frontend_perception|frontend|*` rows are not listed: nothing in the genome fixes the microphone.
  Neither are **frontend ceilings** (section "What has already been tried"): signatures that
  several candidates over several rounds addressed without a retained fix, whose failing act is
  the frontend's own decision. They stay in the objective and in the win/loss count, and they are
  left out of the ranked table. Do not address them, and do not re-edit the surfaces that were
  edited for them.
- The **candidates must differ in mechanism**, not in dose: three candidates that all rewrite the
  same routing paragraph are one experiment run three times. A candidate that is the union of two
  others (c3 = c1 + c2) is rejected before it is run. Prefer: one small, surgical candidate on the
  best-evidenced harness-side signature (one `decision_edit` or one config key is ideal), one
  on a different module / signature, and only then a broader one.
"""


def _signature_table(d: Diagnosis) -> str:
    lines = ["| # | signature (cause\\|module\\|dynamic) | count | weight | families | example scenarios |", "|---|---|---|---|---|---|"]
    for i, s in enumerate(d.ranked, 1):
        fams = ", ".join(f"{k}:{v}" for k, v in sorted(s.families.items(), key=lambda kv: -kv[1])[:4])
        lines.append(f"| {i} | `{s.key}` | {s.count} | {d.weights.get(s.key, s.count):.0f} | {fams} | {', '.join(s.examples[:3])} |")
    mods = ", ".join(f"`{m}`={n}" for m, n in sorted(d.module_counts.items(), key=lambda kv: -kv[1]))
    return "\n".join(lines) + f"\n\nFailures per module: {mods}"


def build_request(ctx: EditorContext) -> str:
    d = ctx.diagnosis
    if d.scope == "global":
        return _build_global_request(ctx)
    surfaces = module_surfaces(ctx.genome_dir, d.target_module)
    parts = [EDITOR_MD.read_text(encoding="utf-8"), "", "---", f"# Round {ctx.round_no}: primary target module `{d.target_module}`", "", round_note(), "", *([ASSIST_NOTE, ""] if d.target_module == "assist" else []), f"Target signature: `{d.target_signature.key}` (count {d.target_signature.count}; families {dict(d.target_signature.families)})", "", d.rationale, "", "## Current metrics (objective per profile)"]
    for prof, m in ctx.observation.metrics.items():
        parts.append(f"- {prof}: n={m.get('n')} causes={m.get('causes')}")
    parts += ["", "## Evidence (failing traces, module-focused excerpts)", "```json", json.dumps(d.evidence[:4], indent=1, ensure_ascii=False)[:20000], "```", "", "## Current surfaces of the primary module"]
    for rel, text in surfaces.items():
        parts += [f"### {rel}", "```", text[:12000], "```"]
    parts += _decision_section(ctx)
    parts += _orchestration_section(ctx, shown={d.target_module})
    parts += ["", "## All editable surfaces (a candidate may touch several modules; the archive keeps the per-module diff)", genome_surface_index(ctx.genome_dir), f"Other modules' files: `{ctx.genome_dir}` (read them before editing).", ""]
    return _request_tail(ctx, parts)


def _build_global_request(ctx: EditorContext) -> str:
    d = ctx.diagnosis
    parts = [EDITOR_MD.read_text(encoding="utf-8"), "", "---", f"# Round {ctx.round_no}: {len(d.ranked)} actionable signatures, {d.target_signature.count} failing scenario-runs", "", round_note(), "", GLOBAL_NOTE, "", d.rationale, "", "## Current metrics (objective per profile)", f"Objective: {ctx.observation.objective()}"]
    for prof, m in ctx.observation.metrics.items():
        parts.append(f"- {prof}: n={m.get('n')} causes={m.get('causes')}")
    parts += ["", "## All actionable signatures (ranked)", _signature_table(d)]
    if "assist" in d.module_counts:
        parts += ["", ASSIST_NOTE]
    parts += ["", "## Evidence (failing traces per signature; `signature` names the row)"]
    by_sig: dict[str, list[dict[str, Any]]] = {}
    for e in d.evidence:
        by_sig.setdefault(str(e.get("signature")), []).append(e)
    budget = 36000
    for key, items in by_sig.items():
        blob = json.dumps(items, indent=1, ensure_ascii=False)
        if budget <= 0:
            parts.append(f"### `{key}` - see `archive/rounds/r{ctx.round_no:03d}/diagnose.json` (evidence budget spent)")
            continue
        parts += [f"### `{key}`", "```json", blob[:budget], "```"]
        budget -= len(blob)
    # every module that carries failures gets its surfaces inlined, most-loaded first
    parts += ["", "## Current surfaces of every module with failures (most failures first)"]
    for module in sorted(d.module_counts, key=lambda m: -d.module_counts[m]):
        try:
            surfaces = module_surfaces(ctx.genome_dir, module)
        except KeyError:
            continue
        parts.append(f"### module `{module}` ({d.module_counts[module]} failures)")
        for rel, text in surfaces.items():
            if rel.startswith("(package default)"):
                parts.append(f"- default implementation: `{rel}` (read it in `src/`)")
                continue
            parts += [f"#### {rel}", "```", text[:9000], "```"]
    parts += _decision_section(ctx)
    parts += _orchestration_section(ctx, shown=set(d.module_counts))
    parts += ["", "## All editable surfaces (a candidate may touch several modules; the archive keeps the per-module diff)", genome_surface_index(ctx.genome_dir), f"Other modules' files: `{ctx.genome_dir}` (read them before editing).", ""]
    return _request_tail(ctx, parts)


def _orchestration_section(ctx: EditorContext, *, shown: set[str]) -> list[str]:
    """Conductor and Policy.session_params have no cause of their own in CAUSE_MODULE, so a
    failure-driven surface list never shows them; a genome that declares them gets them inlined."""
    manifest = json.loads((ctx.genome_dir / "manifest.json").read_text(encoding="utf-8"))
    mods = manifest.get("modules", {})
    has_conductor = "conductor" in mods
    has_session = any(str(p).endswith("policy/session.json") for p in (mods.get("policy") or {}).get("data", []))
    if not (has_conductor or has_session):
        return []
    parts = ["", ORCHESTRATION_NOTE]
    if has_session:
        p = ctx.genome_dir / "policy" / "session.json"
        parts += ["#### policy/session.json", "```", p.read_text(encoding="utf-8") if p.exists() else "{}", "```"]
    if has_conductor and "conductor" not in shown:
        for rel, text in module_surfaces(ctx.genome_dir, "conductor").items():
            if rel.startswith("(package default)"):
                parts.append(f"- default implementation: `{rel}` (read it in `src/`)")
                continue
            parts += [f"#### {rel}", "```", text[:9000], "```"]
    return parts


def _history_section(ctx: EditorContext) -> list[str]:
    """Ceilings / stuck signatures, per-signature attempt history, and what HEAD already
    contains - the three things a proposer needs to *not* repeat the last twelve rounds."""
    from duplexagent.rsi import ceilings as _ceil

    parts: list[str] = []
    active = _ceil.load(ctx.archive)
    active = {k: v for k, v in active.items() if v.get("kind") in ("ceiling", "stuck")}
    hist = _ceil.signature_histories(ctx.archive)
    md = _ceil.render_md(active, hist)
    if md:
        parts += ["", "## What has already been tried (read before choosing what to address)", md]
    retained = [r for r in ctx.archive.ledger() if r.get("verdict") == "retained"]
    if retained:
        parts += ["### Already in HEAD (retained changes - do not re-edit these unless the evidence is *about* them)", ""]
        for r in retained[-6:]:
            exp_row = next((e for e in ctx.archive.experience() if e.get("candidate") == r.get("candidate") and e.get("verdict") == "retained"), {})
            parts.append(f"- r{int(r.get('round', 0)):03d} {r.get('candidate')} -> {r.get('new_genome')} [{'+'.join(r.get('modules') or [r.get('module', '')])}]: {str(exp_row.get('change_summary', ''))[:220]}")
        parts.append("")
    return parts


def _request_tail(ctx: EditorContext, parts: list[str]) -> str:
    d = ctx.diagnosis
    exp = ctx.archive.root / "EXPERIENCE.md"
    parts += _history_section(ctx)
    exp_text = exp.read_text(encoding="utf-8") if exp.exists() else "(no prior candidates)"
    if len(exp_text) > 9000:
        # The table is oldest-first. Show the head and the tail so recent rows are visible.
        head, tail = exp_text[:2500], exp_text[-6500:]
        exp_text = head + "\n\n... (older rows omitted; full table in the file) ...\n\n" + tail
    parts += ["", "## Experience (every prior candidate: reason, diff, verdicts)", f"Index: `{exp}`; per-candidate artefacts under `{ctx.archive.root}/rounds/rNNN/candidates/<id>/` (patch.json, rationale.md, diff.md, execute.json, gateA.json).", "", exp_text, "", "## Ledger digest", archive_digest(ctx.archive)]
    if ctx.feedback:
        parts += ["", "## Feedback on this round's earlier candidates", "```json", json.dumps(ctx.feedback, indent=1, ensure_ascii=False)[:12000 if d.scope == "global" else 6000], "```"]
    parts += ["", f"Produce {ctx.n_candidates} candidates as a JSON array of CandidatePatch objects (ids r{ctx.round_no:03d}-c1..). Output only JSON."]
    return "\n".join(parts)


# --------------------------------------------------------------------------- #


class DirectoryEditor:
    """Writes the request; reads back patches an external agent placed under
    ``rounds/rNNN/candidates/<id>/patch.json``."""

    name = "directory"

    async def propose(self, ctx: EditorContext) -> list[CandidatePatch]:
        rd = ctx.archive.round_dir(ctx.round_no)
        (rd / "request.md").write_text(build_request(ctx), encoding="utf-8")
        out: list[CandidatePatch] = []
        unread: list[str] = []
        cdir = rd / "candidates"
        if cdir.exists():
            for pj in sorted(cdir.glob("*/patch.json")):
                try:
                    out.append(CandidatePatch.model_validate_json(pj.read_text(encoding="utf-8")))
                except Exception as exc:
                    unread.append(f"{pj.relative_to(rd)}: {type(exc).__name__}: {str(exc)[:300]}")
        if unread:
            (rd / "proposer_error.txt").write_text("patch.json files that are not a CandidatePatch (skipped):\n" + "\n".join(unread) + "\n", encoding="utf-8")
        return out


class LLMEditor:
    name = "llm"

    def __init__(self, *, model: str | None = None, base_url: str | None = None, api_key: str | None = None, temperature: float = 0.4, timeout_s: float = 300.0) -> None:
        self.model = model or os.environ.get("DUPLEXAGENT_PROPOSER_MODEL") or os.environ.get("DUPLEXAGENT_BACKEND_MODEL") or "anthropic/claude-sonnet-4.5"
        self.base_url = (base_url or os.environ.get("DUPLEXAGENT_PROPOSER_BASE_URL") or os.environ.get("DUPLEXAGENT_BACKEND_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
        self.api_key = api_key or os.environ.get("DUPLEXAGENT_PROPOSER_API_KEY") or os.environ.get("DUPLEXAGENT_BACKEND_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        self._key_resolved = bool(self.api_key)
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.name = f"llm/{self.model}"

    def _ensure_key(self) -> None:
        """The proposer uses the text model's key file when no proposer key is set."""
        if self._key_resolved:
            return
        self._key_resolved = True
        if self.api_key:
            return
        from duplexagent.backends.providers import resolve_provider

        named = os.environ.get("DUPLEXAGENT_KEY_FILE", "").strip()
        key_file = named or str(Path(__file__).resolve().parents[3] / "secrets" / "openrouter.key")
        self.api_key = resolve_provider(base_url=self.base_url, key_file=key_file).api_key

    async def complete(self, request: str) -> str:
        """One chat completion (OpenAI-compatible). Overridable for tests / other providers."""
        import httpx

        self._ensure_key()
        # DeepSeek reasons by default and can exhaust the token budget before emitting JSON.
        body = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": 8000,
            "reasoning": {"enabled": False},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are the Harness Editor for Duplex-Harness-RSI, a careful systems engineer improving "
                        "a full-duplex voice-agent harness strictly within its declared genome surfaces and frozen "
                        "principles (P1-P6). Return ONLY a valid JSON array of CandidatePatch objects—no markdown "
                        "fences, no surrounding prose."
                    ),
                },
                {"role": "user", "content": request},
            ],
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_s)) as client:
            r = await client.post(f"{self.base_url}/chat/completions", headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}, json=body)
            r.raise_for_status()
            msg = ((r.json().get("choices") or [{}])[0]).get("message") or {}
            content = str(msg.get("content") or "").strip()
            if not content:
                content = str(msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
            if not content:
                raise RuntimeError(f"empty completion (message keys: {sorted(k for k in msg if k != 'reasoning')})")
            return content

    async def propose(self, ctx: EditorContext) -> list[CandidatePatch]:
        req = build_request(ctx)
        rd = ctx.archive.round_dir(ctx.round_no)
        (rd / "request.md").write_text(req, encoding="utf-8")
        try:
            if type(self).complete is LLMEditor.complete:
                self._ensure_key()
            if not self.api_key and type(self).complete is LLMEditor.complete:
                raise RuntimeError("no API key (set DUPLEXAGENT_PROPOSER_API_KEY or DUPLEXAGENT_KEY_FILE)")
            content = await self.complete(req)
        except Exception as exc:
            (rd / "proposer_error.txt").write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")
            return []
        (rd / "proposer_raw.txt").write_text(content, encoding="utf-8")
        patches = parse_patches(content, ctx.round_no, proposer=self.name, module=ctx.diagnosis.target_module, signature=ctx.diagnosis.target_signature.key)
        if patches:
            return patches
        # Some models answer with a prose plan instead of JSON; run one strict repair turn.
        repair = (
            f"{req}\n\n## Your previous reply\n{content[:2000]}\n\n"
            "Your previous reply did not contain a valid JSON array of CandidatePatch objects. "
            "Respond now with ONLY that JSON array—no prose, no explanation, and no extra keys."
        )
        try:
            content = await self.complete(repair)
        except Exception as exc:
            (rd / "proposer_error.txt").write_text(f"repair: {type(exc).__name__}: {exc}", encoding="utf-8")
            return []
        (rd / "proposer_raw_repair.txt").write_text(content, encoding="utf-8")
        patches = parse_patches(content, ctx.round_no, proposer=self.name, module=ctx.diagnosis.target_module, signature=ctx.diagnosis.target_signature.key)
        if not patches:
            (rd / "proposer_error.txt").write_text("no_parseable_patches: the reply (and one repair turn) held no JSON CandidatePatch array", encoding="utf-8")
        return patches


def parse_patches(content: str, round_no: int, *, proposer: str, module: str, signature: str) -> list[CandidatePatch]:
    text = content.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
    except Exception:
        # try to find the outermost array
        i, j = text.find("["), text.rfind("]")
        if i < 0 or j < 0:
            return []
        try:
            obj = json.loads(text[i : j + 1])
        except Exception:
            return []
    items = obj if isinstance(obj, list) else [obj]
    out: list[CandidatePatch] = []
    for k, it in enumerate(items, 1):
        if not isinstance(it, dict):
            continue
        it.setdefault("candidate_id", f"r{round_no:03d}-c{k}")
        it.setdefault("module", module)
        it.setdefault("target_signature", signature)
        it.setdefault("proposer", proposer)
        try:
            out.append(CandidatePatch.model_validate(it))
        except Exception:
            continue
    return out


# --------------------------------------------------------------------------- #


class HeuristicEditor:
    """Signature-vocabulary rules. Deliberately generic (no scenario knowledge)."""

    name = "heuristic"

    async def propose(self, ctx: EditorContext) -> list[CandidatePatch]:
        if ctx.diagnosis.scope != "global":
            return await self._propose_for(ctx, ctx.diagnosis)
        # global round: the rule book knows one signature at a time, so walk the ranked list and take
        # the first rule-based candidate of each (distinct cause|module) until the budget is spent
        from dataclasses import replace

        out: list[CandidatePatch] = []
        seen: set[str] = set()
        for s in ctx.diagnosis.ranked:
            if len(out) >= ctx.n_candidates:
                break
            ck = f"{s.cause}|{s.module}"
            if ck in seen:
                continue
            seen.add(ck)
            single = replace(ctx.diagnosis, target_module=s.module, target_signature=s, scope="single")
            cands = await self._propose_for(ctx, single)
            if cands:
                c = cands[0]
                c.candidate_id = f"r{ctx.round_no:03d}-g{len(out) + 1}"
                c.addresses = [s.key]
                out.append(c)
        return out

    # ------------------------------------------------------------------ #
    # decision surfaces
    # ------------------------------------------------------------------ #
    _CONTROL_ANSWERS = ("cancel", "replace", "refine", "status")

    def _misjudged(self, ctx: EditorContext, d: Diagnosis) -> dict[str, list[dict[str, Any]]]:
        """Asks that went wrong in the failing runs of this signature, per decision id.

        In a failing run, a user turn the exam marks as a control (cancel, replace, refine,
        status) should have been judged as that by ``intake.preempt`` (when the turn settled)
        and ``intake.control`` / ``intake.idle`` (when a call came through the wrong tool).
        Each ask on that turn's words whose final value is something else is one case:
        the state the model was shown, the answer it should have been, what happened."""
        sig = d.target_signature
        out: dict[str, list[dict[str, Any]]] = {}
        for runs in ctx.observation.runs.values():
            for r in runs:
                o = r.outcome
                if o.terminal_cause != sig.cause or o.module != sig.module:
                    continue
                if sig.dynamic != "*" and (o.dynamics[0] if o.dynamics else "single") != sig.dynamic:
                    continue
                turns = [row for row in r.trace_rows if row.get("stream") == "sim" and row.get("kind") == "user_turn" and row.get("intent") in self._CONTROL_ANSWERS]
                for turn in turns:
                    words = _norm_words(str(turn.get("text") or ""))
                    if not words:
                        continue
                    for row in r.trace_rows:
                        if row.get("stream") != "jev" or row.get("kind") != "decision" or row.get("t_ms", 0) < turn.get("t_ms", 0):
                            continue
                        did = str(row.get("decision") or "")
                        if did not in ("intake.preempt", "intake.control", "intake.idle"):
                            continue
                        state = str(row.get("state") or "")
                        if _norm_words(state) != words:
                            continue  # this ask was about other words (or a state template that carries more)
                        want = str(turn["intent"])
                        if did == "intake.idle" and want not in ("cancel", "status"):
                            continue
                        if str(row.get("value")) == want:
                            continue
                        case = {"state": state.strip(), "want": want, "got": row.get("value"), "source": row.get("source"), "reason": str(row.get("reason") or ""), "choice": row.get("choice"), "confidence": row.get("confidence"), "scenario_id": o.scenario_id}
                        if not any(c["state"] == case["state"] for c in out.setdefault(did, [])):
                            out[did].append(case)
        return out

    def _decision_candidates(self, ctx: EditorContext, d: Diagnosis, cand) -> list[CandidatePatch]:
        """Candidates that edit ``intake/decisions.json``: worked examples, the gate, the
        fallback rules. One mechanism per candidate."""
        cases = self._misjudged(ctx, d)
        if not cases:
            return []
        out: list[CandidatePatch] = []
        n_cases = sum(len(v) for v in cases.values())
        # 1. worked examples: the decision model is shown the misjudged states with their answers
        ops = [FileOp(op="decision_edit", path="intake/decisions.json", decision=did.split(".", 1)[1], edit={"add_examples": [{"state": c["state"], "answer": c["want"]} for c in cs[:6]]}) for did, cs in sorted(cases.items())]
        out.append(cand(1, ops, f"add {n_cases} worked example(s) to {', '.join(sorted(cases))}: states from failing runs with the answer the user meant", "the decision model abstains or answers wrongly on these wordings; a worked example in the prompt names the intended reading", "examples are taken from the round pool: they can over-fit its wording (the protect gate decides)"))
        # 2. the gate: the model named the right answer and the confidence gate refused it
        gate_ops = []
        for did, cs in sorted(cases.items()):
            refused = [c for c in cs if c["reason"].startswith("below_gate") and str(c.get("choice")) == c["want"] and isinstance(c.get("confidence"), (int, float))]
            if refused:
                floor = max(0.2, round(min(float(c["confidence"]) for c in refused) - 0.02, 2))
                gate_ops.append(FileOp(op="decision_edit", path="intake/decisions.json", decision=did.split(".", 1)[1], edit={"set": {"min_confidence": floor}}))
        if gate_ops:
            out.append(cand(2, gate_ops, "lower min_confidence where the model's own answer was right and the gate refused it", "the model reads these turns correctly but below the gate, so the fallback (or nothing) decided instead", "a lower gate also lets weaker wrong answers through"))
        # 3. fallback rules: what decides when the model abstains
        rule_ops = []
        for did, cs in sorted(cases.items()):
            by_answer: dict[str, list[str]] = {}
            for c in cs[:8]:
                phrase = " ".join(re.findall(r"[\w']+", c["state"].lower()))
                if phrase and phrase not in by_answer.setdefault(c["want"], []):
                    by_answer[c["want"]].append(phrase)
            rules = [{"answer": ans, "regex": ["^\\W*" + "\\W+".join(re.escape(w) for w in p.split()) + "\\W*$" for p in phrases], "note": "whole-utterance match taken from failing runs"} for ans, phrases in sorted(by_answer.items())]
            if rules:
                rule_ops.append(FileOp(op="decision_edit", path="intake/decisions.json", decision=did.split(".", 1)[1], edit={"add_rules": rules, "rules_at": 0}))
        if rule_ops:
            out.append(cand(3, rule_ops, f"add whole-utterance fallback rules to {', '.join(sorted(cases))} for the misjudged turns", "when the decision model abstains the fallback decides, and no rule covers these wordings", "exact-phrase rules do not generalise; they only stop the known misses"))
        return out

    async def _propose_for(self, ctx: EditorContext, d: Diagnosis) -> list[CandidatePatch]:
        cause, module = d.target_signature.cause, d.target_module
        g = ctx.genome_dir
        rn = ctx.round_no
        cands: list[CandidatePatch] = []

        def cand(k: int, ops: list[FileOp], summary: str, hyp: str, risk: str) -> CandidatePatch:
            return CandidatePatch(candidate_id=f"r{rn:03d}-h{k}", module=module, ops=ops, target_signature=d.target_signature.key, proposer=self.name, failure_analysis=f"{cause} dominated by dynamic {d.target_signature.dynamic}", hypothesis=hyp, change_summary=summary, expected_gain=f"reduce {cause}", risks=risk)

        cfg = json.loads((g / module / "config.json").read_text(encoding="utf-8")) if (g / module / "config.json").exists() else {}
        failed_before = {f.get("candidate", "") for f in (ctx.feedback or []) if f.get("gate_a") == "FAIL"}
        if cause == "delivery_while_user_speaking" and module == "deliver":
            cands.append(cand(1, [FileOp(op="json_merge", path="deliver/config.json", merge={"max_wait_ms": max(int(cfg.get("max_wait_ms", 6000)) * 3, 20000)})], "raise max_wait_ms so a long user turn does not force delivery", "forced delivery after max_wait is the only path that ignores user speech", "results may be delayed after very long turns"))
            if not cfg.get("never_over_user"):
                cands.append(cand(2, [FileOp(op="json_merge", path="deliver/config.json", merge={"never_over_user": True})], "never deliver while the user speaks; max_wait only relaxes the quiet window", "user-speaking is a hard constraint, quiet-window is soft", "a user who never stops talking never gets the result (mitigated by agent-speaking check)"))
            else:
                cands.append(cand(2, [FileOp(op="write", path="code/deliver.py", content=_DELIVER_NEVER_OVER_USER)], "code override: user speech and agent speech both block delivery before any max_wait rule", "the remaining case is a forced delivery path that the config knob does not cover", "a user who never stops talking never gets the result"))
            if failed_before:
                cands.append(cand(3, [FileOp(op="json_merge", path="deliver/config.json", merge={"max_wait_ms": 12000, "quiet_ms": 200})], "moderate max_wait with a shorter quiet window", "balance between talking over the user and lateness", "may still force delivery in very long turns"))
        elif cause == "control_ignored" and module == "intake":
            cands += self._decision_candidates(ctx, d, cand)
        elif cause == "speech_tool_conflict" and module == "hold":
            cands.append(cand(1, [FileOp(op="json_merge", path="hold/config.json", merge={"receipt_template": {"status": "accepted", "task_id": "{task_id}", "say": "One moment, checking that.", "note": "Do not answer or refuse; say only the 'say' text."}})], "give the frontend an explicit short 'say' string and a minimal note", "conflicts are refusals/guesses when the receipt leaves the wording open; an explicit utterance is copied verbatim", "acknowledgements become uniform"))
            cands.append(cand(2, [FileOp(op="json_merge", path="hold/config.json", merge={"receipt_template": {"status": "accepted", "task_id": "{task_id}", "note": "Task accepted and running in the background. Say only a brief acknowledgement (e.g. 'one moment'). Do not answer, guess, or say you cannot do this; the result will arrive shortly."}})], "make the receipt note explicitly forbid refusals and guesses", "conflicts are refusals/guesses triggered by an under-specified receipt", "wording only helps LLM/real frontends"))
        elif cause == "handoff_storm" and module == "hold":
            cands.append(cand(1, [FileOp(op="json_merge", path="hold/config.json", merge={"control_templates": {"duplicate": {"status": "in_progress", "task_id": "{task_id}", "say": "Still working on it.", "note": "Say only the 'say' text. Do not call any tool again for this request; the result will arrive as a tool output."}}})], "give re-fired calls a verbatim 'say' string and an explicit no-more-calls instruction", "a frontend that re-issues a pending call is looking for a value; an explicit utterance plus a stop instruction closes the loop", "wording only helps LLM/real frontends"))
            cands.append(cand(2, [FileOp(op="json_merge", path="hold/config.json", merge={"receipt_template": {"status": "accepted", "task_id": "{task_id}", "eta_s": "{eta_s}", "note": "Accepted; the answer arrives as a tool output in about {eta_s} seconds. Acknowledge in one phrase, do not call the tool again, keep listening."}})], "state an ETA and a no-repeat rule in the receipt itself", "re-fires start after the first receipt; the receipt is the first chance to prevent them", "an ETA that is often wrong"))
        elif cause == "answer_wrong" and module == "worker":
            instr = (g / "worker" / "instructions.md").read_text(encoding="utf-8") if (g / "worker" / "instructions.md").exists() else ""
            extra = "\n- On a follow-up that changes the request, answer only the latest version. Do not repeat a number from the request that was replaced.\n"
            if extra.strip() not in instr:
                cands.append(cand(1, [FileOp(op="write", path="worker/instructions.md", content=instr.rstrip() + extra)], "tell the worker a refine replaces the previous answer", "a refine keeps the task but the spoken answer must match the latest objective, not the first one", "wording only; the scripted delegate still returns the scenario reference"))
        elif cause in ("not_verbalized", "answer_wrong") and module == "deliver":
            cands.append(cand(1, [FileOp(op="json_merge", path="deliver/config.json", merge={"speak_hint": "Tell the user the result now: {spoken_answer}"})], "add a response request after delivery so the frontend speaks the result", "some frontends do not speak after a tool output unless prompted", "double speech on frontends that already speak"))
        elif cause == "progress_missing" and module == "hold":
            cands.append(cand(1, [FileOp(op="json_merge", path="hold/config.json", merge={"progress_after_ms": 8000, "progress_every_ms": 10000})], "earlier and repeated progress updates", "long tasks need periodic progress", "chatty"))
        elif cause == "failure_not_surfaced" and module == "deliver":
            cands.append(cand(1, [FileOp(op="json_merge", path="deliver/config.json", merge={"failure_speak_hint": "Tell the user briefly that the task could not be completed and offer to retry."})], "request a response after a failure payload", "frontends may stay silent on a failure tool output", "none"))
        elif cause == "delivery_late" and module == "deliver":
            cands.append(cand(1, [FileOp(op="json_merge", path="deliver/config.json", merge={"quiet_ms": max(100, int(cfg.get("quiet_ms", 300)) // 2)})], "shorter quiet window", "waiting for silence costs latency", "delivering into a pause mid-sentence"))
        elif cause == "selectivity_error" and module == "policy":
            instr = (g / "policy" / "instructions.md").read_text(encoding="utf-8") if (g / "policy" / "instructions.md").exists() else ""
            if "## Speech that is not for you" not in instr:
                cands.append(cand(1, [FileOp(op="write", path="policy/instructions.md", content=instr.rstrip() + "\n\n" + _SELECTIVITY_SECTION)], "add a selectivity section to the frontend instructions (backchannels, asides, coughs are not turns)", "the frontend treats every voiced segment as a turn; naming the three non-turn classes and the required behaviour (keep talking / stay silent) reduces yields and replies", "wording only helps LLM/real frontends; the scripted sim frontend draws from its behaviour profile"))
            # multi-surface: same instruction plus a Hold receipt note that the frontend should keep listening silently
            hold_cfg = json.loads((g / "hold" / "config.json").read_text(encoding="utf-8")) if (g / "hold" / "config.json").exists() else {}
            receipt = dict(hold_cfg.get("receipt_template", {"status": "accepted", "task_id": "{task_id}"}))
            receipt["note"] = str(receipt.get("note", "")).rstrip(". ") + ". While waiting, ignore background remarks, coughs and 'mm-hmm'; do not answer them and do not stop."
            cands.append(cand(2, [FileOp(op="write", path="policy/instructions.md", content=instr.rstrip() + "\n\n" + _SELECTIVITY_SECTION), FileOp(op="json_merge", path="hold/config.json", merge={"receipt_template": receipt})], "selectivity section in policy + a 'keep listening silently' note in the Hold receipt (two surfaces, one hypothesis)", "the receipt is the last instruction the frontend reads before the non-directed audio arrives; repeating the rule there is cheaper than relying on the system prompt alone", "receipt wording grows; frontends with single-slot tool outputs see it once"))
        elif cause == "missed_delegation" and module == "policy":
            cands.append(cand(1, [FileOp(op="json_merge", path="policy/config.json", merge={"n_exemplars": max(int(cfg.get("n_exemplars", 8)) + 4, 12)})], "render more Direct/Delegate exemplars", "the frontend answers directly when the request looks familiar; more delegate exemplars shift the prior", "longer system prompt"))
        return cands[: ctx.n_candidates]


def _norm_words(text: str) -> str:
    """Letters and digits of any script: a Mandarin control turn must not normalise to ''."""
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


_SELECTIVITY_SECTION = """## Speech that is not for you

Not every sound from the user is a turn.
- Backchannels while you are speaking ("mm-hmm", "uh-huh", "right", "okay") mean keep going: do not stop, do not restart, do not reply to them.
- Remarks addressed to someone else ("hold on, I'm on the phone", "just put it on the table") and coughs or throat-clearing are not requests: stay silent, keep the task running, and keep listening.
- Only stop speaking when the user clearly addresses you with a new request or a correction.
"""


_DELIVER_NEVER_OVER_USER = '''"""Deliver override: user speech is a hard barrier; max_wait only relaxes the quiet window."""
from __future__ import annotations

from duplexagent.core.task import TaskRecord
from duplexagent.harness.base import DeliveryPlan, HarnessContext
from duplexagent.harness.deliver import Deliver as _Default


class Deliver(_Default):
    def plan(self, ctx: HarnessContext, rec: TaskRecord, *, waited_ms: int) -> DeliveryPlan:
        mem, caps = ctx.memory, ctx.capabilities
        if self.wait_user and mem.user_speaking:
            return DeliveryPlan(action="wait", reason="user_speaking", recheck_ms=caps.tick_ms)
        if self.wait_agent and mem.agent_speaking:
            return DeliveryPlan(action="wait", reason="agent_speaking", recheck_ms=caps.tick_ms)
        return super().plan(ctx, rec, waited_ms=waited_ms)
'''
