# Changelog

## 0.2.0 (2026-12-14)

- **Full access** (agent `access: "full"`, now the default; `"limited"` restores the old
  allow-lists): any folder in the user profile via `Home/...`, any installed app by its
  Start Menu name, and a new `run_shell` tool for PowerShell commands. Every command asks
  on the phone first and can't be trusted away; its output taints the turn like web
  content. AppData, `.ssh` and cloud credential folders join the deny list.
- Rules parser understands `powershell: <command>`.
- The deny list is checked below the matching root, so roots inside a denied folder work.

## 0.1.2 (2026-12-14)

- Fix: laptop voice failed on every recording ("unable to transcribe"). PyAV 19 removed an
  argument that faster-whisper 1.2.1 still passes; the voice extra now pins `av<19`.
- Speech-to-text runs on the CPU by default (the GPU holds the language model); if a GPU
  is chosen and its libraries are missing, it falls back to the CPU.
- If laptop transcription fails for any reason, the hub returns 503 and the app switches to
  the phone's own recognition for the session; short recordings now say so.

## 0.1.1 (2026-12-13)

- Default model is now `gemma4:e4b`, chosen by benchmark on ETA-01.
- `setup.ps1 -Dev` installs the test tools; troubleshooting for sleep and mis-paired agents.
- Benchmark re-reads VRAM use after the run (the cold-load figure can be partial).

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
- 95 automated tests.
