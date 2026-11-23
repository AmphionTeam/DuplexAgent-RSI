"""Module interfaces of the harness genome.

Each module owns one *decision* in the collaboration and exposes a small
typed API. Modules read their data surface from ``genome/<module>/`` and their
code surface is this package. Judgments inside a module ("is this a cancel?") are
asked through ``ctx.decisions`` and declared in ``genome/<module>/decisions.json``.
The ledger, guard, tracing and scorer are protected.

Module          Decision
------          --------
Policy          what the frontend is told (instructions, tool schema, exemplars)
Intake          raw handoff signal + settled ASR -> TaskSpec / task-control
Hold            what the frontend gets immediately after a handoff; progress updates
Worker          context package + backend prompt + result schema
Deliver         when and how a committed result reaches the frontend
Memory          shared context between frontend and backend, compaction, reset recovery
Assist          (locked, off by default) completes a delegation the frontend *started*
                but did not finish: a streamed call without `.done`, or a spoken
                commitment ("let me check") with no call. Never from user ASR alone.
Conductor       the engine's orchestration decisions that are not content: whether to
                ask the frontend to speak after a receipt / progress / result, what to
                do when a delivered result is met with silence, how to react to a
                frontend event or error. Default = the engine's historical behaviour.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.clock import Clock
from duplexagent.core.events import HandoffSignal
from duplexagent.core.task import TaskLedger, TaskRecord, TaskSpec, WorkerResult
from duplexagent.core.trace import TraceLogger

from duplexagent.decisions import Decider

if TYPE_CHECKING:  # pragma: no cover
    from duplexagent.harness.memory import Memory


# --------------------------------------------------------------------------- #
# Genome access
# --------------------------------------------------------------------------- #

MODULES: tuple[str, ...] = ("policy", "intake", "hold", "worker", "deliver", "memory", "assist", "conductor")
# modules a genome may leave undeclared: the loader then uses the package default (Assist: disabled;
# Conductor: the engine's historical behaviour)
OPTIONAL_MODULES: tuple[str, ...] = ("assist", "conductor")


class Genome:
    """Filesystem-backed editable state. ``root/<module>/...``"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        if not (self.root / "manifest.json").exists():
            raise FileNotFoundError(f"genome manifest missing at {self.root}")
        self.manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))

    def path(self, module: str, *parts: str) -> Path:
        return self.root.joinpath(module, *parts)

    def text(self, module: str, name: str, default: str = "") -> str:
        p = self.path(module, name)
        return p.read_text(encoding="utf-8") if p.exists() else default

    def json(self, module: str, name: str = "config.json", default: dict[str, Any] | None = None) -> dict[str, Any]:
        p = self.path(module, name)
        if not p.exists():
            return dict(default or {})
        return json.loads(p.read_text(encoding="utf-8"))

    def jsonl(self, module: str, name: str) -> list[dict[str, Any]]:
        p = self.path(module, name)
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    @property
    def version(self) -> str:
        return str(self.manifest.get("version", "unknown"))


# --------------------------------------------------------------------------- #
# Shared context handed to every module call
# --------------------------------------------------------------------------- #


@dataclass
class HarnessContext:
    clock: Clock
    capabilities: FrontendCapabilities
    ledger: TaskLedger
    memory: "Memory"
    trace: TraceLogger
    genome: Genome
    session_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    # Every module judgment goes through here (``ctx.decisions.ask("intake.control", ...)``):
    # the genome's spec is rendered, the decision model answers, the gate and the declared
    # fallback apply, and one ``jev`` trace row records all of it. Without an engine the
    # default Decider abstains and each decision takes its fallback.
    decisions: Decider = field(default_factory=lambda: Decider(None))

    @property
    def now(self) -> int:
        return self.clock.now_ms()

    def decide(self, module: str, kind: str, **data: Any) -> None:
        """Trace a module decision (kept uniform so the scorer can attribute)."""
        self.trace.log(self.now, "module", kind, module=module, **data)


# --------------------------------------------------------------------------- #
# Decision types
# --------------------------------------------------------------------------- #


class IntakeDecision(BaseModel):
    valid: bool
    control: Literal["delegate", "cancel", "status", "ignore"] = "delegate"
    spec: TaskSpec | None = None
    target_task_id: str = ""
    reason: str = ""
    repairs: list[str] = Field(default_factory=list)


class HoldDecision(BaseModel):
    receipt: dict[str, Any]  # payload handed back on the handoff channel
    speak_hint: str | None = None  # optional response.create instruction
    progress_after_ms: int | None = None  # schedule a progress update
    progress_every_ms: int | None = None


class ProgressUpdate(BaseModel):
    payload: dict[str, Any]
    speak_hint: str | None = None


