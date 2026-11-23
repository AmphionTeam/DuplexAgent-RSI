#!/usr/bin/env bash
# Browser dashboard on http://127.0.0.1:8789
#   ./scripts/run.sh
#   ./scripts/run.sh --surface pet
#   DUPLEXAGENT_FRONTEND=openai ./scripts/run.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi

# Same OpenRouter key as the worker. Export an empty URL to skip JEV.
if [[ -z "${DUPLEXAGENT_DECISION_URL+x}" ]]; then
  export DUPLEXAGENT_DECISION_URL="https://openrouter.ai/api/v1/systemone"
fi
if [[ -z "${DUPLEXAGENT_DECISION_MODEL+x}" ]]; then
  export DUPLEXAGENT_DECISION_MODEL="typesafe/jev-1.14"
fi

if [[ -z "${VIRTUAL_ENV:-}" && -x "$ROOT/.venv/bin/python" ]]; then
  # shellcheck disable=SC1091
  source "$ROOT/.venv/bin/activate"
fi

exec python3 -m duplexagent.demo_qwen.server "$@"
