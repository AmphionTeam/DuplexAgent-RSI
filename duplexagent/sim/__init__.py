"""Collaboration simulator.

A test conversation pairs one request type with one interaction pattern.
Linguistic variation and an acoustic input condition are applied after the
expected behaviour is fixed. The Diagnoser turns a trace into a failure
signature (cause, module, pattern). Perception failures are reported and
left out of the collaboration score.

The virtual-time runner needs ``duplexagent.frontends.sim``, which is not in
this release.
"""
