Optional key files, one key per file, no quotes. Environment variables win.

| File | Variable | Used for |
|---|---|---|
| `dashscope.key` | `DASHSCOPE_API_KEY` | Qwen Realtime, and Qwen Code |
| `openrouter.key` | `OPENROUTER_API_KEY` | Worker and JEV |
| `openai.key` | `OPENAI_API_KEY` | GPT Realtime, only when `DUPLEXAGENT_FRONTEND=openai` |
| `bocha.key` | `BOCHA_API_KEY` | Web search and news. The server starts without it; those two tools then return `search_unavailable:no_bocha_key`. |

`.env` in the repository root is the other place to put the same variables. `./scripts/run.sh` loads it.
