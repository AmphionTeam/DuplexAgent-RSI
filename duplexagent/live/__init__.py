"""Live runs: a real speech API and the real worker, driven by synthesized user speech.

The harness and RSI never import from here; ``live`` composes them. It builds a
:class:`~duplexagent.core.session.HarnessSession` around the provider's adapter, streams
the scenario's audio at real-time rate, and hands the trace to the scorer the simulator
uses (``sim/scorer.py``), so failure signatures are comparable across simulated and live runs.

Modules
  config           LiveConfig: provider, worker endpoint and key, data root, genome
  audio            wav -> PCM16, real-time driver, agent audio capture
  instances        the live frontend (any provider) and the OpenRouter worker
  scenario_runner  run scenarios live: session lifecycle, traces, outcomes
  product          end-to-end checks against a coding agent (``duplexagent live``)
"""

from duplexagent.live.config import LiveConfig

__all__ = ["LiveConfig"]
