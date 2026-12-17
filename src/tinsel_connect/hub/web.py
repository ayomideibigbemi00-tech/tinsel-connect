"""Web search and scraping, built to treat the web as hostile.

* Only http/https; private, loopback, link-local and Tailscale (100.64/10) addresses
  are refused, so a page cannot trick the hub into calling itself or your LAN (SSRF).
  Every redirect hop is checked again.
* Size and time limits on every download.
* Everything extracted is returned as *untrusted data*; the engine wraps it so the
  model is told not to follow instructions inside it.

Search uses DuckDuckGo's free HTML endpoint (no key). It can change or rate-limit;
failures are reported, never invented.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx

USER_AGENT = (
    "TinselConnect/0.3 (https://github.com/ayomideibigbemi00-tech/tinsel-connect; "
    "personal assistant)"
)
_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "head"}
_BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section",
               "article", "header", "footer", "blockquote", "pre", "table", "ul", "ol"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
         "track", "wbr"}
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class WebError(Exception):
    pass


def _ip_allowed(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return not (
        addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
        or addr.is_reserved or addr.is_unspecified or (addr.version == 4 and addr in _CGNAT)
    )


async def resolve_and_check_url(url: str, resolve: bool = True) -> tuple[str, str | None]:
    """Validate URL against SSRF and return (normalised_url, pinned_ip_or_None)."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise WebError("Only http and https links can be fetched.")
    host = parsed.hostname
    if not host:
        raise WebError("That link has no host name.")
    if parsed.username or parsed.password:
        raise WebError("Links with embedded usernames or passwords are refused.")
    if host.lower() in {"localhost"} or host.lower().endswith((".local", ".internal", ".ts.net")):
        raise WebError("Local and private network addresses are blocked.")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    pinned_ip: str | None = None
    if literal:
        if not _ip_allowed(host):
            raise WebError("Local and private network addresses are blocked.")
        pinned_ip = host
    elif resolve:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise WebError(f"Could not resolve {host}.") from exc
        if not infos or not all(_ip_allowed(i[4][0]) for i in infos):
            raise WebError("That host resolves to a private address; blocked.")
        pinned_ip = infos[0][4][0]
    return parsed.geturl(), pinned_ip


async def check_url(url: str, resolve: bool = True) -> str:
    checked, _ = await resolve_and_check_url(url, resolve=resolve)
    return checked


