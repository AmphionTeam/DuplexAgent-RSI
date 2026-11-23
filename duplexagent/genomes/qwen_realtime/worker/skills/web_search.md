name: web_search
triggers: search, look up, latest, news, who won, current, today, price, stock, 搜索, 搜一下, 查一下, 查查, 最新, 谁赢, 现在, 价格, 股价
kinds: research
tool: {"type": "function", "function": {"name": "web_search", "description": "Search the web for recent or factual information.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}
---
Search once with a focused query. Prefer primary sources. Give the date of the information if it is time-sensitive.
