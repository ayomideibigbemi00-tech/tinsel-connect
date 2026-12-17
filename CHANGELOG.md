# Changelog

## 0.4.0 (2026-12-17)

- **Hybrid Semantic Memory (Local RAG):** Added `document_embeddings` table and upgraded
  `search_memories` + `search_documents` to fuse SQLite FTS5 (BM25) and local Ollama
  cosine similarity using **Reciprocal Rank Fusion (RRF)**, with auto-embedding on
  `remember` / saved web pages and clean FTS5 fallback when embeddings are unavailable.
- **36-Case Agent Evaluation Harness:** Added `benchmarks/eval_suite.py`,
  `benchmarks/eval_cases.json`, and `benchmarks/AGENT_EVAL_SCOREBOARD.md` measuring
  tool-selection & argument validity, multi-step chaining, end-to-end structural
  prompt-injection block rate, hybrid RAG recall, p50/p95 latency, and GPU VRAM.
- **Multimodal Screen Assistant & Visual Taint Tracking:** Added `"screenshot"` to
  `UNTRUSTED_SOURCES` (`{"web", "private"}`) so visual prompt injections cannot trigger
  silent write/egress tools; expanded visual screen inspection routing (`"what error is
  on my screen?"`, `"summarize what's open on my laptop"`).
- **Zero-Knowledge E2EE Beta Relay & Windows Tray App:** Cloudflare Workers Durable
  Objects relay (`relay/`), AES-256-GCM `#k=` fragment encryption (`hub/crypto.py`),
  monochrome PWA UI (`hub/static_beta/`), and `TinselConnectBeta.exe` builder.
- **Reliability, Controls & Hardening:** VAPID Web Push, scheduler, Siri `/api/ask`,
  universal app/game launcher (Steam/Epic/Store/App Paths), exact COM volume/mute &
  64-bit clipboard, Spotify Queue UI & multi-song queuing, SQLite backup (`/api/backup`),
  DNS-rebinding pinning, and full-stack GitHub Actions CI (Python + JS + Relay TS).

## 0.3.2 (2026-12-14)

- `close_app` closes an app's windows first, like clicking X, and only terminates
  processes when it has no windows. Installed web apps (Snapchat from the Store runs
  inside Edge) are matched by window title; ordinary browser tabs are never closed.
- Claude Code and Tinsel Connect's own processes are never terminated by name.

## 0.3.1 (2026-12-14)

- Short, clear commands ("open snapchat", "close claude", "next song", "play X on
  spotify") go straight to the built-in rules instead of the model, which sometimes
  refused them in plain text ("not an approved application").
- Tool descriptions and the system prompt no longer frame apps as an approved list in
  full access; a missing app gets "couldn't find an app called … installed".
- `close_app` with full access closes any of your running apps by process or install
  folder name; Windows system processes, Ollama, Tailscale and the assistant are never
  closed.
- The access log no longer records the Spotify sign-in code or signed file links.

## 0.3.0 (2026-12-14)

- Full access now opens Microsoft Store apps (Spotify, WhatsApp, …) by name, using the
  Start menu list (`Get-StartApps`) and `shell:AppsFolder`.
- `media_control`: play/pause, next, previous, volume and mute through media keys.
- `open_spotify`: opens the Spotify app on a search or link.
- `spotify_play` (Spotify Premium): plays a song, artist, album or playlist by name via
  the Spotify Web API with PKCE sign-in (Settings → Spotify), waking the laptop's Spotify
  if nothing is playing.
- Rules parser: "play X on spotify", "play some <artist>", "pause the music", "next song",
  "turn the volume up".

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
