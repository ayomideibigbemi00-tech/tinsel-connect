import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from tinsel_connect.agent.actions import ActionError, ActionResultError, discover_projects


def run(actions, action, **params):
    return asyncio.run(actions.run(action, params, lambda m: None))


def test_open_project_fuzzy_match_launches_editor(actions, launched, agent_cfg):
    out = run(actions, "open_project", project="Tinsel", app="vscode")
    assert out["project"] == "tinselfl"
    assert launched[-1][-1] == agent_cfg.projects["tinselfl"]
    assert actions.current_project == "tinselfl"


def test_unknown_project_and_app_refused(actions):
    with pytest.raises(ActionError, match="couldn't find a project"):
        run(actions, "open_project", project="nonexistent-zzz")
    with pytest.raises(ActionError, match="not an approved app"):
        run(actions, "open_app", app="regedit")


def test_unknown_action_refused(actions):
    with pytest.raises(ActionError):
        run(actions, "format_disk")


@pytest.mark.parametrize("bad", ["../../etc/passwd", "Downloads/../../outside.txt", "/etc/hosts",
                                 "Secrets/x.txt", "C:/Windows/System32/config"])
def test_sandbox_blocks_escape(actions, bad):
    with pytest.raises(ActionError):
        run(actions, "read_file", path=bad)


def test_symlink_escape_blocked(actions, agent_cfg, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    link = Path(agent_cfg.roots["Downloads"]) / "link.txt"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlinks not permitted here")
    with pytest.raises(ActionError, match="outside"):
        run(actions, "read_file", path="Downloads/link.txt")


def test_deny_list(actions, agent_cfg):
    (Path(agent_cfg.roots["Documents"]) / ".env").write_text("KEY=1")
    (Path(agent_cfg.roots["Documents"]) / "id_rsa").write_text("x")
    for name in (".env", "id_rsa"):
        with pytest.raises(ActionError, match="deny"):
            run(actions, "read_file", path=f"Documents/{name}")
    found = run(actions, "find_files", folder="Documents")
    assert found["files"] == []


def test_find_files_newest_first_with_filters(actions, agent_cfg):
    d = Path(agent_cfg.roots["Downloads"])
    (d / "old.pdf").write_text("x")
    os.utime(d / "old.pdf", (time.time() - 10 * 86400,) * 2)
    (d / "new.pdf").write_text("x")
    (d / "pic.png").write_text("x")
    out = run(actions, "find_files", folder="Downloads", extensions=["pdf"],
              modified_within_days=2)
    assert [f["name"] for f in out["files"]] == ["new.pdf"]
    assert out["files"][0]["path"] == "Downloads/new.pdf"


def test_write_never_overwrites_without_flag_and_backs_up(actions, agent_cfg):
    run(actions, "write_file", path="Research/notes.md", content="one")
    with pytest.raises(ActionError, match="already exists"):
        run(actions, "write_file", path="Research/notes.md", content="two")
    out = run(actions, "write_file", path="Research/notes.md", content="two", overwrite=True)
    assert Path(out["backup"]).read_text() == "one"
    assert (Path(agent_cfg.roots["Research"]) / "notes.md").read_text() == "two"


def test_delete_goes_to_recoverable_trash(actions, agent_cfg):
    f = Path(agent_cfg.roots["Desktop"]) / "old.txt"
    f.write_text("bye")
    out = run(actions, "delete_file", path="Desktop/old.txt")
    assert not f.exists() and Path(out["trashed_to"]).read_text() == "bye"
    lines = (agent_cfg.trash_dir / "manifest.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["original"] == str(f)
    with pytest.raises(ActionError):
        run(actions, "delete_file", path="Desktop")


def test_organise_plans_then_applies_with_undo_log(actions, agent_cfg):
    d = Path(agent_cfg.roots["Downloads"])
    for name in ("a.pdf", "b.jpg", "c.zip", "d.unknownext", "e.crdownload"):
        (d / name).write_text("x")
        os.utime(d / name, (time.time() - 600,) * 2)
    (d / "fresh.pdf").write_text("x")  # just modified: left alone
    plan = run(actions, "organise_folder", folder="Downloads")
    assert not plan["applied"] and len(plan["plan"]) == 4
    assert (d / "a.pdf").exists()  # plan changes nothing
    out = run(actions, "organise_folder", folder="Downloads", apply=True)
    assert out["moved"] == 4
    assert (d / "Documents" / "a.pdf").exists() and (d / "Images" / "b.jpg").exists()
    assert (d / "Archives" / "c.zip").exists() and (d / "Other" / "d.unknownext").exists()
    assert (d / "e.crdownload").exists() and (d / "fresh.pdf").exists()
    undo = json.loads(Path(out["undo_log"]).read_text())
    assert len(undo) == 4


def test_run_command_allow_list_and_results(actions):
    with pytest.raises(ActionError, match="not an approved command"):
        run(actions, "run_command", name="rm -rf /", project="tinselfl")
    out = run(actions, "run_command", name="tests", project="tinsel")
    assert out["exit_code"] == 0 and "3 passed" in out["output_tail"]
    with pytest.raises(ActionResultError) as exc:
        run(actions, "run_command", name="fail", project="tinselfl")
    assert exc.value.output["exit_code"] == 2 and "boom" in exc.value.output["output_tail"]


def test_run_command_uses_current_project(actions):
    with pytest.raises(ActionError, match="Which project"):
        run(actions, "run_command", name="tests")
    run(actions, "open_project", project="tinsel")
    assert run(actions, "run_command", name="tests")["project"] == "tinselfl"


def test_run_command_cancel_kills_process(actions):
    async def go():
        task = asyncio.create_task(actions.run("run_command",
                                               {"name": "slow", "project": "tinselfl"},
                                               lambda m: None))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    started = time.time()
    asyncio.run(go())
    assert time.time() - started < 10


def test_open_url_only_http(actions, launched):
    with pytest.raises(ActionError):
        run(actions, "open_url", url="file:///C:/Windows")
    run(actions, "open_url", url="https://example.com")
    assert launched[-1] == ["browser", "https://example.com"]


def test_read_docx(actions, agent_cfg):
    import zipfile

    p = Path(agent_cfg.roots["Documents"]) / "r.docx"
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body><w:p><w:r>'
                   f"<w:t>Quarterly report</w:t></w:r></w:p></w:body></w:document>")
    assert run(actions, "read_file", path="Documents/r.docx")["text"] == "Quarterly report"


def test_send_file_attaches_bytes(actions, agent_cfg):
    (Path(agent_cfg.roots["Downloads"]) / "doc.txt").write_text("hello")
    out = run(actions, "send_file", path="Downloads/doc.txt")
    assert out["attachments"][0]["name"] == "doc.txt"


def test_discover_projects(tmp_path):
    (tmp_path / "a" / "Proj1" / ".git").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / ".git").mkdir(parents=True)
    found = discover_projects([str(tmp_path)])
    assert list(found) == ["proj1"]
