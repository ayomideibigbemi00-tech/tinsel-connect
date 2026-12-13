# Tinsel Connect

A local-first personal assistant that lives across your devices. You talk to it from your
iPhone (or any browser), and it does things on your Windows laptop: opens projects, finds
and sends files, organises folders, runs approved commands, takes screenshots, searches and
reads the web, and remembers what matters. Its default name is **Lumen**; you can rename it.

Everything runs on your own laptop and costs nothing: no paid AI, no cloud database, no
account except free Tailscale for reaching the laptop securely from your phone.

```
 iPhone (PWA) ──HTTPS over Tailscale──▶ Hub (FastAPI, laptop) ──WebSocket──▶ Windows agent
                                         │  engine · memory · tasks · approvals   (allow-listed actions)
                                         └─ Ollama (local model) · web search/scrape
```

## Status

| Piece | State |
|---|---|
| Hub: chat engine, tool calling, tasks, approvals, memory, audit log, API | Built and tested (mocked model) |
| Windows agent: apps, projects, files, organise, commands, screenshots, system info | Running on ETA-01 (starts at logon); tests pass on Ubuntu and Windows CI and on ETA-01 |
| Phone web app (PWA): chat, voice, tasks, approvals, devices, memory, files, settings | Built; checked in an iPhone-sized browser; **not yet installed on the iPhone** |
| Local model via Ollama | Running on ETA-01: `gemma4:e4b` chosen by benchmark (12/12 commands right, ~2 s replies, on the GPU) |
| Works with no model at all | Yes: a built-in command parser handles the core commands |
| Web search and scraping | Built (DuckDuckGo HTML, no key); pages treated as untrusted |
| Voice | Built: laptop Whisper (optional install) with the phone's own recognition as fallback; replies read aloud by the phone |
| Push notifications when the app is closed | Not yet (see ROADMAP) |

See [ROADMAP.md](ROADMAP.md) for what's next and [SETUP.md](SETUP.md) to install it.

## Quick start (Windows laptop)

```powershell
git clone https://github.com/ayomideibigbemi00-tech/tinsel-connect
cd tinsel-connect
powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -InstallOllama -Voice
scripts\windows\start-hub.ps1          # prints a pairing code for your phone
```

Then pair the agent, start it, and connect the iPhone as described in [SETUP.md](SETUP.md).

## Things to say

- "Open VS Code on my laptop and open the Tinsel project."
- "Take a screenshot of my laptop."
- "Find the document I downloaded yesterday and send it to me."
- "Organise my Downloads folder." (shows a plan; "go ahead" applies it after you approve)
- "Run the tests in my current project." (asks for approval unless you trust it)
- "What was I working on yesterday?"
- "Research local AI models and save it to my research folder."
- "Scrape https://example.com" / "Search the web for …"
- "Remember that I prefer short answers."

## Docs

[ARCHITECTURE](ARCHITECTURE.md) · [SETUP](SETUP.md) · [SECURITY](SECURITY.md) ·
[TESTING](TESTING.md) · [DECISIONS](DECISIONS.md) · [ROADMAP](ROADMAP.md) ·
[CHANGELOG](CHANGELOG.md)
