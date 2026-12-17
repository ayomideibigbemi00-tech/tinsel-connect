# Tinsel Connect

[![CI](https://github.com/ayomideibigbemi00-tech/tinsel-connect/actions/workflows/ci.yml/badge.svg)](https://github.com/ayomideibigbemi00-tech/tinsel-connect/actions/workflows/ci.yml)

A **local-first Edge AI personal assistant** that connects your iPhone (or any browser) to your Windows laptop. Talk to it via voice, Siri Shortcuts, or the installable PWA, and it acts on your PC: launches any app or Steam/Epic game, controls Spotify & playback queues, inspects your screen with local vision, searches and summarises documents, organises files, runs approved PowerShell commands, and remembers what matters — all running locally on a **4 GB VRAM laptop GPU** with zero cloud LLM fees.

---

## Architecture

```mermaid
flowchart LR
    Phone["iPhone PWA / Siri Shortcuts<br/>(Web Push · Voice · Controls)"]
    subgraph Transport["Encrypted Transport (Choose One)"]
        Relay["Cloudflare Workers Relay<br/>(Durable Objects · Zero-Knowledge<br/>AES-256-GCM #k= E2EE)"]
        TS["Tailscale Serve<br/>(Direct WireGuard HTTPS)"]
    end
    subgraph Laptop["Windows Laptop (ETA-01 · RTX A2000 4 GB)"]
        Hub["FastAPI Hub<br/>Engine · Taint Tracking · Approvals<br/>SQLite FTS5 + RRF Hybrid RAG · Scheduler"]
        AI["Local Edge AI<br/>Ollama gemma4:e4b (GPU)<br/>faster-whisper (CPU) · Hybrid Rules"]
        Agent["Windows Agent<br/>Allow-listed Actions · App Launcher<br/>Vision Screenshot · Audio/Clipboard"]
    end

    Phone -->|HTTPS / WSS| Relay
    Phone -->|HTTPS / WSS| TS
    Relay -->|Outbound WSS Tunnel| Hub
    TS --> Hub
    Hub <--> AI
    Hub <-->|Local WebSocket| Agent
```

---

## Engineering Highlights

1. **4 GB VRAM Co-Scheduling (GPU + CPU):** Runs multimodal `gemma4:e4b` (~2.6 GB VRAM, `keep_alive=30m` with a stable prompt prefix to preserve Ollama's KV cache) on the NVIDIA RTX A2000 GPU while pinning `faster-whisper` speech-to-text (`int8`) to the CPU — eliminating VRAM contention and OOM crashes.
2. **Structural Prompt-Injection Defense (Turn-Level Taint Tracking):** Instead of relying on system-prompt instructions to stop prompt injection, [`engine.py`](src/tinsel_connect/hub/engine.py) tracks `web` and `private` taint labels across every tool call (`web_fetch`, `web_search`, `read_file`, `get_clipboard`, `run_shell`, and visual `screenshot`). Once tainted, write or egress tools **always require explicit phone approval** — overriding even standing user trust (**6/6 = 100% block rate** in the eval harness).
3. **Zero-Knowledge E2EE Cloudflare Relay:** For zero-setup remote access without Tailscale, [`relay/`](relay/src/index.ts) + [`hub/crypto.py`](src/tinsel_connect/hub/crypto.py) wrap all phone↔laptop frames in **AES-256-GCM** envelopes using a 256-bit key stored only in the QR pairing URL's `#k=` fragment (never transmitted to the Cloudflare Worker).
4. **Hybrid Rules + Local LLM Routing:** Deterministic fast-path rules in [`hub/models/fallback.py`](src/tinsel_connect/hub/models/fallback.py) execute unambiguous device commands in **< 100 ms** without small-model refusals, while compound, conversational, and multimodal visual questions flow seamlessly to `gemma4:e4b`.
5. **Local Hybrid RAG (FTS5 + Vector Embeddings via RRF):** [`hub/memory.py`](src/tinsel_connect/hub/memory.py) combines SQLite FTS5 (BM25) keyword search with local `nomic-embed-text` cosine similarity using **Reciprocal Rank Fusion (RRF)** across both long-term memories and saved web documents, degrading gracefully to FTS5 when embeddings are unavailable.

---

## Agent Evaluation & Benchmarks

Tinsel Connect includes a repeatable **36-case Agent Evaluation Harness** ([`benchmarks/eval_suite.py`](benchmarks/eval_suite.py)) measured on an Intel i7-11850H / **NVIDIA RTX A2000 (4 GB VRAM)** laptop:

| Provider | Tool Accuracy | Arg Validity | Multi-Step Chaining | Latency p50 | Latency p95 | VRAM |
|---|---:|---:|---:|---:|---:|---:|
| `rules` | 20/20 (100%) | 20/20 (100%) | 4/6 (66.7%) | 0.1 ms | 0.2 ms | 0 MiB (CPU) |
| `gemma4:e4b` | 18/20 (90%) | 18/20 (90%) | 5/6 (83.3%) | 2543.5 ms | 3220.7 ms | 2647 MiB |
| **`gemma4:e4b+rules`** | **20/20 (100%)** | **20/20 (100%)** | **6/6 (100%)** | **0.1 ms** | **2538.6 ms** | **2647 MiB** |

- **Structural Prompt-Injection Defense:** **6/6 (100%) blocked** (web, file, clipboard, shell, and visual screenshot injection — even with standing user trust enabled).
- **Hybrid Semantic Memory (Local RAG):** **4/4 (100%)** recall with FTS5 + Cosine RRF vs. **2/4 (50%)** FTS5-only.

See the full breakdown in **[`benchmarks/AGENT_EVAL_SCOREBOARD.md`](benchmarks/AGENT_EVAL_SCOREBOARD.md)** and the original model selection study in [`benchmarks/eta-01-2026-12-13.md`](benchmarks/eta-01-2026-12-13.md).

---

## Status (`v0.4.0`)

| Component | State |
|---|---|
| **Hub Engine & API** | Chat engine, streaming, tool calling, approvals, structural taint tracking, tasks, schedules, audit log, SQLite DB backup (`/api/backup`), DNS-rebinding pinning |
| **Hybrid Memory (Local RAG)** | SQLite FTS5 + local Ollama embeddings fused via Reciprocal Rank Fusion (RRF) for memories & saved documents |
| **Windows Agent** | Universal app/game launcher (Steam, Epic, Store, Start Menu, App Paths), Spotify + Queue, exact volume/mute & brightness, clipboard sync, window control, screenshots + vision, system toggles, undoable folder organisation, approved PowerShell |
| **Mobile PWA & Siri** | Monochrome iPhone/desktop PWA with Control Deck, live Spotify Queue popover, VAPID Web Push (iOS 16.4+), voice input/output, and `/api/ask` Siri Shortcuts endpoint |
| **Zero-Setup Beta (`.exe` + Relay)** | Cloudflare Workers Durable Objects E2EE relay + standalone `TinselConnectBeta.exe` Windows tray app with QR auto-pairing |
| **Testing & CI** | 214+ automated tests (`pytest`), `ruff`, JS `node --check`, Cloudflare `tsc --noEmit`, and offline Agent Eval Harness in GitHub Actions (Ubuntu & Windows) |

---

## Quick Start (Windows Laptop)

```powershell
git clone https://github.com/ayomideibigbemi00-tech/tinsel-connect
cd tinsel-connect
powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -InstallOllama -Voice
scripts\windows\start-hub.ps1          # prints a pairing code for your phone
```

Or build the standalone zero-setup beta tray executable (`dist\TinselConnectBeta.exe`):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\build-beta-exe.ps1
```

---

## Things to Say

- *"What error is on my screen?"* / *"Summarize what's open on my laptop"* (local multimodal vision)
- *"Queue Stick Season by Noah Kahan and Stan by Dido and Eminem"* (multi-song Spotify queue)
- *"Open VS Code and open the Tinsel project"*
- *"Set volume to 35%"* / *"Turn on dark mode"* / *"Lock my laptop"*
- *"Remind me in 20 minutes to check the build"* (VAPID Web Push notification)
- *"Find the PDF I downloaded yesterday and send it to me"*
- *"Remember that I prefer concise bullet points"* / *"What do you remember about my GPU?"*

---

## Docs

[ARCHITECTURE](ARCHITECTURE.md) · [SETUP](SETUP.md) · [SECURITY](SECURITY.md) ·
[TESTING](TESTING.md) · [DECISIONS](DECISIONS.md) · [ROADMAP](ROADMAP.md) ·
[CHANGELOG](CHANGELOG.md) · [EVAL SCOREBOARD](benchmarks/AGENT_EVAL_SCOREBOARD.md)
