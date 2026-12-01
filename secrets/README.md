Optional key files, one key per file, with no surrounding quotes. Environment variables always take precedence.

| File | Environment variable | Used for |
|---|---|---|
| `dashscope.key` | `DASHSCOPE_API_KEY` | Qwen Realtime speech frontend (default) |
| `openrouter.key` | `OPENROUTER_API_KEY` | Default text worker model, JEV decisions, and simulated exam speech |
| `openai.key` | `OPENAI_API_KEY` | OpenAI Realtime (`DUPLEXAGENT_FRONTEND=openai`) |
| `stepfun.key` | `STEPFUN_API_KEY` | StepFun Realtime (`DUPLEXAGENT_FRONTEND=stepfun`) |
| `gemini.key` | `GEMINI_API_KEY` | Google Gemini Live (`DUPLEXAGENT_FRONTEND=gemini`) |
| `bocha.key` | `BOCHA_API_KEY` | Web search and news in the demo (optional; returns `search_unavailable:no_bocha_key` if unset) |

Alternatively, put the same variables in `.env` at the repository root (loaded automatically by `duplexagent` and `./scripts/run.sh`). All files in this directory except `README.md` are git-ignored.
