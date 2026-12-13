# Changelog

## 0.1.0 (2026-12-13)

First working prototype.

- Hub: FastAPI app with pairing, device tokens, conversations, tool-calling engine,
  approvals, tasks with timeouts/retries/cancellation, memory (FTS5), documents, files,
  audit log, client WebSocket for live updates.
- Model providers: Ollama, built-in rules, and Ollama-with-rules-fallback.
- Windows agent: open projects/apps/URLs, find/list/read/write/move/delete files,
  organise folders with undo log, approved commands with live output, screenshots,
  system info (incl. NVIDIA GPU), send files, lock screen; DPAPI-encrypted token;
  reconnecting WebSocket client.
- Web scraping and search with SSRF protection and prompt-injection containment.
- PWA for iPhone and desktop: chat, voice input, spoken replies, tasks and approvals,
  devices and pairing codes, memory editor, files, activity log, settings, trusted actions.
- Windows setup, startup and Tailscale scripts; model benchmark script.
- 92 automated tests.
