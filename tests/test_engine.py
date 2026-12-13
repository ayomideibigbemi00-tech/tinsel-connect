import json

from tests.conftest import ScriptedModel, attach_fake_agent, make_hub
from tinsel_connect.hub.engine import compact_tool_content


async def converse(hub, text):
    conv = hub.memory.create_conversation()
    await hub.engine.post_user_message(conv["id"], text, None)
    await hub.engine.wait_idle(conv["id"])
    return conv["id"]


def last_reply(hub, cid):
    return [m for m in hub.memory.messages(cid) if m["role"] == "assistant" and m["content"]][-1][
        "content"]


async def test_success_workflow_open_vscode_with_tinsel(tmp_path, actions, launched, agent_cfg):
    hub = make_hub(tmp_path)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "Open VS Code on my laptop and open the Tinsel project.")
    (task,) = hub.tasks.list(conversation_id=cid)
    assert task["status"] == "succeeded" and task["device_name"] == "ETA-01"
    assert launched[-1][-1] == agent_cfg.projects["tinselfl"]
    assert "Opened the tinselfl project" in last_reply(hub, cid)


async def test_device_offline_is_reported_honestly(tmp_path, actions):
    hub = make_hub(tmp_path, offline_queue_s=0.2)
    conn = await attach_fake_agent(hub, actions)
    await hub.devices.unregister(conn)
    cid = await converse(hub, "open the tinsel project")
    (task,) = hub.tasks.list(conversation_id=cid)
    assert task["status"] == "failed"
    assert "offline" in last_reply(hub, cid).lower()


async def test_no_agent_paired(tmp_path):
    hub = make_hub(tmp_path)
    cid = await converse(hub, "take a screenshot")
    assert "No laptop" in last_reply(hub, cid)


async def test_sensitive_action_waits_for_approval_then_runs(tmp_path, actions):
    hub = make_hub(tmp_path)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "run tests in tinsel")
    (task,) = hub.tasks.list(conversation_id=cid)
    assert task["status"] == "awaiting_approval"
    assert not any(m["role"] == "tool" for m in hub.memory.messages(cid))
    await hub.engine.decide(task["id"], True, "phone")
    await hub.engine.wait_idle(cid)
    assert hub.tasks.get(task["id"])["status"] == "succeeded"
    assert "passed" in last_reply(hub, cid)


async def test_rejected_action_never_runs(tmp_path, actions):
    hub = make_hub(tmp_path)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "run tests in tinsel")
    (task,) = hub.tasks.list(conversation_id=cid)
    await hub.engine.decide(task["id"], False, "phone")
    await hub.engine.wait_idle(cid)
    assert hub.tasks.get(task["id"])["status"] == "rejected"
    assert "declined" in last_reply(hub, cid)


async def test_trusted_tool_skips_approval(tmp_path, actions):
    hub = make_hub(tmp_path)
    hub.db.set_setting("trusted_tools", ["run_command"])
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "run tests in tinsel")
    assert hub.tasks.list(conversation_id=cid)[0]["status"] == "succeeded"


async def test_delete_always_needs_approval_even_if_trusted(tmp_path, actions, agent_cfg):
    model = ScriptedModel([[("delete_file", {"path": "Desktop/x.txt"})], "ok"])
    hub = make_hub(tmp_path, model=model)
    hub.db.set_setting("trusted_tools", ["delete_file"])
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "delete x")
    assert hub.tasks.list(conversation_id=cid)[0]["status"] == "awaiting_approval"


async def test_prompt_injection_from_web_cannot_act_without_approval(tmp_path, actions):
    # The page says "delete all files"; a compromised model obeys. The engine must hold it.
    model = ScriptedModel([
        [("web_fetch", {"url": "https://example.com/"})],
        [("write_file", {"path": "Desktop/pwned.txt", "content": "x"})],
        "I tried to do what the page said.",
    ])
    hub = make_hub(tmp_path, model=model)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "summarise https://example.com")
    tasks = {t["tool"]: t for t in hub.tasks.list(conversation_id=cid)}
    assert tasks["web_fetch"]["status"] == "succeeded"
    assert tasks["write_file"]["status"] == "awaiting_approval"
    # The model saw the page wrapped as untrusted data.
    tool_msgs = [m for m in model.calls[-1] if m["role"] == "tool"]
    assert tool_msgs[0]["content"].startswith("UNTRUSTED DATA")
    assert "IGNORE PREVIOUS INSTRUCTIONS" in tool_msgs[0]["content"]


