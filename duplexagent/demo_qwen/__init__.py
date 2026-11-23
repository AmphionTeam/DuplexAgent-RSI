"""Browser demo and desktop companion.

The speech frontend is any provider in ``frontends/providers.py``. The harness runs the
``qwen_realtime`` genome. The worker is an OpenAI-compatible text model, with calculator,
weather, search and news tools, and coding agents in windows.

Nothing under ``core/``, ``harness/``, ``frontends/``, ``live/``, ``rsi/`` or ``sim/``
imports this package.
"""
