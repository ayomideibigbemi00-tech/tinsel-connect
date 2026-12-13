"""End to end over real sockets: a uvicorn hub, the real agent client over WebSocket, and
HTTP calls like the phone makes. Only the editor launch is faked."""

import asyncio
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import uvicorn

from tests.conftest import ScriptedModel, make_hub
from tinsel_connect.agent.actions import Actions
from tinsel_connect.agent.client import AgentClient
from tinsel_connect.hub.api import create_app


@contextmanager
def running_hub(tmp_path, model=None):
    hub = make_hub(tmp_path, model=model)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = uvicorn.Server(uvicorn.Config(create_app(hub=hub), host="127.0.0.1", port=port,
                                       log_level="error", ws_max_size=40 * 1024 * 1024))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.05)
    try:
        yield hub, f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        t.join(5)


async def _until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        out = await fn()
        if out:
            return out
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def _session(hub, base, agent_cfg, launched):
    agent_token = hub.auth.redeem(hub.auth.create_pairing_code("agent", "ETA-01"))["token"]
    async with httpx.AsyncClient(base_url=base) as anon:
        phone = (await anon.post("/api/pair", json={
            "code": hub.auth.create_pairing_code("client", "iPhone")})).json()
    agent_cfg.hub_url = base
    actions = Actions(agent_cfg, launcher=lambda argv, cwd: launched.append(argv))
    agent = AgentClient(agent_cfg, agent_token, actions)
    runner = asyncio.create_task(agent.run_forever())
    c = httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {phone['token']}"})

    async def agent_online():
        devs = (await c.get("/api/devices")).json()
        return any(d["kind"] == "agent" and d["online"] for d in devs)

    await _until(agent_online)
    return agent, runner, c


def test_phone_to_laptop_over_real_sockets(tmp_path, agent_cfg, launched):
    with running_hub(tmp_path) as (hub, base):
        async def scenario():
            agent, runner, c = await _session(hub, base, agent_cfg, launched)
            conv = (await c.post("/api/conversations")).json()
            await c.post(f"/api/conversations/{conv['id']}/messages",
                         json={"text": "Open VS Code on my laptop and open the Tinsel project."})

            async def replied():
                d = (await c.get(f"/api/conversations/{conv['id']}")).json()
                r = [m for m in d["messages"] if m["role"] == "assistant" and m["content"]]
                return d if r else None

            d = await _until(replied)
            assert d["tasks"][0]["status"] == "succeeded"
            assert d["tasks"][0]["device_name"] == "ETA-01"
            assert "Opened the tinselfl project in VS Code" in d["messages"][-1]["content"]
            assert launched[-1][-1] == agent_cfg.projects["tinselfl"]

            agent.stop()
            await asyncio.wait_for(runner, 10)
            await c.aclose()
        asyncio.run(scenario())


def test_cancel_running_task_over_real_sockets(tmp_path, agent_cfg, launched):
    model = ScriptedModel([[("run_command", {"name": "slow", "project": "tinselfl"})],
                           "It was cancelled."])
    with running_hub(tmp_path, model) as (hub, base):
        hub.db.set_setting("trusted_tools", ["run_command"])

        async def scenario():
            agent, runner, c = await _session(hub, base, agent_cfg, launched)
            conv = (await c.post("/api/conversations")).json()
            await c.post(f"/api/conversations/{conv['id']}/messages", json={"text": "go"})

            async def running():
                ts = (await c.get("/api/tasks?status=running")).json()
                return ts[0] if ts else None

            task = await _until(running)
            await asyncio.sleep(0.5)
            started = time.time()
            assert (await c.post(f"/api/tasks/{task['id']}/cancel")).status_code == 200

            async def cancelled():
                t = (await c.get(f"/api/tasks/{task['id']}")).json()
                return t if t["status"] == "cancelled" else None

            await _until(cancelled)
            assert time.time() - started < 5
            agent.stop()
            await asyncio.wait_for(runner, 10)
            await c.aclose()
        asyncio.run(scenario())
