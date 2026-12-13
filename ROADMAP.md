# Roadmap

Legend: ✅ done · 🟡 built, needs real-hardware check · ⬜ not started

## M1 Architecture and environment
✅ Architecture, repo, docs, decisions · ✅ Hardware inspection and model benchmark on ETA-01 (gemma4:e4b chosen)

## M2 AI backend
✅ Engine with tool calling, conversations, memory, API, error handling, tests · ✅ Ollama install and default model choice

## M3 Windows agent
✅ Registration/pairing, secure connection, apps, projects, file search, file operations, organise, approved commands, screenshots, system info, reporting, permissions · ✅ Running on ETA-01 with autostart

## M4 Frontend
✅ Chat, tasks, approvals, devices, memory, files, activity log, settings, responsive

## M5 iPhone connectivity
✅ Pairing, HTTPS via Tailscale Serve (script), live progress · 🟡 Test from mobile data

## M6 Advanced
✅ Voice (Whisper on laptop, phone fallback, spoken replies) · ✅ Multi-step tasks (research → save; find → send) · ✅ Web search and scraping · ✅ Document reading (txt/md/docx; PDF with pypdf)
⬜ Web Push notifications when the app is closed (iOS 16.4+, home-screen PWA, VAPID keys)
⬜ Scheduled actions ("every morning, summarise …")
⬜ Embedding search for memories and saved pages
⬜ Summarise-a-document tool that chains read → model summary → save without the model copying text
⬜ More app control (window focus, volume, media keys) and an iOS Shortcut for "Hey Siri, ask Lumen"
⬜ Wake word ("Lumen") on the laptop microphone

## M7 Hardening
✅ Automated security tests (auth, sandbox, SSRF, injection) · ⬜ DNS-rebinding pinning · ⬜ Backup/export of the hub database · ⬜ Load and soak test
