# Testing

```bash
pip install -e ".[dev]"
python -m pytest -q        # full suite
ruff check src tests scripts
```

CI runs both on Ubuntu and Windows (`.github/workflows/ci.yml`).

## What the suite covers

| File | Covers |
|---|---|
| `test_auth.py` | Pairing codes (single use, expiry, normalisation), rate limiting, token hashing, revocation, client vs agent tokens |
| `test_api.py` | Auth on every endpoint, pairing API, security headers, settings and trust rules, memory CRUD and secret refusal, the full chat flow with an in-process agent and approval, signed file links, revocation, client WebSocket, voice fallback |
| `test_engine.py` | The success workflow, honest offline failure, no paired device, approval and rejection, trusted tools, always-confirm deletes, prompt injection from a web page, private-file-to-web exfiltration guard, invalid tool calls, step limit, multi-step research → save, memory context, persistence across restart |
| `test_agent_actions.py` | Sandbox escapes (`..`, absolute, symlink), deny list, find/organise/write/delete/move semantics, undo log and trash, command allow-list, exit codes, current project, cancellation kills the process, docx reading, sending files, project discovery |
| `test_web.py` | SSRF blocking (12 address shapes), redirect to private address, text/link/selector extraction, DuckDuckGo parsing |
| `test_models.py` | Ollama request/response mapping, tool-call parsing, `<think>` stripping, errors, fallback to rules |
| `test_rules.py` | The built-in command parser on the brief's example phrases |
| `test_e2e.py` | Real uvicorn hub + real agent client over WebSockets + HTTP like the phone: the success workflow and cancelling a running command |
| `test_misc.py` | Token encryption at rest (DPAPI on Windows), memory search, activity |

The model is mocked in tests (`ScriptedModel`, mocked Ollama transport). Real-model quality
is measured separately by `scripts/benchmark_models.py` on the laptop.

## Manual checks still to do on real hardware

1. Run `setup.ps1` on ETA-01, pair the agent, and run the brief's success workflow from the
   iPhone over mobile data (not Wi-Fi) through Tailscale.
2. Screenshot from the iPhone while the laptop is unlocked, and while it is locked (expect
   an honest failure).
3. Voice from the iPhone with and without `-Voice` installed.
4. Kill the agent mid-task, and restart the hub mid-task: both must report honestly.
5. Benchmark models and record results in `benchmarks/`.
