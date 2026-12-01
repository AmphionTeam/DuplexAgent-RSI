"""Harness genome loader.

A *genome* (= snapshot) is a directory with one sub-directory per module
holding that module's **data surfaces** (``intake/config.json``, ...), a
``manifest.json``, and an optional ``code/<module>.py`` holding a **code
surface override**: a drop-in replacement for the module class in this
package. The RSI executor evaluates a candidate genome fully in-process by
loading overrides with importlib, so thousands of virtual-time scenarios run
per candidate without subprocesses.

Resolution order for the genome root:
  1. explicit ``genome_root`` argument
  2. ``$DUPLEXAGENT_GENOME``
  3. the package default ``duplexagent/genomes/basic``
"""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from duplexagent.harness import base as _base
from duplexagent.harness.assist import Assist
from duplexagent.harness.base import MODULES, Genome
from duplexagent.harness.conductor import Conductor
from duplexagent.harness.deliver import Deliver
from duplexagent.harness.hold import Hold
from duplexagent.harness.intake import Intake
from duplexagent.harness.memory import Memory
from duplexagent.harness.policy import Policy
from duplexagent.harness.worker import Worker

GENOMES = Path(__file__).resolve().parent.parent / "genomes"
DEFAULT_GENOME = GENOMES / "basic"
QWEN_REALTIME_GENOME = GENOMES / "qwen_realtime"

_DEFAULT_CLASSES: dict[str, type] = {
    "policy": Policy,
    "intake": Intake,
    "hold": Hold,
    "worker": Worker,
    "deliver": Deliver,
    "memory": Memory,
    "assist": Assist,  # optional surface: absent in a genome = package default (disabled)
    "conductor": Conductor,  # optional surface: absent = the engine's historical orchestration
}
_BASES: dict[str, type] = {
    "policy": _base.PolicyModule,
    "intake": _base.IntakeModule,
    "hold": _base.HoldModule,
    "worker": _base.WorkerModule,
    "deliver": _base.DeliverModule,
    "memory": _base.MemoryModule,
    "assist": _base.AssistModule,
    "conductor": _base.ConductorModule,
}


def _load_override(genome: Genome, module: str) -> type | None:
    """Import ``<genome>/code/<module>.py`` and return the class implementing the module's base."""
    path = genome.root / "code" / f"{module}.py"
    if not path.exists():
        return None
    mod_name = f"duplexagent_genome_{genome.version}_{module}_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load code override {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    base = _BASES[module]
    candidates = [obj for obj in vars(mod).values() if isinstance(obj, type) and issubclass(obj, base) and obj is not base and obj.__module__ == mod_name]
    if not candidates:
        raise ImportError(f"{path} defines no subclass of {base.__name__}")
    return candidates[0]


def resolve_genome_root(genome_root: str | Path | None = None) -> Path:
    if genome_root:
        return Path(genome_root)
    env = os.environ.get("DUPLEXAGENT_GENOME")
    if env:
        return Path(env)
    return DEFAULT_GENOME


@dataclass
class Harness:
    genome: Genome
    policy: Any  # PolicyModule
    intake: Any  # IntakeModule
    hold: Any  # HoldModule
    worker: Any  # WorkerModule
    deliver: Any  # DeliverModule
    memory_cls: type = Memory
    assist_cls: type = Assist
    overrides: tuple[str, ...] = ()
    conductor: Any = None  # ConductorModule (None only for hand-built Harness objects: the engine then uses the default)

    def new_memory(self) -> Any:
        return self.memory_cls(self.genome)

    def new_assist(self) -> Any:
        """Per-session (stateful like Memory). Disabled unless the genome's assist/config.json says otherwise."""
        return self.assist_cls(self.genome)


def load_harness(genome_root: str | Path | None = None) -> Harness:
    genome = Genome(resolve_genome_root(genome_root))
    classes: dict[str, type] = {}
    overrides: list[str] = []
    for module, default in _DEFAULT_CLASSES.items():
        cls = _load_override(genome, module)
        if cls is not None:
            overrides.append(module)
        classes[module] = cls or default
    return Harness(
        genome=genome,
        policy=classes["policy"](genome),
        intake=classes["intake"](genome),
        hold=classes["hold"](genome),
        worker=classes["worker"](genome),
        deliver=classes["deliver"](genome),
        memory_cls=classes["memory"],
        assist_cls=classes["assist"],
        overrides=tuple(overrides),
        conductor=classes["conductor"](genome),
    )


__all__ = ["DEFAULT_GENOME", "GENOMES", "MODULES", "QWEN_REALTIME_GENOME", "Genome", "Harness", "load_harness", "resolve_genome_root"]
