#!/usr/bin/env bash
# macOS floating window. Closing the window stops the server.
# An HTTP proxy is used only when DUPLEXAGENT_PROXY is set (in the environment or in .env).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "The floating window is macOS only. Use ./scripts/run.sh"
  exit 1
fi

if [[ -n "${DUPLEXAGENT_PROXY:-}" ]]; then
  unset ALL_PROXY all_proxy
fi

exec "$ROOT/scripts/run.sh" --surface pet
