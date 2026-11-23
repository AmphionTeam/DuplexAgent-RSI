"""RSI over decision surfaces: structured edits, patch validation, evidence, an offline round."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from duplexagent.decisions import SpecError, apply_decision_edit, load_specs
from duplexagent.harness import DEFAULT_GENOME
from duplexagent.rsi.harness_editor import HeuristicEditor
from duplexagent.rsi.levels import Level, set_level
from duplexagent.rsi.loop import RoundConfig, init_archive, run_round
from duplexagent.rsi.observe import observe
from duplexagent.rsi.patch import CandidatePatch, FileOp, apply_patch, validate_patch
from duplexagent.sim.generate.seed import generate_seed_pool


def doc() -> dict:
    return json.loads((DEFAULT_GENOME / "intake" / "decisions.json").read_text(encoding="utf-8"))


def patch_of(*ops: FileOp, module: str = "intake") -> CandidatePatch:
    return CandidatePatch(candidate_id="t-c1", module=module, ops=list(ops))


# --------------------------------------------------------------------------- #
# structured edits
# --------------------------------------------------------------------------- #
def test_edit_sets_prompt_state_and_gate_without_touching_the_rest():
    base = doc()
    out = apply_decision_edit(base, "control", {"set": {"instructions": "NEW", "min_confidence": 0.55, "state": "{user}\n{running}"}})
    c = out["decisions"]["control"]
    assert c["instructions"] == "NEW" and c["min_confidence"] == 0.55 and c["state"] == "{user}\n{running}"
    assert c["criteria"] == base["decisions"]["control"]["criteria"]
    assert base["decisions"]["control"]["instructions"] != "NEW"  # pure
    assert out["decisions"]["kind"] == base["decisions"]["kind"]


def test_edit_examples_and_criteria():
    out = apply_decision_edit(doc(), "intake.control", {"add_examples": [{"state": "scrap it", "answer": "cancel"}], "criteria": {"refine": "R"}})
    out = apply_decision_edit(out, "control", {"add_examples": [{"state": "scrap it", "answer": "replace"}, {"state": "hmm", "answer": "aside"}]})
    assert out["decisions"]["control"]["examples"] == [{"state": "scrap it", "answer": "replace"}, {"state": "hmm", "answer": "aside"}]  # one answer per state
    out = apply_decision_edit(out, "control", {"remove_examples": ["hmm"]})
    c = out["decisions"]["control"]
    assert c["examples"] == [{"state": "scrap it", "answer": "replace"}]
    assert c["criteria"]["refine"] == "R" and "cancel" in c["criteria"]


def test_edit_fallback_rules_insert_remove_default():
    base = doc()
    n = len(base["decisions"]["control"]["fallback"]["rules"])
    out = apply_decision_edit(base, "control", {"add_rules": [{"answer": "cancel", "contains": ["scrap it"]}], "rules_at": 0, "remove_rules": [n - 1], "fallback_default": "aside"})
    fb = out["decisions"]["control"]["fallback"]
    assert fb["rules"][0] == {"answer": "cancel", "contains": ["scrap it"]} and len(fb["rules"]) == n and fb["default"] == "aside"
    with pytest.raises(SpecError):
        apply_decision_edit(base, "control", {"remove_rules": [99]})


def test_edit_of_an_inherited_list_starts_from_the_parent():
    """``preempt`` extends ``control``: adding one example must not drop control's examples."""
    base = apply_decision_edit(doc(), "control", {"add_examples": [{"state": "scrap it", "answer": "cancel"}]})
    out = apply_decision_edit(base, "preempt", {"add_examples": [{"state": "hold on", "answer": "aside"}]})
    assert [e["state"] for e in out["decisions"]["preempt"]["examples"]] == ["scrap it", "hold on"]
    assert [e["state"] for e in out["decisions"]["control"]["examples"]] == ["scrap it"]


def test_edit_rejects_unknown_keys():
    with pytest.raises(SpecError):
        apply_decision_edit(doc(), "control", {"prompt": "x"})
    with pytest.raises(SpecError):
        apply_decision_edit(doc(), "control", {"set": {"fallback": {}}})


# --------------------------------------------------------------------------- #
# patches
# --------------------------------------------------------------------------- #
def test_decision_edit_patch_validates_and_applies(tmp_path):
    p = patch_of(
        FileOp(op="decision_edit", path="intake/decisions.json", decision="control", edit={"add_examples": [{"state": "scrap it", "answer": "cancel"}]}),
        FileOp(op="decision_edit", path="intake/decisions.json", decision="control", edit={"set": {"min_confidence": 0.35}}),
    )
    val = validate_patch(p, DEFAULT_GENOME)
    assert val.ok, val.errors
    assert val.modules == ["intake"]
    out = apply_patch(p, DEFAULT_GENOME, tmp_path / "g")
    spec = load_specs(out, strict=True)["intake.control"]
    assert spec.min_confidence == 0.35 and {"state": "scrap it", "answer": "cancel"} in list(spec.examples)
    assert spec.digest() != load_specs(DEFAULT_GENOME, strict=True)["intake.control"].digest()


@pytest.mark.parametrize(
    "edit, needle",
    [
        ({"add_examples": [{"state": "x", "answer": "explode"}]}, "explode"),
        ({"set": {"state": "{user} {secret_field}"}}, "secret_field"),
        ({"set": {"min_confidence": 3}}, "min_confidence"),
        ({"add_rules": [{"answer": "cancel", "regex": ["("]}]}, "regex"),
        ({"criteria": {"aside": None, "status": None, "refine": None, "replace": None}}, "criteria"),
    ],
)
def test_invalid_decision_edits_are_rejected_with_the_reason(edit, needle):
    val = validate_patch(patch_of(FileOp(op="decision_edit", path="intake/decisions.json", decision="control", edit=edit)), DEFAULT_GENOME)
    assert not val.ok and any(needle in e for e in val.errors), val.errors