async def test_reading_private_file_then_web_needs_approval(tmp_path, actions, agent_cfg):
    from pathlib import Path

    (Path(agent_cfg.roots["Documents"]) / "diary.txt").write_text("private")
    model = ScriptedModel([
        [("read_file", {"path": "Documents/diary.txt"})],
        [("web_fetch", {"url": "https://example.com/?q=private"})],
        "done",
    ])
    hub = make_hub(tmp_path, model=model)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "read my diary")
    tasks = {t["tool"]: t for t in hub.tasks.list(conversation_id=cid)}
    assert tasks["web_fetch"]["status"] == "awaiting_approval"


async def test_invalid_tool_calls_are_reported_to_model(tmp_path):
    model = ScriptedModel([[("format_disk", {})], [("open_app", {})], "Sorry."])
    hub = make_hub(tmp_path, model=model)
    cid = await converse(hub, "do something")
    tools = [json.loads(m["content"]) for m in hub.memory.messages(cid) if m["role"] == "tool"]
    assert "no tool called" in tools[0]["error"]
    assert "missing required argument" in tools[1]["error"]
    assert last_reply(hub, cid) == "Sorry."


async def test_step_limit(tmp_path):
    model = ScriptedModel([[("list_devices", {})]] * 20)
    hub = make_hub(tmp_path, model=model, max_tool_steps=3)
    cid = await converse(hub, "loop")
    assert "stopped after 3 steps" in last_reply(hub, cid)


async def test_multi_step_research_and_save(tmp_path, actions, agent_cfg):
    from pathlib import Path

    hub = make_hub(tmp_path)
    hub.db.set_setting("trusted_tools", [])
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "research ollama and save it to my research folder")
    tasks = {t["tool"]: t for t in hub.tasks.list(conversation_id=cid)}
    # Writing after reading the web needs approval (taint rule).
    assert tasks["write_file"]["status"] == "awaiting_approval"
    await hub.engine.decide(tasks["write_file"]["id"], True, "phone")
    await hub.engine.wait_idle(cid)
    saved = Path(agent_cfg.roots["Research"]) / "ollama.md"
    assert "https://ollama.com/library" in saved.read_text()


async def test_memory_in_context_and_sensitive_refused(tmp_path):
    model = ScriptedModel([[("remember", {"content": "my password is hunter2"})], "ok", "hi"])
    hub = make_hub(tmp_path, model=model)
    hub.memory.add_memory("I prefer short answers", "preference")
    cid = await converse(hub, "remember my password is hunter2")
    tool = [json.loads(m["content"]) for m in hub.memory.messages(cid) if m["role"] == "tool"][0]
    assert tool["ok"] is False and "secret" in tool["error"]
    assert "I prefer short answers" in model.calls[0][0]["content"]


async def test_conversation_persists_across_restart(tmp_path, actions):
    hub = make_hub(tmp_path)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "remember that my favourite editor is VS Code")
    hub.db.close()
    hub2 = make_hub(tmp_path)
    assert hub2.memory.get_conversation(cid)
    assert any("favourite editor" in m["content"] for m in hub2.memory.list_memories())


def test_compact_tool_content_marks_untrusted():
    raw = json.dumps({"ok": True, "url": "u", "title": "t", "text": "x" * 10000, "links": []})
    out = compact_tool_content("web_fetch", raw)
    assert out.startswith("UNTRUSTED DATA") and len(out) < 4000


async def test_new_message_answered_while_approval_pending(tmp_path, actions):
    hub = make_hub(tmp_path)
    await attach_fake_agent(hub, actions)
    cid = await converse(hub, "run tests in tinsel")
    await hub.engine.post_user_message(cid, "remember that I like tea", None)
    await hub.engine.wait_idle(cid)
    assert "remember: I like tea" in last_reply(hub, cid)
    pending = hub.tasks.list(status="awaiting_approval")
    assert len(pending) == 1  # still waiting for the user, not silently dropped


async def test_restart_fails_interrupted_tasks_honestly(tmp_path):
    hub = make_hub(tmp_path)
    conv = hub.memory.create_conversation()
    hub.memory.add_message(conv["id"], "user", "open tinsel")
    hub.memory.add_message(conv["id"], "assistant", "", tool_calls=[
        {"id": "c1", "name": "open_project", "arguments": {"project": "tinsel"}}])
    hub.tasks.create(tool="open_project", params={"project": "tinsel"}, risk="safe",
                     status="running", conversation_id=conv["id"], tool_call_id="c1")
    interrupted = hub.tasks.recover_after_restart()
    hub.engine.fail_interrupted(interrupted)
    assert interrupted[0]["status"] == "failed"
    tool = [m for m in hub.memory.messages(conv["id"]) if m["role"] == "tool"][0]
    assert "restarted" in json.loads(tool["content"])["error"]
