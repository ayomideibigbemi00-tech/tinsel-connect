# Roadmap

Legend: ✅ done · 🟡 built, needs real-hardware check · ⬜ not started

## M1 Architecture and environment
✅ Architecture, repo, docs, decisions · ✅ Hardware inspection and model benchmark on ETA-01 (`gemma4:e4b` chosen)

## M2 AI backend
✅ Engine with tool calling, streaming, conversations, memory, API, error handling, tests · ✅ Ollama install and default model choice · ✅ 36-case Agent Evaluation Harness (`benchmarks/eval_suite.py`)

## M3 Windows agent
✅ Registration/pairing, secure connection, apps, projects, file search, file operations, organise + undo, approved commands, screenshots, system info, reporting, permissions · ✅ Running on ETA-01 with autostart

## M4 Frontend
✅ Monochrome PWA UI with Control Deck, Spotify Queue popover, chat, voice, tasks, approvals, devices, memory, files, activity log, settings, responsive (iOS 16px no-zoom)

## M5 iPhone connectivity
✅ Pairing, HTTPS via Tailscale Serve, live progress · ✅ Zero-knowledge E2EE Cloudflare Workers Relay + standalone `TinselConnectBeta.exe` QR onboarding

## M6 Advanced
✅ Voice (Whisper on CPU, phone fallback, spoken replies) · ✅ Multi-step tasks (research → save; find → send; multi-song Spotify queue) · ✅ Web search, Openverse image search, and scraping · ✅ Document reading (txt/md/docx; PDF with pypdf)
✅ Web Push notifications when the app is closed (iOS 16.4+, home-screen PWA, VAPID keys)
✅ Scheduled actions and reminders ("remind me in 20 minutes …", daily schedules)
✅ Hybrid semantic memory & document RAG (SQLite FTS5 + local Ollama embeddings via Reciprocal Rank Fusion)
✅ Summarise-a-document tool (`summarise_document`)
✅ More app & laptop control (Steam/Epic/Desktop/App Paths launcher, window control, clipboard sync, exact volume/mute & brightness, undo organise, sleep/shutdown/keep-awake, Wake-on-LAN, phone→laptop upload, system toggles, multimodal screen vision) · ✅ iOS Shortcut endpoint (`/api/ask`) for Siri
✅ Local wake word module (`agent/wakeword.py`)

## M7 Hardening
✅ Automated security tests (auth, sandbox, SSRF, structural taint tracking including visual screenshot injection) · ✅ DNS-rebinding pinning (`hub/web.py`) · ✅ Backup/export of the hub database (`GET /api/backup`) · ✅ Full-stack CI (Python + JS + Cloudflare Relay TypeScript + offline eval) · ⬜ Long-duration load and soak test
