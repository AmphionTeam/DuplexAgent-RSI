name: news
triggers: news, headline, headlines, happening, what's new, today in, this week, breaking, 新闻, 头条, 发生了什么, 最近, 本周, 突发
kinds: research
tool: {"type": "function", "function": {"name": "get_news", "description": "Today's or this week's news on a topic (Bocha web search restricted to fresh results). Returns headlines with site and publish time.", "parameters": {"type": "object", "properties": {"topic": {"type": "string", "description": "Topic or 'top news'"}, "period": {"type": "string", "description": "oneDay | oneWeek", "default": "oneDay"}}, "required": ["topic"]}}}
---
Call get_news exactly once for anything about news or current events (sources may be in either language; answer in the user's language). Pick the two or three most important distinct headlines, say each in one short sentence with the source name, newest first. Do not read URLs or timestamps aloud.
