import pytest

from tinsel_connect.hub.models.rules import parse_command


@pytest.mark.parametrize("text,tool,args", [
    ("Open VS Code on my laptop and open the Tinsel project.", "open_project",
     {"project": "tinsel", "app": "vscode"}),
    ("open the tinsel project", "open_project", {"project": "tinsel"}),
    ("Take a screenshot of my laptop and show it to me", "screenshot", {}),
    ("Organise my Downloads folder into appropriate categories.", "organise_folder",
     {"folder": "Downloads", "apply": False}),
    ("Run the tests in my current Python project.", "run_command", {"name": "tests"}),
    ("run tests in tinsel", "run_command", {"name": "tests", "project": "tinsel"}),
    ("What was I working on yesterday?", "activity", {"day": "yesterday"}),
    ("remember that I prefer short answers", "remember",
     {"content": "I prefer short answers", "category": "personal"}),
    ("scrape https://example.com/page", "web_fetch", {"url": "https://example.com/page"}),
    ("search the web for free local AI models", "web_search",
     {"query": "free local ai models"}),
    ("open spotify", "open_app", {"app": "spotify"}),
    ("open my downloads folder", "open_app", {"app": "explorer", "path": "Downloads"}),
    ("lock my laptop", "lock_screen", {}),
])
def test_parse(text, tool, args):
    calls = parse_command(text)
    assert isinstance(calls, list) and calls[0].name == tool
    for k, v in args.items():
        assert calls[0].arguments[k] == v


def test_downloaded_yesterday_finds_recent_documents():
    (call,) = parse_command("Find the document I downloaded yesterday and send it to me.")
    assert call.name == "find_files" and call.arguments["folder"] == "Downloads"
    assert "pdf" in call.arguments["extensions"]


def test_unknown_text_returns_none():
    assert parse_command("tell me a joke about otters") is None
