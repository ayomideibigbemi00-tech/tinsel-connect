# Decisions

Each entry: what was decided, why, and what would change it.

1. **Hub on the laptop, agent as a separate process.** The hub could run elsewhere later;
   keeping the agent separate means the hub never needs desktop access, and the agent never
   needs to accept inbound connections. Revisit if a second always-on machine appears.
2. **Tailscale Serve for phone access, hub bound to 127.0.0.1.** Free, gives the iPhone
   real HTTPS (needed for the microphone and the PWA) and keeps the hub off the public
   internet with no port forwarding. Alternative if Tailscale is unwanted: Cloudflare Tunnel
   with Access (free, but puts Cloudflare in the path).
3. **Pairing codes + per-device bearer tokens, stored hashed.** Simple, revocable per
   device, no passwords. Tokens are 256-bit random, so plain SHA-256 is enough.
4. **SQLite (WAL) with FTS5 instead of PostgreSQL and a vector DB.** One person, one file,
   zero setup, easy backup. FTS5 keyword search is enough for memories of this size;
   embeddings come later behind one function.
5. **A rules parser as fallback model.** E said the model doesn't need to be very good; the
   ecosystem must work. With rules, the core commands work instantly with no model at all
   and keep working when Ollama is stopped or loading.
6. **Default model `qwen3:4b` (provisional).** About 2.5 GB at Q4, fits the 4 GB RTX A2000
   with a modest context, and has native tool calling in Ollama. To be confirmed by
   `scripts/benchmark_models.py` on ETA-01 against `gemma4:e4b`, `llama3.2:3b` and
   `qwen3:1.7b`; the winner becomes the default. Models unload after 5 idle minutes.
7. **No arbitrary shell, ever.** Commands are named argv lists in the agent's config;
   apps are an allow-list; paths must resolve inside approved folders. The model chooses
   *which* approved thing to do, never *what code* to run.
8. **Two independent permission layers.** The hub decides whether to ask you (risk +
   taint); the agent enforces its own allow-lists and folder boundaries regardless.
9. **Taint rule for prompt injection.** After web/file content enters a turn, any action
   that changes something needs approval; after private file content enters, anything that
   sends to the web needs approval. This does not depend on the model resisting injection.
10. **Deletes go to a recoverable trash; organising writes an undo log.** Destructive
    actions are rare, always approved, and reversible.
11. **Vanilla JavaScript PWA, no build step** (instead of the suggested React/TypeScript).
    The hub serves the files directly, so installing on the laptop needs no Node toolchain,
    and there are no front-end dependencies to update. Revisit if the UI grows large.
12. **Voice: faster-whisper on the laptop, phone recognition as fallback, phone TTS.** Free
    and private by default; still works before the optional voice install. Piper TTS on
    the laptop is deferred because the phone's own voice is good and costs no latency.
13. **Web search via DuckDuckGo's HTML endpoint.** Free and keyless; it may rate-limit.
    A self-hosted SearXNG is the upgrade path if it becomes unreliable.
14. **Separate repo from TinselFL-Edu.** Different product, different release cycle.