class DeliveryPlan(BaseModel):
    action: Literal["deliver", "wait", "drop"]
    payload: dict[str, Any] = Field(default_factory=dict)
    speak_hint: str | None = None
    channel: Literal["handoff_result", "inject_context", "request_response"] = "handoff_result"
    inject_text: str = ""  # plain-text rendering used when channel == inject_context
    reason: str = ""
    recheck_ms: int | None = None  # for wait


class WorkerRequest(BaseModel):
    # which task this request serves; a backend that keeps state per task (an agent's
    # workspace and session) keys on these, and a refine arrives as the next version
    task_id: str = ""
    version: int = 1
    relation: str = "new"
    objective: str = ""
    language: str = ""
    # ``llm``: the text model with the skill tools. ``agent``: the coding agent works in a
    # workspace and reports back. The Worker module decides (``worker.route``).
    route: str = "llm"
    model: str = ""
    # route == "agent": which agent window and which agent the user named, if any.
    # ``window``: a window name or number, ``new`` for a fresh one, empty to let the backend
    # continue the task's own window. ``agent``: a profile name such as ``dsh`` or ``cursor``.
    agent: dict[str, Any] = Field(default_factory=dict)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    response_schema: dict[str, Any] = Field(default_factory=dict)
    generation: dict[str, Any] = Field(default_factory=dict)
    timeout_ms: int = 60_000
    stream_partials: bool = False
    # Whether the deployment's environment functions (bench tools, device functions) are
    # offered for this request. The Worker may set False for tasks the frontend routed to
    # knowledge (no native function call), so the backend cannot invent an environment call.
    environment_tools: bool = True
    # Environment calls the deployment executes *before* the model runs (name + arguments),
    # recorded as the task's tool calls and shown to the model as tool results. The Worker
    # uses this for calls the frontend itself chose natively: they are authoritative, so the
    # backend model narrates them instead of re-deriving them. Arguments are coerced to the
    # declared parameter types of the deployment's environment tool schemas. An entry with
    # ``"executed": true`` is not executed again (a sibling task already did) but still blocks
    # the model from re-issuing that function.
    forced_tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    # With forced calls: False (default) lets the model only narrate; True keeps the normal
    # tool loop open afterwards so it can add calls for requests the forced ones do not cover.
    tools_after_forced: bool = False


# --------------------------------------------------------------------------- #
# Module protocols (documented as ABCs so editing agents see the contract)
# --------------------------------------------------------------------------- #


class PolicyModule:
    name = "policy"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def frontend_instructions(self, caps: FrontendCapabilities) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def frontend_tools(self, caps: FrontendCapabilities) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    def tool_choice(self, caps: FrontendCapabilities) -> str:
        return "auto"

    def session_params(self, caps: FrontendCapabilities) -> dict[str, Any]:
        """Frontend session parameters beyond instructions / tools / tool_choice. The adapter of
        each frontend applies the keys it understands from a fixed whitelist (realtime dialects:
        ``turn_detection`` {type, threshold, prefix_padding_ms, silence_duration_ms, eagerness,
        create_response, interrupt_response}, ``voice``, ``input_audio_transcription``,
        ``handoff_response`` {instructions, tool_choice} = the response requested after a tool
        output, ``result_response`` {instructions, tool_choice} = the response requested after a
        result injection) and traces the rest as ``session_params_rejected``. Empty = defaults."""
        return {}

    def handoff_tool_names(self) -> set[str]:  # names Intake should recognise as delegation
        raise NotImplementedError

    def text_marker(self) -> tuple[str, str]:
        """(open, close) markers for frontends without a function-call channel."""
        return ("<delegate>", "</delegate>")


class IntakeModule:
    name = "intake"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def parse(self, ctx: HarnessContext, signal: HandoffSignal) -> IntakeDecision:  # pragma: no cover
        raise NotImplementedError


class HoldModule:
    name = "hold"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def on_accept(self, ctx: HarnessContext, rec: TaskRecord) -> HoldDecision:  # pragma: no cover
        raise NotImplementedError

    def on_progress(self, ctx: HarnessContext, rec: TaskRecord, elapsed_ms: int) -> ProgressUpdate | None:
        return None

    def on_control(self, ctx: HarnessContext, decision: IntakeDecision) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError


class WorkerModule:
    name = "worker"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def build_request(self, ctx: HarnessContext, spec: TaskSpec) -> WorkerRequest:  # pragma: no cover
        raise NotImplementedError

    def parse_response(self, spec: TaskSpec, raw: dict[str, Any], latency_ms: int) -> WorkerResult:  # pragma: no cover
        raise NotImplementedError


class DeliverModule:
    name = "deliver"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def plan(self, ctx: HarnessContext, rec: TaskRecord, *, waited_ms: int) -> DeliveryPlan:  # pragma: no cover
        raise NotImplementedError

    def render_failure(self, ctx: HarnessContext, rec: TaskRecord) -> DeliveryPlan:  # pragma: no cover
        raise NotImplementedError


