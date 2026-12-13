# Architecture

## Components

| Component | Code | Runs on | Job |
|---|---|---|---|
| Hub | `src/tinsel_connect/hub/` | Laptop (later: any always-on machine) | The single assistant identity: engine, memory, tasks, approvals, API, serves the web app |
| AI engine | `hub/engine.py`, `hub/models/` | Hub | Builds context, calls the model with tools, enforces permissions, loops until done |
| Model providers | `hub/models/` | Hub | `OllamaProvider` (local), `RulesProvider` (no model), `FallbackProvider` (Ollama, then rules) |
| Tool catalogue | `hub/tools.py` | Hub | Every action with its JSON schema, where it runs and its risk level |
| Tasks | `hub/tasks.py` | Hub | Every action is a task: status, events, timeouts, retries, cancellation, honest results |
| Memory | `hub/memory.py`, `hub/db.py` | Hub | SQLite (WAL) + FTS5: conversations, memories, documents, activity |
| Devices | `hub/devices.py` | Hub | Live agent connections, device selection, dispatch, online/offline |
| Web | `hub/web.py` | Hub | Search (DuckDuckGo HTML) and scraping with SSRF protection |
| Voice | `hub/voice.py` + `static/app.js` | Hub + phone | faster-whisper on the laptop; phone recognition as fallback; phone TTS |
| Web app | `hub/static/` | Phone / browser | Installable PWA, no build step |
| Device agent | `src/tinsel_connect/agent/` | Each computer | Allow-listed actions inside approved folders; connects out to the hub |

The engine (`hub/engine.py`) does not import FastAPI; the API (`hub/api.py`) is a thin
interface over it, so a different front end (CLI, Shortcuts, a native app) can reuse it.

## A command's journey

"Open VS Code on my laptop and open the Tinsel project", typed or spoken on the iPhone:

1. The PWA `POST`s the text to `/api/conversations/{id}/messages` (bearer token) over HTTPS
   inside the tailnet. The hub stores it and starts a turn in the background (202).
2. The engine builds context: persona, devices and what each allows (projects, apps,
   folders, commands), relevant memories, recent messages.
3. The model (Ollama, or the rules parser if Ollama is down) returns a tool call:
   `open_project(project="tinsel", app="vscode")`.
4. The engine validates the arguments, works out the risk (`safe`), picks the device
   (the online agent that advertises `open_project`), and creates a task.
5. The hub sends `{"type": "task", ...}` down the agent's WebSocket. The agent fuzzy-matches
   "tinsel" to the registered project `tinselfl`, launches `Code.exe <path>` without a
   shell, and replies `{"type": "result", "ok": true, ...}`.
6. The task becomes `succeeded`; the result goes back to the model, which answers.
7. Every step is pushed to the phone over `/ws/client`, so the task card and reply appear live.

If step 3 picks a sensitive tool, the task waits as `awaiting_approval` and the phone shows
Approve / Decline. The turn resumes when you decide.

## Protocol (hub ⇄ agent)

JSON frames over one WebSocket that the agent opens to the hub (so the laptop needs no
inbound port). See `common/protocol.py`. The agent reconnects with exponential backoff and
jitter; tasks queued for an offline device wait up to `offline_queue_s` (5 min) and then fail
with a clear message.

## Data

One SQLite file (`%LOCALAPPDATA%\TinselConnect\hub.db`): devices (token hashes only),
pairing codes, settings, conversations, messages, memories (+FTS5), documents (+FTS5),
tasks, task events, files, audit log. Files sent between devices live next to it in
`files\`. The agent keeps its config, encrypted token, trash and undo logs in
`%LOCALAPPDATA%\TinselConnect\agent\`.

## Growing later

- **More devices**: another computer runs the same agent and pairs with its own code; the
  engine already selects among agents by capability and online status. A macOS agent needs
  only platform branches in `agent/actions.py`.
- **Cloud hub**: the hub is stateless apart from SQLite and the files folder, binds to
  loopback and authenticates every call, so it can move to a small server; agents already
  connect outbound. Postgres would replace `db.py` (plain SQL, no ORM).
- **Better models**: implement `ModelProvider.chat` for any backend; optional hosted APIs
  can be added as another provider without becoming required.
- **Vector search**: `MemoryStore.search_memories` is the single place to add embeddings
  (e.g. `nomic-embed-text` via Ollama) once keyword search is not enough.
