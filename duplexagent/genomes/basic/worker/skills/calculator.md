name: calculator
triggers: calculate, compute, how much, times, plus, minus, divided, percent, square root, sum
kinds: compute
tool: {"type": "function", "function": {"name": "calculate", "description": "Evaluate an arithmetic expression exactly.", "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}}}
---
Use calculate for arithmetic with more than one step. Report the exact result.
