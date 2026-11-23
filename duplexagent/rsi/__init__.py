"""Duplex-Harness-RSI: improve the collaboration harness, models held fixed.

The report's loop is Exam Planner, Observer, Diagnoser, Harness Editor,
development gate, protection gate, and the repair archive. In this package
those roles are ``ExamPlanner``, ``observe``, ``diagnose``, ``HarnessEditor``,
``gate_a``, ``gate_b``, and ``RepairArchive``. Stored files keep the shorter names
(``gateA.json``, ``pools/dev.jsonl``, the patch field ``proposer``).

Six modules: Policy, Intake, Hold, Worker, Deliver, Memory. Assist is an
add-on to Policy: weak help when the interaction model should delegate and
does not. It stays locked until live rounds have failed to move
``missed_delegation`` through Policy; unlocking re-attributes that cause from
``policy`` to ``assist`` (``rsi.locks``). Conductor is an add-on to Deliver:
the engine commands that fire when a result re-enters speech. An empty
Conductor config leaves that behaviour unchanged.

Fixed scripts do everything except write the candidate:

    observe    development set on the incumbent, traces and the collaboration score
    diagnose   failure signatures (cause, module, pattern), with traces
    propose    Harness Editor: a coding agent writes candidate patches
    execute    build each candidate, check the six invariants, score the development set
    gate A     development gate: more wins than losses, invariants held, cause regressions bounded
    gate B     protection gate: at least as many wins as losses; traces stay sealed
    archive    repair archive; retain the candidate or keep the incumbent
    generate   fresh variants from this round's signatures, archived with the round

Observation plays user audio into the live frontend and scores the real
delegation pool. ``duplexagent.sim`` builds the scenarios and the score.

See ``duplexagent/rsi/principles.py`` for the six invariants and
``duplexagent/rsi/harness_editor/EDITOR.md`` for the editor contract.
"""
