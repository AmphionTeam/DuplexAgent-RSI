"""DuplexAgent: a modular, self-improving harness for frontend-backend
collaboration in full-duplex speech agents.

Layers
------
core      typed event protocol, task ledger, tracing, session engine
harness   the eight modules whose config/code form the editable *genome*
decisions typed decision specs, the decision engine and its transports (JEV, replay, lexical)
frontends adapters for realtime speech APIs (Qwen, OpenAI, StepFun, Gemini Live) and the simulator
backends  asynchronous workers (mock, OpenAI-compatible model + skills, coding agents)
sim       scenario schema, simulator, scorer, failure signatures, scenario generation
rsi       the outer improvement loop (observe/diagnose/propose/validate/execute/gate/ledger)
"""

__version__ = "0.2.0"
