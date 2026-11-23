#!/usr/bin/env bash
# Install (or remove) the DuplexAgent voice plugin in a DeepSeek Harness profile.
#
#   ./scripts/install-dsh-plugin.sh                 # profile ~/.dsh/profiles/desktop
#   ./scripts/install-dsh-plugin.sh --profile DIR
#   ./scripts/install-dsh-plugin.sh --uninstall
#
# It links integrations/dsh-voice into the profile (package.json dependency, bundle list,
# node_modules symlink) and writes a settings template to ~/.duplexagent/dsh-voice.env when
# there is none. It never writes a key. Restart DSH afterwards.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROFILE="$HOME/.dsh/profiles/desktop"
ACTION=install
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --uninstall) ACTION=uninstall; shift ;;
    -h|--help) sed -n 2,10p "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

PKG="@local/duplexagent-dsh-voice"
PLUGIN="$ROOT/integrations/dsh-voice"
if [[ ! -f "$PROFILE/package.json" ]]; then
  echo "no DSH profile at $PROFILE (open DeepSeek Harness once, or pass --profile DIR)" >&2
  exit 1
fi
PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"

[[ -f "$PROFILE/package.json.bak" ]] || cp "$PROFILE/package.json" "$PROFILE/package.json.bak"
"$PY" - "$PROFILE/package.json" "$PKG" "$PLUGIN" "$ACTION" <<'EOF'
import json, sys
path, pkg, plugin, action = sys.argv[1:]
with open(path, encoding="utf-8") as f:
    data = json.load(f)
deps = data.setdefault("dependencies", {})
bundles = data.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
if action == "install":
    deps[pkg] = f"link:{plugin}"
    if pkg not in bundles:
        bundles.append(pkg)
else:
    deps.pop(pkg, None)
    if pkg in bundles:
        bundles.remove(pkg)
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
    f.write("\n")
EOF

LINK="$PROFILE/node_modules/$PKG"
if [[ "$ACTION" == uninstall ]]; then
  rm -f "$LINK"
  echo "removed $PKG from $PROFILE. Restart DSH."
  exit 0
fi
mkdir -p "$(dirname "$LINK")"
ln -sfn "$PLUGIN" "$LINK"

SETTINGS="$HOME/.duplexagent/dsh-voice.env"
if [[ ! -f "$SETTINGS" ]]; then
  mkdir -p "$(dirname "$SETTINGS")"
  cat > "$SETTINGS" <<'EOF'
# DuplexAgent voice inside DeepSeek Harness. Give each key as a variable or as a file path.
# DASHSCOPE_API_KEY=
# DUPLEXAGENT_QWEN_KEY_FILE=/path/to/dashscope.key
# OPENROUTER_API_KEY=
# DUPLEXAGENT_KEY_FILE=/path/to/openrouter.key
# New DSH conversations open in this directory (default: DSH's own).
# DUPLEX_DSH_CWD=/path/to/project
# HTTP proxy for OpenRouter / JEV where they are region-restricted.
# DUPLEXAGENT_PROXY=http://127.0.0.1:7890
EOF
  chmod 600 "$SETTINGS"
  echo "wrote a settings template: $SETTINGS (fill in the two keys)"
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]] || ! "$ROOT/.venv/bin/python" -c "import fastapi, uvicorn" 2>/dev/null; then
  echo "note: the plugin runs $ROOT/.venv/bin/python with the demo extras:"
  echo "      python3.12 -m venv .venv && .venv/bin/pip install -e '.[demo]'"
fi
echo "installed $PKG in $PROFILE -> $PLUGIN. Restart DSH; the pet appears, click it to talk."
