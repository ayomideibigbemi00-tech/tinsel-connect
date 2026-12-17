"""The agent's connection to the hub: authenticate, receive tasks, report results,
and reconnect with backoff whenever the network drops."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import ssl

import websockets

from .. import __version__
from ..common import protocol
from .actions import ActionError, ActionResultError, Actions
from .config import AgentConfig

log = logging.getLogger("tinsel.agent")


class Unauthorised(Exception):
    pass


class AgentClient:
    def __init__(self, cfg: AgentConfig, token: str, actions: Actions | None = None):
        self.cfg = cfg
        self.token = token
        self.actions = actions or Actions(cfg)
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                await self.connect_once()
                delay = 1.0
            except Unauthorised:
                log.error("The hub rejected this agent's token. Pair it again with "
                          "'tinsel-agent pair'.")
                return
            except (OSError, websockets.WebSocketException, TimeoutError) as exc:
                log.warning("Connection to hub lost (%s); retrying in %.0fs", exc, delay)
            if self._stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), delay + random.uniform(0, 1))  # noqa: S311
            delay = min(delay * 2, 60.0)

    async def connect_once(self) -> None:
        url = self.cfg.ws_url()
        if url.startswith("wss://"):
            try:
                import certifi

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception:  # noqa: BLE001
                ssl_ctx = ssl.create_default_context()
        else:
            ssl_ctx = None
        async with websockets.connect(url, ssl=ssl_ctx, max_size=40 * 1024 * 1024,
                                      ping_interval=20, ping_timeout=20,
                                      open_timeout=15) as ws:
            await ws.send(json.dumps({
                "type": "hello", "token": self.token, "agent_version": __version__,
                "capabilities": self.actions.capabilities(), "info": self.cfg.public_info(),
            }))
            try:
                first = json.loads(await asyncio.wait_for(ws.recv(), 15))
            except websockets.ConnectionClosed as exc:
                if exc.rcvd and exc.rcvd.code == protocol.CLOSE_UNAUTHORISED:
                    raise Unauthorised() from exc
                raise
            if first.get("type") != "welcome":
                raise OSError("unexpected first frame from hub")
            log.info("Connected to hub as %s", first.get("device_name"))
            send_lock = asyncio.Lock()

            async def close_on_stop():
                await self._stop.wait()
                await ws.close()

            stopper = asyncio.create_task(close_on_stop())

            async def send(frame: dict) -> None:
                async with send_lock:
                    await ws.send(json.dumps(frame))

            try:
                async for raw in ws:
                    try:
                        frame = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    await self.handle(frame, send)
            except websockets.ConnectionClosed as exc:
                if self._stop.is_set():
                    return
                if exc.rcvd and exc.rcvd.code == protocol.CLOSE_UNAUTHORISED:
                    raise Unauthorised() from exc
                if exc.rcvd and exc.rcvd.code == protocol.CLOSE_REPLACED:
                    log.warning("Another agent connected with the same token; stopping.")
                    self._stop.set()
                    return
                raise
            finally:
                stopper.cancel()
                for t in list(self._tasks.values()):
                    t.cancel()

    async def handle(self, frame: dict, send) -> None:
        kind = frame.get("type")
        if kind == "task":
            tid = str(frame.get("task_id"))
            task = asyncio.create_task(self._execute(tid, frame, send))
            self._tasks[tid] = task
            task.add_done_callback(lambda _t, tid=tid: self._tasks.pop(tid, None))
        elif kind == "cancel":
            task = self._tasks.get(str(frame.get("task_id")))
            if task:
                task.cancel()
        elif kind == "ping":
            await send({"type": "pong"})

    async def _execute(self, tid: str, frame: dict, send) -> None:
        action = str(frame.get("action", ""))
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        timeout = float(frame.get("timeout_s") or 120)
        log.info("Task %s: %s", tid, action)

        def progress(message: str) -> None:
            asyncio.get_running_loop().create_task(
                send({"type": "progress", "task_id": tid, "message": message}))

        try:
            output = await asyncio.wait_for(self.actions.run(action, params, progress), timeout)
            result = {"type": "result", "task_id": tid, "ok": True, "output": output}
        except ActionResultError as exc:
            result = {"type": "result", "task_id": tid, "ok": False, "error": str(exc),
                      "output": exc.output}
        except ActionError as exc:
            result = {"type": "result", "task_id": tid, "ok": False, "error": str(exc)}
        except TimeoutError:
            result = {"type": "result", "task_id": tid, "ok": False,
                      "error": f"Stopped after {timeout:.0f}s (timeout)."}
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await send({"type": "result", "task_id": tid, "ok": False,
                            "error": "Cancelled."})
            raise
        except Exception as exc:  # report, never crash the agent
            log.exception("Task %s failed", tid)
            result = {"type": "result", "task_id": tid, "ok": False,
                      "error": f"Unexpected error on the device: {exc.__class__.__name__}"}
        with contextlib.suppress(Exception):
            await send(result)
