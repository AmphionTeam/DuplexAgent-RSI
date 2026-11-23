name: weather
triggers: weather, forecast, temperature, rain
kinds: research
tool: {"type": "function", "function": {"name": "get_weather", "description": "Weather for one city.", "parameters": {"type": "object", "properties": {"city": {"type": "string", "description": "City name as the user said it."}}, "required": ["city"]}}}
---
Call get_weather. Pass the city as spoken. Report the condition and temperature for the day the user asked about.
