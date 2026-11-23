name: weather
triggers: weather, forecast, temperature, rain, umbrella, 天气, 气温, 温度, 下雨, 预报, 带伞
kinds: research
tool: {"type": "function", "function": {"name": "get_weather", "description": "Weather forecast for one city and one day (Chinese or English city names both work).", "parameters": {"type": "object", "properties": {"city": {"type": "string", "description": "city name as the user said it, e.g. 深圳 or Shenzhen"}, "day": {"type": "string", "description": "today | tomorrow | 后天 | a weekday | ISO date; default today"}}, "required": ["city"]}}}
---
Always call get_weather; never guess weather. Pass the city name as the user said it and the day they asked about; the result describes exactly that day (requested_day / date), so one call is enough. Report temperature in Celsius unless the user used Fahrenheit.
