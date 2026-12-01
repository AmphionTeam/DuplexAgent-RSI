"""Modules the Harness Editor cannot edit until a stated rule opens them.

The six-module design is Policy, Intake, Hold, Worker, Deliver, Memory. Assist and
Conductor were added later and sit outside that design.

**Assist** (``harness/assist.py``) is an add-on to Policy. Policy is the contract the
frontend reads (instructions, tool schema, exemplars). Assist is the weak help that
completes a delegation the frontend started but did not finish, used when that contract
does not move the frontend. It is off by default and may be enabled only once the loop
has shown that rewriting Policy does not move ``missed_delegation``:

    rule ASSIST_UNLOCK: three consecutive rounds on the live frontend targeted
    ``missed_delegation|policy|*`` and none was retained.

Unlocking is itself a genome version (nothing is edited in place): HEAD is copied to
g(N+1) with the ``assist`` surface declared in ``manifest.modules`` (config with
``enabled=false``) and ``manifest.locks.assist.unlocked=true``; the ledger gets a
``module_unlocked`` row. ``rsi.patch.validate_patch`` reads the lock from the *base*
genome's manifest, so a candidate touching ``assist/`` before that fails validation.

Whether the unlocked module can do anything depends on the frontend
(``FrontendCapabilities.assist_channels``). A frontend that only offers
``decoder_trigger`` is configured with a positive-trigger ``tool_choice``; its own
decoder opens real calls when its own ASR matches a cue. Frontends that neither stream
calls nor voice injected text skip the other two forms. Once unlocked and usable,
the diagnoser re-attributes ``missed_delegation`` from ``policy`` to ``assist``: the policy
lever is spent, so further failures of that cause are Assist's to move. The proposer's job
is then the cue list: recall on backend-needed turns against extra delegation on direct
ones (Gate A's cause-regression check keeps the trade-off honest).

**Conductor** (``harness/conductor.py``) is an add-on to Deliver. Deliver decides when a
current result may re-enter speech and how it is rendered. Conductor is the editable form
of the engine commands at that boundary: ``after_delivery``, and ``on_delivery_silent`` when
a delivered result is never voiced. The same hook points also run after a receipt and a
progress update (Hold's payloads). An empty config reproduces the engine's historical
behaviour. Conductor is not locked; ``install_surfaces`` declares it when a round needs the
surface. It has no cause of its own in the cause-to-module map.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.rsi.repair_archive import RepairArchive

ASSIST_UNLOCK_AFTER = 3  # consecutive failed rounds on missed_delegation|policy

ASSIST_MANIFEST_ENTRY: dict[str, Any] = {
    "data": ["assist/config.json"],
    "code": ["code/assist.py"],
    "decision": "weak help for a frontend that should delegate and does not: positive-trigger tool_choice for the frontend decoder (cue list), completion of a streamed call without .done, completion of a spoken promise with no call; locked until rule ASSIST_UNLOCK",
    "code_default": "duplexagent/harness/assist.py",
}


@dataclass
class LockState:
    module: str
    declared: bool  # surface in manifest.modules
    unlocked: bool  # manifest.locks.<module>.unlocked
    usable: bool  # the live frontend offers a channel the module can use
    channels: tuple[str, ...] = ()
    consecutive_policy_failures: int = 0
    events: list[str] = field(default_factory=list)  # what this check did (ledger rows written)

    def to_json(self) -> dict[str, Any]:
        return {"module": self.module, "declared": self.declared, "unlocked": self.unlocked, "usable": self.usable, "channels": list(self.channels), "consecutive_policy_failures": self.consecutive_policy_failures, "events": self.events}


def manifest_of(genome_dir: Path) -> dict[str, Any]:
    return json.loads((genome_dir / "manifest.json").read_text(encoding="utf-8"))


def is_unlocked(manifest: dict[str, Any], module: str) -> bool:
    return bool(((manifest.get("locks") or {}).get(module) or {}).get("unlocked"))


def consecutive_policy_failures(ledger: list[dict[str, Any]]) -> int:
    """Trailing run of rounds that targeted missed_delegation|policy and were not retained.
    Any other targeted round (different cause, or a retained one) ends the run."""
    n = 0
    for row in reversed(ledger):
        if not row.get("target"):
            continue  # unlock / head_moved / no_failures rows do not break the run
        if str(row["target"]).startswith("missed_delegation|policy") and row.get("verdict") in ("no_gate_a_pass", "rollback"):
            n += 1
            continue
        break
    return n


EXHAUSTED_AFTER = 3  # a target that failed this many rounds is not re-targeted until it is retained


def exhausted_targets(ledger: list[dict[str, Any]], *, n: int = EXHAUSTED_AFTER) -> dict[str, int]:
    """Targets that failed ``n`` rounds since they were last retained (``target -> failed rounds``).
    The proposer saw the evidence n times and could not move it, so the loop stops spending rounds
    on it. A retained round on the target resets its count; ``--repeat-target`` overrides this.

    The rounds need not be adjacent. With ``avoid_repeat_target`` the loop never targets the same
    signature twice in a row, so a rule that required consecutive rounds would never fire."""
    run: dict[str, int] = {}
    for row in ledger:
        t = row.get("target")
        if not t:
            continue
        if row.get("verdict") in ("no_gate_a_pass", "rollback"):
            run[t] = run.get(t, 0) + 1
        elif row.get("verdict") == "retained":
            run[t] = 0
    return {t: k for t, k in run.items() if k >= n}


def live_frontend_channels() -> tuple[str, ...]:
    """Assist channels of the frontend the current level observes: the scripted SimFrontend at
    ``sim`` (``duplexagent.live`` is imported only at the live level), the configured provider at ``live``."""
    from duplexagent.rsi.levels import current_level

    if current_level().name == "sim":
        from duplexagent.core.capabilities import SIM

        return SIM.assist_channels
    from duplexagent.live.instances import live_capabilities

    return live_capabilities().assist_channels


def unlock_assist(ar: RepairArchive, *, round_no: int, reason: str, level: str = "") -> str:
    """Install HEAD+assist-surface as a new version and record the unlock. Returns the version."""
    head = ar.current_genome()
    assert head is not None
    src = ar.genome_dir(head)
    tmp = ar.root / "_tmp_unlock"
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("__pycache__", "QUALITY.json"))
    man = manifest_of(tmp)
    man.setdefault("modules", {})["assist"] = dict(ASSIST_MANIFEST_ENTRY)
    man.setdefault("locks", {})["assist"] = {"unlocked": True, "since_round": round_no, "rule": f"ASSIST_UNLOCK: {ASSIST_UNLOCK_AFTER} consecutive failed live rounds on missed_delegation|policy", "reason": reason}
    (tmp / "manifest.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    cfg_p = tmp / "assist" / "config.json"
    if not cfg_p.exists():
        from duplexagent.harness.assist import DEFAULT_CONFIG

        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        cfg_p.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    new_v = ar.next_version()
    q = ar.quality(head) or {}
    keep = ("objective_dev_before", "objective_dev_after", "objective_core_before", "objective_core_after", "causes_before", "causes_after", "profiles", "n_pool")
    quality = {**{k: v for k, v in q.items() if k in keep}, "round": round_no, "level": level, "candidate": "unlock:assist", "modules": ["assist"], "target": "", "gate_b": "n/a", "measured": f"identical behaviour to {head} (metrics copied from it): assist surface declared, enabled=false"}
    ar.install_genome(tmp, new_v, parent=head, description=f"r{round_no:03d} unlock assist surface (rule ASSIST_UNLOCK; behaviour identical to {head}, enabled=false)", quality=quality)
    shutil.rmtree(tmp)
    ar.ledger_append({"round": round_no, "genome": head, "new_genome": new_v, "module": "assist", "verdict": "module_unlocked", "reason": reason})
    return new_v


CONDUCTOR_MANIFEST_ENTRY: dict[str, Any] = {
    "data": ["conductor/config.json"],
    "code": ["code/conductor.py"],
    "decision": "add-on to Deliver: engine commands when a result re-enters speech (after delivery, and when a delivered result is never voiced), plus the same hooks after a receipt or progress update; empty config = the engine's historical behaviour. Not one of the six modules.",
    "code_default": "duplexagent/harness/conductor.py",
}
POLICY_SESSION_SURFACE = "policy/session.json"


def install_surfaces(ar: RepairArchive, *, round_no: int, level: str, reason: str, conductor: bool = True, session: bool = True) -> str:
    """Install HEAD + the orchestration surfaces (Conductor module, Policy session parameters) as a
    new version whose behaviour is identical to HEAD (empty configs); metrics are copied so the
    version carries the numbers it was judged by. Idempotent per surface. Returns the version."""
    head = ar.current_genome()
    assert head is not None
    src = ar.genome_dir(head)
    man = manifest_of(src)
    need_conductor = conductor and "conductor" not in man.get("modules", {})
    pol_data = list((man.get("modules", {}).get("policy") or {}).get("data", []))
    need_session = session and POLICY_SESSION_SURFACE not in pol_data
    if not (need_conductor or need_session):
        return head
    tmp = ar.root / "_tmp_surfaces"
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("__pycache__", "QUALITY.json"))
    man = manifest_of(tmp)
    added: list[str] = []
    if need_conductor:
        man.setdefault("modules", {})["conductor"] = dict(CONDUCTOR_MANIFEST_ENTRY)
        cfg = tmp / "conductor" / "config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if not cfg.exists():
            cfg.write_text("{}\n", encoding="utf-8")
        added.append("conductor")
    if need_session:
        man["modules"]["policy"].setdefault("data", []).append(POLICY_SESSION_SURFACE)
        p = tmp / POLICY_SESSION_SURFACE
        if not p.exists():
            p.write_text("{}\n", encoding="utf-8")
        added.append(POLICY_SESSION_SURFACE)
    man.setdefault("surfaces", {})["orchestration"] = {"since_round": round_no, "added": added, "reason": reason}
    (tmp / "manifest.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    new_v = ar.next_version()
    q = ar.quality(head) or {}
    keep = ("objective_dev_before", "objective_dev_after", "objective_core_before", "objective_core_after", "causes_before", "causes_after", "profiles", "n_pool")
    quality = {**{k: v for k, v in q.items() if k in keep}, "round": round_no, "level": level, "candidate": "surfaces:" + "+".join(added), "modules": added, "target": "", "gate_b": "n/a", "measured": f"identical behaviour to {head} (metrics copied from it): orchestration surfaces declared with empty configs"}
    ar.install_genome(tmp, new_v, parent=head, description=f"r{round_no:03d} orchestration surfaces {', '.join(added)} (behaviour identical to {head})", quality=quality)
    shutil.rmtree(tmp)
    ar.ledger_append({"round": round_no, "genome": head, "new_genome": new_v, "module": "+".join(added), "verdict": "surfaces_added", "reason": reason})
    return new_v


def check_assist_lock(ar: RepairArchive, *, round_no: int, unlock_after: int = ASSIST_UNLOCK_AFTER) -> LockState:
    """Evaluate rule ASSIST_UNLOCK at the start of a round; unlock (new version + ledger) when it fires."""
    head = ar.current_genome()
    assert head is not None
    man = manifest_of(ar.genome_dir(head))
    channels = live_frontend_channels()
    st = LockState(module="assist", declared="assist" in man.get("modules", {}), unlocked=is_unlocked(man, "assist"), usable=bool(channels), channels=channels)
    st.consecutive_policy_failures = consecutive_policy_failures(ar.ledger())
    if not st.unlocked and st.consecutive_policy_failures >= unlock_after:
        reason = f"{st.consecutive_policy_failures} consecutive rounds targeting missed_delegation|policy were not retained: the frontend does not follow policy text; the weak-help module may now be enabled and tuned (channels on this frontend: {', '.join(channels) or 'none'})"
        new_v = unlock_assist(ar, round_no=round_no, reason=reason, level="")
        st.unlocked = st.declared = True
        st.events.append(f"module_unlocked -> {new_v}")
        if not st.usable:
            ar.ledger_append({"round": round_no, "genome": new_v, "module": "assist", "verdict": "module_inert", "reason": "the live frontend offers no assist channel (no positive-trigger tool_choice, no call stream, no context injection); missed_delegation stays attributed to the frontend ceiling"})
            st.events.append("module_inert")
    return st


__all__ = ["ASSIST_UNLOCK_AFTER", "LockState", "check_assist_lock", "consecutive_policy_failures", "install_surfaces", "is_unlocked", "unlock_assist"]