def test_decision_edit_only_applies_to_decisions_files_and_writes_are_validated_too():
    val = validate_patch(patch_of(FileOp(op="decision_edit", path="intake/config.json", decision="control", edit={"set": {"enabled": False}})), DEFAULT_GENOME)
    assert not val.ok and "decision_edit applies only" in val.errors[0]
    broken = doc()
    broken["decisions"]["control"]["criteria"] = {"cancel": "only one answer"}
    val = validate_patch(patch_of(FileOp(op="write", path="intake/decisions.json", content=json.dumps(broken))), DEFAULT_GENOME)
    assert not val.ok


def test_protected_and_undeclared_paths_are_refused():
    val = validate_patch(patch_of(FileOp(op="write", path="../core/session.py", content="x")), DEFAULT_GENOME)
    assert not val.ok
    val = validate_patch(patch_of(FileOp(op="write", path="intake/notes.txt", content="x")), DEFAULT_GENOME)
    assert not val.ok and "not a declared surface" in val.errors[0]


# --------------------------------------------------------------------------- #
# evidence and the loop
# --------------------------------------------------------------------------- #
def weak_genome(dst: Path) -> Path:
    """The default genome with no fallback rules for the control decisions: with the offline
    decider nothing recognises a correction, so control scenarios fail."""
    shutil.copytree(DEFAULT_GENOME, dst)
    p = dst / "intake" / "decisions.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    for name in ("control", "preempt"):
        d["decisions"][name]["fallback"] = {"rules": [], "default": None}
    p.write_text(json.dumps(d, indent=2), encoding="utf-8")
    return dst


async def test_observation_reports_every_decision(tmp_path):
    pool = generate_seed_pool(seed=1, per_cell=1)[:40]
    obs = await observe(weak_genome(tmp_path / "weak"), pool, pool_name="dev", profiles=["perfect"], seeds=[0])
    rep = obs.decision_report()
    assert {"intake.kind", "worker.route"} <= set(rep)
    kind = rep["intake.kind"]
    assert kind["asked"] > 0 and sum(kind["sources"].values()) == kind["asked"] and kind["spec_digest"]
    assert set(kind["sources"]) <= {"jev", "cache", "fallback", "none"}
    assert "decisions" in obs.to_json()


async def test_offline_round_repairs_a_decision_surface(tmp_path):
    set_level(Level("sim", "lexical"))
    ar = init_archive(tmp_path / "archive", per_cell=1, seed=1, genome_src=weak_genome(tmp_path / "weak"))
    cfg = RoundConfig(level="sim", decider="lexical", curator="default", profiles=["perfect"], seeds=[0], n_candidates=3, directed_budget=0)
    summary = await run_round(ar, HeuristicEditor(), cfg)
    assert summary["level"] == "sim" and summary["decider"] == "lexical"
    assert summary["verdict"] == "retained" and summary["gate_b"] == "PASS", summary
    assert summary["objective_after"] > summary["objective_before"]
    rd = ar.round_dir(1)
    patch = json.loads((rd / "candidates" / summary["candidate"] / "patch.json").read_text(encoding="utf-8"))
    assert {op["op"] for op in patch["ops"]} == {"decision_edit"} and patch["ops"][0]["path"] == "intake/decisions.json"
    # the evidence the editor saw carries the judgments, not only the outcome
    diag = json.loads((rd / "diagnose.json").read_text(encoding="utf-8"))
    jev_rows = [row for ev in diag["evidence"] for row in ev["trace_excerpt"] if row.get("stream") == "jev"]
    assert jev_rows and {"decision", "state", "source"} <= set(jev_rows[0])
    # the new genome is installed, loads strictly, and differs only in the decision surface
    new = ar.genome_dir(summary["new_genome"])
    specs = load_specs(new, strict=True)
    assert specs["intake.preempt"].examples and ar.current_genome() == summary["new_genome"]
    assert (new / "intake" / "config.json").read_text() == (ar.genome_dir("g0") / "intake" / "config.json").read_text()
    # the sealed protect pool stays out of what an editor may read
    assert not ar.is_visible(ar.pool_path("protect"))


async def test_round_with_decider_off_uses_only_declared_fallbacks(tmp_path):
    set_level(Level("sim", "off"))
    pool = generate_seed_pool(seed=1, per_cell=1)[:30]
    from duplexagent.rsi.levels import observe_at

    obs = await observe_at(DEFAULT_GENOME, pool, pool_name="dev", profiles=["perfect"], seeds=[0])
    rep = obs.decision_report()
    assert all(set(d["sources"]) <= {"fallback", "none"} for d in rep.values())
    set_level(Level("sim", "lexical"))


def test_editor_contract_names_every_decision_and_its_answers():
    """EDITOR.md is what an editing agent reads; it must not drift from the catalog."""
    from duplexagent.decisions.spec import CATALOG
    from duplexagent.rsi.harness_editor import EDITOR_MD

    text = EDITOR_MD.read_text(encoding="utf-8")
    for decision, entry in CATALOG.items():
        row = next((line for line in text.splitlines() if line.startswith(f"| `{decision}`")), None)
        assert row, f"{decision} missing from EDITOR.md"
        assert f"| {entry.type} |" in row
        for option in entry.options:
            assert f"`{option}`" in row, (decision, option)