def _pin_request_url(url: str, pinned_ip: str) -> tuple[str, dict[str, str], dict]:
    """Rewrite URL to connect directly to ``pinned_ip`` while preserving Host and TLS SNI."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    pinned_url = parsed._replace(netloc=netloc).geturl()
    host_hdr = f"{host}:{parsed.port}" if parsed.port else host
    ext = {"sni_hostname": host} if parsed.scheme == "https" else {}
    return pinned_url, {"Host": host_hdr}, ext


class _Extractor(HTMLParser):
    """Collect title, readable text and links; optionally text of matching elements."""

    def __init__(self, base_url: str, selector: str | None = None):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.text: list[str] = []
        self.links: list[dict] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, matches_selector)
        self._skip = 0
        self._in_title = False
        self._link: dict | None = None
        self.selector = _parse_selector(selector) if selector else None
        self.matches: list[str] = []
        self._match_buf: list[list[str]] = []

    def _matches(self, tag: str, attrs: dict) -> bool:
        if not self.selector:
            return False
        s_tag, s_id, s_classes = self.selector
        if s_tag and s_tag != tag:
            return False
        if s_id and attrs.get("id") != s_id:
            return False
        classes = set((attrs.get("class") or "").split())
        return s_classes <= classes

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in _SKIP_TAGS:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK_TAGS:
            self.text.append("\n")
        if tag == "a" and a.get("href"):
            self._link = {"url": urljoin(self.base_url, a["href"]), "text": ""}
        if tag in _VOID:
            return
        matched = self._matches(tag, a)
        if matched:
            self._match_buf.append([])
        self._stack.append((tag, matched))

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag == "a" and self._link:
            if self._link["url"].startswith(("http://", "https://")):
                self._link["text"] = " ".join(self._link["text"].split())[:120]
                self.links.append(self._link)
            self._link = None
        if tag in _BLOCK_TAGS:
            self.text.append("\n")
        # Pop to the matching open tag (HTML in the wild is often unbalanced).
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                for _, matched in self._stack[i:]:
                    if matched and self._match_buf:
                        buf = self._match_buf.pop()
                        txt = " ".join("".join(buf).split())
                        if txt:
                            self.matches.append(txt)
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._skip:
            return
        self.text.append(data)
        if self._link is not None:
            self._link["text"] += data
        for buf in self._match_buf:
            buf.append(data)


def _parse_selector(selector: str) -> tuple[str | None, str | None, set[str]]:
    sel = selector.strip().split()[-1] if selector.strip() else ""
    if not re.fullmatch(r"[a-zA-Z0-9]*(#[\w\-]+)?(\.[\w\-]+)*", sel):
        raise WebError("Only simple selectors are supported: tag, .class, #id, tag.class")
    tag = re.match(r"[a-zA-Z0-9]*", sel).group(0).lower() or None
    id_m = re.search(r"#([\w\-]+)", sel)
    classes = set(re.findall(r"\.([\w\-]+)", sel))
    return tag, (id_m.group(1) if id_m else None), classes


def extract(html: str, base_url: str, selector: str | None = None) -> dict:
    parser = _Extractor(base_url, selector)
    parser.feed(html)
    parser.close()
    raw = "".join(parser.text)
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    text = "\n".join(line for line in lines if line)
    seen, links = set(), []
    for link in parser.links:
        if link["url"] not in seen:
            seen.add(link["url"])
            links.append(link)
    return {"title": " ".join(parser.title.split()), "text": text, "links": links,
            "matches": parser.matches}


class WebClient:
    def __init__(self, timeout_s: float = 15.0, max_bytes: int = 2_000_000,
                 max_chars: int = 12_000, transport: httpx.AsyncBaseTransport | None = None,
                 resolve_dns: bool = True):
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self.max_chars = max_chars
        self._transport = transport
        self.resolve_dns = resolve_dns

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout_s, follow_redirects=False, transport=self._transport,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
        )

    async def _get(self, client: httpx.AsyncClient, url: str, method: str = "GET",
                   data: dict | None = None) -> tuple[str, str, str]:
        for _ in range(6):
            url, pinned_ip = await resolve_and_check_url(url, resolve=self.resolve_dns)
            req_url, extra_headers, extensions = url, {}, {}
            if pinned_ip and self._transport is None:
                req_url, extra_headers, extensions = _pin_request_url(url, pinned_ip)
            async with client.stream(method, req_url, data=data, headers=extra_headers or None,
                                     extensions=extensions or None) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                    url = urljoin(url, resp.headers["location"])
                    method, data = "GET", None
                    continue
                if resp.status_code >= 400:
                    raise WebError(f"The site answered {resp.status_code}.")
                ctype = resp.headers.get("content-type", "")
                if not any(k in ctype for k in ("html", "text", "json", "xml")) and ctype:
                    raise WebError(f"That link is not a web page ({ctype.split(';')[0]}).")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > self.max_bytes:
                        break
                encoding = resp.encoding or "utf-8"
                return url, ctype, bytes(body).decode(encoding, errors="replace")
        raise WebError("Too many redirects.")

    async def fetch(self, url: str, selector: str | None = None) -> dict:
        try:
            async with self._client() as client:
                final_url, ctype, body = await self._get(client, url)
        except httpx.HTTPError as exc:
            raise WebError(f"Could not download the page: {exc.__class__.__name__}") from exc
        if "html" in ctype or body.lstrip().startswith("<"):
            data = extract(body, final_url, selector)
        else:
            data = {"title": final_url, "text": body, "links": [], "matches": []}
        truncated = len(data["text"]) > self.max_chars
        data["text"] = data["text"][: self.max_chars]
        data["links"] = data["links"][:60]
        data["matches"] = [m[:1000] for m in data["matches"][:50]]
        data.update({"url": final_url, "truncated": truncated})
        return data

    async def search(self, query: str, limit: int = 8) -> list[dict]:
        query = query.strip()[:300]
        if not query:
            raise WebError("Empty search.")
        try:
            async with self._client() as client:
                _, _, body = await self._get(
                    client, "https://html.duckduckgo.com/html/", method="POST", data={"q": query}
                )
        except httpx.HTTPError as exc:
            raise WebError(f"Search failed: {exc.__class__.__name__}") from exc
        results = parse_ddg(body)
        if not results and "anomaly" in body.lower():
            raise WebError("The search engine is rate-limiting this connection; try later.")
        return results[:limit]

    async def fetch_bytes(self, url: str, max_bytes: int = 2_000_000) -> tuple[bytes, str]:
        """Download binary content (e.g. image thumbnail) with full SSRF + DNS pinning."""
        try:
            async with self._client() as client:
                cur = url
                for _ in range(5):
                    cur, pinned_ip = await resolve_and_check_url(cur, resolve=self.resolve_dns)
                    req_url, extra_headers, extensions = cur, {}, {}
                    if pinned_ip and self._transport is None:
                        req_url, extra_headers, extensions = _pin_request_url(cur, pinned_ip)
                    async with client.stream("GET", req_url, headers=extra_headers or None,
                                             extensions=extensions or None) as resp:
                        if (resp.status_code in (301, 302, 303, 307, 308)
                                and "location" in resp.headers):
                            cur = urljoin(cur, resp.headers["location"])
                            continue
                        if resp.status_code >= 400:
                            raise WebError(f"Image host answered {resp.status_code}.")
                        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                raise WebError("Image is too large.")
                        return bytes(buf), ctype or "application/octet-stream"
        except httpx.HTTPError as exc:
            raise WebError(f"Could not download image: {exc.__class__.__name__}") from exc
        raise WebError("Too many redirects.")

    async def image_search(self, query: str, limit: int = 3) -> list[dict]:
        """Search Openverse (free, key-free) for clean image thumbnails."""
        import json
        from urllib.parse import urlencode

        q = " ".join((query or "").split())[:200]
        if not q:
            raise WebError("Empty image search.")
        params = urlencode({"q": q, "page_size": str(max(4, limit * 2))})
        url = f"https://api.openverse.org/v1/images/?{params}"
        try:
            async with self._client() as client:
                _, _, body = await self._get(client, url)
        except httpx.HTTPError as exc:
            raise WebError(f"Image search failed: {exc.__class__.__name__}") from exc
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise WebError("Image search returned invalid data.") from exc
        out: list[dict] = []
        for item in data.get("results") or []:
            thumb = item.get("thumbnail") or item.get("url")
            if not thumb:
                continue
            out.append({
                "title": str(item.get("title") or q)[:80],
                "url": str(thumb),
                "mime": "image/jpeg",
            })
            if len(out) >= limit:
                break
        return out

    async def find_youtube_video(self, query: str) -> dict | None:
        """Find the top playable YouTube watch URL for ``query``."""
        try:
            results = await self.search(f"site:youtube.com/watch {query}", limit=8)
        except WebError:
            return None
        for r in results:
            u = r.get("url") or ""
            if "youtube.com/watch" in u or "youtu.be/" in u:
                return {"title": r.get("title") or query, "url": u}
        return None


class _DDGParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._mode: str | None = None
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "")
        if tag == "a" and "result__a" in cls:
            self._cur = {"title": "", "url": _ddg_target(a.get("href", "")), "snippet": ""}
            self.results.append(self._cur)
            self._mode = "title"
        elif "result__snippet" in cls and self._cur is not None:
            self._mode = "snippet"

    def handle_endtag(self, tag):
        if tag in {"a", "td", "div"}:
            self._mode = None

    def handle_data(self, data):
        if self._cur is not None and self._mode:
            self._cur[self._mode] += data


def _ddg_target(href: str) -> str:
    if "uddg=" in href:
        q = parse_qs(urlparse(href if "://" in href else "https:" + href).query)
        if q.get("uddg"):
            return unquote(q["uddg"][0])
    return href if href.startswith("http") else "https:" + href if href.startswith("//") else href


def parse_ddg(html: str) -> list[dict]:
    p = _DDGParser()
    p.feed(html)
    out = []
    for r in p.results:
        r = {k: " ".join(v.split()) for k, v in r.items()}
        if r["url"].startswith("http") and "duckduckgo.com/y.js" not in r["url"]:
            out.append(r)
    return out
