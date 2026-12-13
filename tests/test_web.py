import pytest

from tests.conftest import mock_web_transport
from tinsel_connect.hub.web import WebClient, WebError, check_url, extract, parse_ddg


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com", "http://localhost:8765/api/me",
    "http://127.0.0.1/", "http://10.0.0.5/", "http://192.168.1.1/", "http://169.254.169.254/",
    "http://100.101.102.103/", "http://[::1]/", "http://user:pw@example.com/",
    "http://eta-01.tailnet.ts.net/", "http://printer.local/",
])
async def test_ssrf_blocked(url):
    with pytest.raises(WebError):
        await check_url(url, resolve=False)


async def test_public_url_allowed():
    assert await check_url("https://example.com/x?y=1", resolve=False)


def test_extract_skips_scripts_and_finds_links_and_selector():
    html = ("<html><head><title> T </title><style>x{}</style></head><body><script>bad()</script>"
            "<div class='card big'><h2>One</h2></div><div class='card'>Two</div>"
            "<a href='/a'>Link A</a></body></html>")
    out = extract(html, "https://site.test/page", ".card")
    assert out["title"] == "T"
    assert "bad()" not in out["text"] and "One" in out["text"]
    assert out["links"][0] == {"url": "https://site.test/a", "text": "Link A"}
    assert out["matches"] == ["One", "Two"]


def test_bad_selector_rejected():
    with pytest.raises(WebError):
        extract("<p>x</p>", "https://a.test", "div > p:has(x)")


def test_parse_ddg_unwraps_redirect_links():
    html = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fa.test%2Fx">A</a>'
            '<a class="result__snippet">snip</a>')
    assert parse_ddg(html) == [{"title": "A", "url": "https://a.test/x", "snippet": "snip"}]


async def test_fetch_and_redirect_to_private_blocked():
    web = WebClient(transport=mock_web_transport(), resolve_dns=False)
    page = await web.fetch("https://example.com/")
    assert page["title"] == "Example Page" and "Hello world" in page["text"]
    assert "evil()" not in page["text"]
    with pytest.raises(WebError, match="private|Local"):
        await web.fetch("https://redirect.test/")


async def test_search():
    web = WebClient(transport=mock_web_transport(), resolve_dns=False)
    results = await web.search("ollama")
    assert results[0]["url"] == "https://ollama.com/library"
