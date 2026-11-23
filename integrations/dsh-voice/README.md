# DuplexAgent voice for DeepSeek Harness

A native DeepSeek Harness (DSH) plugin, `@local/duplexagent-dsh-voice`. DSH starts the
DuplexAgent front-desk voice with the app; spoken software tasks become DSH conversations
you can watch, with progress, corrections (a steer into the running Turn), cancel and
results back in voice. Questions, lookups and sums stay on the text model.

Setup, settings and troubleshooting: the repository README, section
"Voice collaboration in DeepSeek Harness". In short:

```bash
./scripts/install-dsh-plugin.sh        # from the repository root
$EDITOR ~/.duplexagent/dsh-voice.env   # DashScope and OpenRouter keys (or key file paths)
# restart DSH; click the companion to talk
curl -s http://127.0.0.1:8791/health
```

## Files

| File | Role |
|---|---|
| `index.js` | host side: the token-protected bridge on `127.0.0.1:8791` (`/run`, `/events`, `/cancel`, `/sessions`, `/health`) and the voice process (`python -m duplexagent.integrations.dsh_voice`) |
| `client.js` | web client: opens the DSH conversation a new task runs in |
| `cordis.patch.yml` | registers the plugin in the DSH loader |

The bridge writes its address and token to `~/.duplexagent/dsh-bridge.json` (mode 600) and
removes it on exit. It listens on localhost only. The voice process finds it there, or in
`DUPLEX_DSH_BRIDGE` / `DUPLEX_DSH_TOKEN`.

Without DSH, `duplexagent voice --surface ui` runs the same voice in the browser on another
agent (`DUPLEXAGENT_AGENT=cursor`, `codex`, ...).