class MemoryModule:
    """Per-session shared context. Instantiated once per session by the engine.

    Required surface (used by the engine and other modules):
      observe(ev), record_delivery(...), settled_user_text(now), recent_turns(),
      prior_results(), quiet_for_ms(now), is_quiet(now, ms), reset_recovery_text(),
      snapshot(); attributes user_speaking / agent_speaking.
    """

    name = "memory"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome
        self.user_speaking = False
        self.agent_speaking = False

    def observe(self, ev: Any) -> None:  # pragma: no cover
        raise NotImplementedError


class AssistModule:
    """Weak help for a frontend that *starts* a delegation and does not finish it.

    Three forms, all keyed on something the *frontend* did, never on user ASR alone:

    * ``decoder_trigger`` - at configure time Assist may replace Policy's ``tool_choice``
      with a positive-trigger spec (``{"type": "smart-required", "cues": [...]}``) on a
      frontend whose decoder honours it (``FrontendCapabilities.tool_choice_modes``). The
      frontend's own decoder then opens a *real* function call when its own ASR matches a
      cue and its function head stayed idle; slot, receipt and spoken result are all the
      frontend's. The frontend reports the provenance and the engine marks the handoff
      ``assisted="decoder_trigger"``.
    * ``partial_call`` - the frontend streamed a call whose ``.done`` never arrived; the
      real ``call_id`` is kept so the result rides the slot the frontend opened.
    * ``promise`` - the frontend's own final transcript committed to act and no call
      followed; the result goes back via context injection.

    The last two are returned from ``observe`` with frontend-originated evidence, which
    the engine records on the handoff row; a signal without evidence is a P1 violation.
    Disabled genomes return nothing and leave ``tool_choice`` alone.
    """

    name = "assist"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    @property
    def enabled(self) -> bool:
        return False

    def tool_choice(self, caps: Any, base: Any) -> Any:
        """``tool_choice`` to configure the frontend with; ``base`` is Policy's."""
        return base

    def observe(self, ctx: HarnessContext, ev: Any) -> list[HandoffSignal]:
        return []


class ConductorModule:
    """Orchestration decisions of the engine that are not *content*: every hook returns the
    ``FrontendCommand`` list the engine sends next (through Guard, traced with the command's
    ``origin``). The engine keeps the invariants that are not decisions: ledger transitions,
    at-most-once delivery, the delivery lock, the worker lifecycle.

    Hooks (defaults in ``duplexagent/harness/conductor.py`` reproduce the engine's historical
    behaviour exactly, so a genome without this module is unchanged):

    * ``after_receipt(ctx, rec, hold)``      - the receipt went out on the call slot; ask for speech?
    * ``after_progress(ctx, rec, upd)``      - a progress payload went out; ask for speech?
    * ``after_delivery(ctx, rec, plan)``     - the result went out; ask for speech, add context?
    * ``delivery_watch_ms(ctx, rec, plan)``  - None: no watch; else after this many ms of no agent
      speech since the delivery, ``on_delivery_silent`` is consulted (once).
    * ``on_delivery_silent(ctx, rec, silent_ms)`` - the frontend did not voice a delivered result.
    * ``on_frontend_event(ctx, ev)``         - any frontend event (speech boundaries, transcripts,
      session errors); return [] unless something must be said or injected.

    Allowed command types: ``request_response``, ``inject_context``, ``handoff_result`` (only on a
    call_id the frontend opened). ``interrupt`` is a P2 violation and fails the candidate; a
    handoff can never be started here (P1: only the frontend's own signal opens a task).
    """

    name = "conductor"

    def __init__(self, genome: Genome) -> None:
        self.genome = genome

    def after_receipt(self, ctx: HarnessContext, rec: TaskRecord, hold: HoldDecision) -> list[Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def after_progress(self, ctx: HarnessContext, rec: TaskRecord, upd: ProgressUpdate) -> list[Any]:  # pragma: no cover
        raise NotImplementedError

    def after_delivery(self, ctx: HarnessContext, rec: TaskRecord, plan: DeliveryPlan) -> list[Any]:  # pragma: no cover
        raise NotImplementedError

    def delivery_watch_ms(self, ctx: HarnessContext, rec: TaskRecord, plan: DeliveryPlan) -> int | None:
        return None

    def on_delivery_silent(self, ctx: HarnessContext, rec: TaskRecord, silent_ms: int) -> list[Any]:
        return []

    def on_frontend_event(self, ctx: HarnessContext, ev: Any) -> list[Any]:
        return []


__all__ = [
    "ConductorModule",
    "MODULES",
    "OPTIONAL_MODULES",
    "AssistModule",
    "DeliverModule",
    "DeliveryPlan",
    "Genome",
    "HarnessContext",
    "HoldDecision",
    "HoldModule",
    "IntakeDecision",
    "IntakeModule",
    "MemoryModule",
    "PolicyModule",
    "ProgressUpdate",
    "WorkerModule",
    "WorkerRequest",
]
