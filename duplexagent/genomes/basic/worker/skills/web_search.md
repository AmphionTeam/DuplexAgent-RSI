name: web_search
triggers: search, look up, latest, who won, current, price
kinds: research
tool: {"type": "function", "function": {"name": "web_search", "description": "Search the web.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}
---
Search once with a focused query. Answer from the results. Put URLs in sources, not in spoken_answer.
