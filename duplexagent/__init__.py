"""DuplexAgent: a modular, self-improving harness for frontend-backend
collaboration in full-duplex speech agents.

Layers
------
core      typed event protocol, task ledger, tracing, session engine
harness   the seven modules whose config/code form the editable *genome*
frontends adapters for realtime speech APIs (Qwen, OpenAI, StepFun, Gemini Live) and the simulator
backends  asynchronous workers (mock, OpenAI-compatible agent + skills)
sim       scenario schema, simulator, scorer, failure signatures, scenario generation
rsi       the outer improvement loop (observe/diagnose/propose/validate/execute/gate/ledger)
"""

__version__ = "1.0.0a0"
