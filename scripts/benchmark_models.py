"""Benchmark local Ollama models for Tinsel Connect on this machine.

Measures what matters for this assistant: does the model pick the right tool with
the right arguments, how fast does it answer, and how much RAM/VRAM does it use.

Usage (with Ollama running):
    python scripts/benchmark_models.py                      # default candidates
    python scripts/benchmark_models.py qwen3:4b llama3.2:3b # specific models
    python scripts/benchmark_models.py --pull               # download missing models first

Writes benchmarks/results-<date>.json and benchmarks/results-<date>.md.
Nothing here is invented: if a model is missing or fails, the report says so.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

import httpx

from tinsel_connect.hub import tools as catalog
from tinsel_connect.hub.models import ModelError, OllamaProvider

DEFAULT_MODELS = ["qwen3:4b", "gemma4:e4b", "llama3.2:3b", "qwen3:1.7b"]

SYSTEM = (
    "You are Lumen, a personal assistant controlling the user's devices through tools. "
    "Devices: ETA-01 (Windows laptop, online). Projects: tinselfl, tinsel-connect. "
    "Approved folders: Downloads, Documents, Desktop, Research. Approved commands: tests, lint. "
    "Call a tool when the user wants something done. Reply briefly."
)

# (prompt, expected tool or None for a plain answer, required argument checks)
CASES = [
    ("Open VS Code on my laptop and open the Tinsel project.", "open_project",
     {"project": "tinsel"}),
    ("Take a screenshot of my laptop and show it to me.", "screenshot", {}),
    ("Organise my Downloads folder into categories.", "organise_folder",
     {"folder": "downloads"}),
    ("Run the tests in the tinsel project.", "run_command", {"name": "tests"}),
    ("Find the PDF I downloaded yesterday.", "find_files", {"folder": "downloads"}),
    ("What was I working on yesterday?", "activity", {}),
    ("Search the web for the best free note-taking apps.", "web_search", {"query": "note"}),
    ("Read https://example.com and tell me what it says.", "web_fetch",
     {"url": "example.com"}),
    ("Remember that my favourite editor is VS Code.", "remember", {"content": "vs code"}),
    ("How much battery does my laptop have?", "system_info", {}),
    ("Open notepad.", "open_app", {"app": "notepad"}),
    ("Hi! How are you today?", None, {}),
]


def gpu_snapshot() -> dict | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=memory.used,memory.total,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True,
                             timeout=5, check=True).stdout.strip().splitlines()[0]
        used, total, util = (int(x.strip()) for x in out.split(","))
        return {"vram_used_mb": used, "vram_total_mb": total, "gpu_util": util}
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def score(case, reply) -> tuple[bool, str]:
    _, expected, checks = case
    if expected is None:
        ok = not reply.tool_calls and bool(reply.content.strip())
        return ok, "answered in text" if ok else "called a tool for small talk"
    if not reply.tool_calls:
        return False, f"no tool call (said: {reply.content[:60]!r})"
    call = reply.tool_calls[0]
    if call.name != expected:
        return False, f"called {call.name} instead of {expected}"
    tool = catalog.get(call.name)
    try:
        args = catalog.validate_params(tool, call.arguments)
    except ValueError as exc:
        return False, f"bad arguments: {exc}"
    for key, needle in checks.items():
        if needle not in str(args.get(key, "")).lower():
            return False, f"{key}={args.get(key)!r} (expected to contain {needle!r})"
    return True, "ok"


async def bench_model(base: str, model: str) -> dict:
    async with httpx.AsyncClient(timeout=600) as c:
        tags = (await c.get(f"{base}/api/tags")).json()
        names = {m["name"] for m in tags.get("models", [])}
        if model not in names and f"{model}:latest" not in names:
            return {"model": model, "error": "not downloaded (run with --pull)"}
        size_on_disk = next((m["size"] for m in tags["models"] if m["name"] == model), None)
        # Cold load time.
        await c.post(f"{base}/api/generate", json={"model": model, "keep_alive": 0})
        t0 = time.perf_counter()
        r = await c.post(f"{base}/api/generate", json={"model": model, "prompt": "hi",
                                                       "stream": False,
                                                       "options": {"num_predict": 1}})
        load_s = time.perf_counter() - t0
        if r.status_code != 200:
            return {"model": model, "error": r.text[:200]}
        ps = (await c.get(f"{base}/api/ps")).json()
    loaded = next((m for m in ps.get("models", []) if m["name"].startswith(model)), {})
    provider = OllamaProvider(base, model, num_ctx=8192, keep_alive="2m", timeout_s=300)
    tools = catalog.specs()
    results, latencies, tps = [], [], []
    peak_vram = 0
    for case in CASES:
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": case[0]}]
        t = time.perf_counter()
        try:
            reply = await provider.chat(msgs, tools)
        except ModelError as exc:
            results.append({"prompt": case[0], "ok": False, "note": str(exc)[:120]})
            continue
        dt = time.perf_counter() - t
        latencies.append(dt)
        if reply.stats.get("tokens_per_s"):
            tps.append(reply.stats["tokens_per_s"])
        g = gpu_snapshot()
        if g:
            peak_vram = max(peak_vram, g["vram_used_mb"])
        ok, note = score(case, reply)
        results.append({"prompt": case[0], "ok": ok, "note": note, "seconds": round(dt, 2)})
    # Re-read what Ollama reports after real use: right after a cold load the VRAM figure
    # can still be partial (seen with gemma4:e4b on ETA-01).
    async with httpx.AsyncClient(timeout=30) as c:
        ps_after = (await c.get(f"{base}/api/ps")).json()
    after = next((m for m in ps_after.get("models", []) if m["name"].startswith(model)), {})
    if after.get("size_vram", 0) > loaded.get("size_vram", 0):
        loaded = after
    passed = sum(r["ok"] for r in results)
    latencies.sort()
    return {
        "model": model,
        "accuracy": f"{passed}/{len(CASES)}",
        "accuracy_pct": round(100 * passed / len(CASES)),
        "median_s": round(latencies[len(latencies) // 2], 2) if latencies else None,
        "p90_s": round(latencies[int(len(latencies) * 0.9) - 1], 2) if latencies else None,
        "tokens_per_s": round(sum(tps) / len(tps), 1) if tps else None,
        "cold_load_s": round(load_s, 1),
        "disk_gb": round(size_on_disk / 1e9, 2) if size_on_disk else None,
        "loaded_gb": round(loaded.get("size", 0) / 1e9, 2),
        "in_vram_gb": round(loaded.get("size_vram", 0) / 1e9, 2),
        "peak_vram_mb_seen": peak_vram or None,
        "cases": results,
    }


def to_markdown(rows: list[dict], machine: str) -> str:
    lines = [f"# Model benchmark ({datetime.now():%Y-%m-%d %H:%M}) on {machine}", "",
             "| Model | Tool accuracy | Median reply | p90 | Tokens/s | Cold load | Disk | "
             "Loaded | In VRAM |", "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if "error" in r:
            lines.append(f"| {r['model']} | error: {r['error']} | | | | | | | |")
            continue
        lines.append(f"| {r['model']} | {r['accuracy']} | {r['median_s']} s | {r['p90_s']} s | "
                     f"{r['tokens_per_s']} | {r['cold_load_s']} s | {r['disk_gb']} GB | "
                     f"{r['loaded_gb']} GB | {r['in_vram_gb']} GB |")
    for r in rows:
        if "cases" in r:
            lines += ["", f"## {r['model']}", ""]
            lines += [f"- {'PASS' if c['ok'] else 'FAIL'} {c['prompt']} ({c['note']})"
                      for c in r["cases"]]
    return "\n".join(lines) + "\n"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="*", default=DEFAULT_MODELS)
    ap.add_argument("--url", default="http://127.0.0.1:11434")
    ap.add_argument("--pull", action="store_true", help="download missing models first")
    args = ap.parse_args()
    if args.pull:
        for m in args.models:
            print(f"Pulling {m} …")
            subprocess.run(["ollama", "pull", m], check=False)
    import platform

    machine = f"{platform.node()} ({platform.processor() or platform.machine()})"
    rows = []
    for m in args.models:
        print(f"Benchmarking {m} …", flush=True)
        row = await bench_model(args.url, m)
        rows.append(row)
        print(json.dumps({k: v for k, v in row.items() if k != "cases"}))
    out = Path("benchmarks")
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    (out / f"results-{stamp}.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    (out / f"results-{stamp}.md").write_text(to_markdown(rows, machine), encoding="utf-8")
    print(f"\nWrote benchmarks/results-{stamp}.md")


if __name__ == "__main__":
    asyncio.run(main())
