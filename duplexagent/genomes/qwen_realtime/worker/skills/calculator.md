name: calculator
triggers: calculate, compute, how much, times, plus, minus, divided, percent, square root, sum, 计算, 算一下, 等于, 乘, 乘以, 加上, 减去, 除以, 百分之, 平方根, 总共, 多少钱
kinds: compute
tool: {"type": "function", "function": {"name": "calculate", "description": "Evaluate an arithmetic expression exactly.", "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}}}
---
Use the calculate tool for any arithmetic with more than one step or numbers above 100. Report the exact result; round money to two decimals.
