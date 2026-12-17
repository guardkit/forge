"""The web door: web search and public page reading for the factory's agents (12 December 2026).

WHAT IT IS. A small service of the factory's own, beside the model, Git and
memory doors, at the gateway address on one port. The agents in a build
sandbox (the planner, the builder and the end review) have two tools,
``web_search`` and ``fetch_page`` (guardkitfactory ``harness/web_tools.py``),
that call it. The sandbox's allowed addresses grow by this one door; the
sandbox holds no search key and still reaches nothing else. Rich, 12 December
2026: "We should also probably give the models web search tools and broader
web access in the sandbox to avoid setting them up to fail in the future".
Design: ai-transition docs/designs/web-tools-and-sandbox-reach-2026-12-12.md.

WHAT IT ANSWERS (JSON in, JSON out; a refusal is a non-200 status with
``{"status": ..., "reason": "<a plain sentence>"}``):

``POST /fetch``  ``{"url", "offset"?, "max_chars"?}`` reads ONE public page with
    GET and returns it as text: ``{"status": "ok", "url", "final_url",
    "http_status", "content_type", "title", "text", "offset", "total_chars",
    "truncated_source"}``. HTML is turned into plain text with its headings,
    lists, code blocks and table rows kept, and the page's links listed at the
    end. It refuses: anything but http and https; ports other than 80 and 443;
    an address with a login in it or longer than 2,048 characters; a host that
    is not public on the internet (private, loopback, link-local, shared
    carrier, multicast, reserved and documentation ranges, IPv6 unique-local,
    IPv4 written inside IPv6, and anything in WEB_DOOR_REFUSE_ADDRESSES or
    WEB_DOOR_REFUSE_HOSTS); a reply that is not text (HTML, plain text,
    Markdown, JSON, XML or YAML); more than five redirects, each checked again
    as if it were asked for. It connects to the address it checked, so a name
    cannot be pointed somewhere else between the check and the read. It reads
    at most 2 MB, in at most 20 seconds.

``POST /search`` ``{"query", "max_results"?}`` asks the search provider (Tavily's
    search API, with the key this door holds) and returns ``{"status": "ok",
    "results": [{"title", "url", "snippet"}]}``: only those three fields, never
    the provider's own generated answer, so no hosted model's words reach the
    local agents. Without a key it answers 503 "search is not configured" and
    page reading still works. At most WEB_DOOR_SEARCHES_PER_DAY searches a UTC
    day (default 300), because anything in a sandbox can call the door.

``GET /health`` ``{"status": "ok", "search": "configured" | "not configured"}``.

EVERY REQUEST WRITES ONE LOG LINE to standard output, JSON: the time, the
caller's address, what was asked for (the page address or the search words),
the outcome, the size and the milliseconds. Bodies are not logged.

WHAT IT HOLDS. Only the search key, read once at start from the file
WEB_DOOR_SEARCH_KEY_FILE names (``/run/secrets/web_door_search_key`` in the
estate). The file holds the key alone, or lines ``NAME=value`` from which
WEB_DOOR_SEARCH_KEY_NAME picks one (so a secrets file of several keys can be
handed in as it is). The key is never logged, echoed or returned.

WHERE IT LISTENS. WEB_DOOR_BIND, one specific ``address:port`` (``[v6]:port``);
every spelling of "every address" is refused, as the model door does.

Python standard library only, on purpose: it runs in the stock Python image
with this one file bound in read-only, as the model door runs stock HAProxy
with its settings file. Run: ``python3 -I web-door.py``.
"""

from __future__ import annotations

import gzip
import html
import http.client
import ipaddress
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import zlib
from collections import OrderedDict
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# --- limits -------------------------------------------------------------------

MAX_URL_CHARS = 2_048
MAX_QUERY_CHARS = 400
MAX_BODY_BYTES = 8_192
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 400_000
DEFAULT_CHARS = 20_000
MAX_CHARS = 40_000
MAX_REDIRECTS = 5
FETCH_SECONDS = 20.0
SEARCH_SECONDS = 30.0
MAX_RESULTS = 10
SNIPPET_CHARS = 500
MAX_LINKS = 80
CACHE_ENTRIES = 64
CACHE_SECONDS = 600.0
ALLOWED_PORTS = (80, 443)
IN_FLIGHT = 8
USER_AGENT = "factory-web-door/1 (reads public documentation for a software build)"

TEXT_TYPES = (
    "text/html", "application/xhtml+xml", "text/plain", "text/markdown", "text/x-markdown",
    "application/json", "application/xml", "text/xml", "application/yaml", "application/x-yaml",
    "text/yaml", "text/x-yaml", "text/csv",
)

DEFAULT_SEARCH_URL = "https://api.tavily.com/search"

# Hosts refused by name whatever they resolve to.
_REFUSED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".arpa", ".home.arpa")


class Refused(Exception):
    """A request the door will not make; the message is a plain sentence."""

    def __init__(self, reason: str, status: int = 400, word: str = "refused") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.word = word


# --- settings -------------------------------------------------------------------


def parse_bind(value: str) -> tuple[str, int]:
    """``(host, port)`` from ``address:port`` or ``[v6]:port``; never every address."""

    text = (value or "").strip()
    if text.startswith("["):
        host, sep, port = text[1:].partition("]:")
        if not sep:
            raise SystemExit(f"WEB_DOOR_BIND ({value!r}) is not [address]:port")
    else:
        host, sep, port = text.rpartition(":")
        if not sep or ":" in host:
            raise SystemExit(f"WEB_DOOR_BIND ({value!r}) is not address:port (IPv6 goes in brackets)")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise SystemExit(f"WEB_DOOR_BIND ({value!r}) does not name one IP address") from None
    if address.is_unspecified:
        raise SystemExit("the web door listens on one specific address, never every address")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise SystemExit(f"WEB_DOOR_BIND ({value!r}) has no usable port")
    return str(address), int(port)


def read_search_key(path: str, name: str) -> str:
    """The key from ``path``: the whole file, or the ``name=`` line of a dotenv
    file. Empty when there is no file. Never printed."""

    if not path or not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as handle:
        content = handle.read()
    if "=" in content and name:
        for line in content.splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip().removeprefix("export ").strip() == name:
                content = value.strip().strip('"').strip("'")
                break
        else:
            raise SystemExit(f"the search key file has no {name} line")
    key = content.strip()
    if key and (key != "".join(key.split())):
        raise SystemExit("the search key has a space or line break in it")
    return key


class Settings:
    def __init__(self, env: dict[str, str]) -> None:
        self.bind = parse_bind(env.get("WEB_DOOR_BIND", ""))
        self.search_url = env.get("WEB_DOOR_SEARCH_URL", "").strip() or DEFAULT_SEARCH_URL
        self.search_key = read_search_key(
            env.get("WEB_DOOR_SEARCH_KEY_FILE", "/run/secrets/web_door_search_key"),
            env.get("WEB_DOOR_SEARCH_KEY_NAME", "").strip(),
        )
        self.searches_per_day = int(env.get("WEB_DOOR_SEARCHES_PER_DAY", "300") or 300)
        self.refuse_networks = [
            ipaddress.ip_network(item.strip(), strict=False)
            for item in env.get("WEB_DOOR_REFUSE_ADDRESSES", "").split(",") if item.strip()
        ]
        self.refuse_hosts = {
            item.strip().lower().rstrip(".")
            for item in env.get("WEB_DOOR_REFUSE_HOSTS", "").split(",") if item.strip()
        }
        # Only for this door's own tests: a page server on loopback. Never set in the estate.
        self.test_allow_loopback = env.get("WEB_DOOR_TEST_ALLOW_LOOPBACK", "") == "1"


# --- which addresses may be read ------------------------------------------------


def address_is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address,
                      settings: Settings) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped or address.sixtofour
        if mapped is not None or address.teredo is not None:
            return False
        if address in ipaddress.ip_network("64:ff9b::/96") or address in ipaddress.ip_network("64:ff9b:1::/48"):
            return False
    if any(address in network for network in settings.refuse_networks):
        return False
    if settings.test_allow_loopback and address.is_loopback:
        return True
    return bool(address.is_global) and not address.is_multicast and not address.is_reserved


def check_url(url: str, settings: Settings) -> tuple[urllib.parse.SplitResult, str, int]:
    """The parsed address, its host and port, or :class:`Refused`."""

    if not isinstance(url, str) or not url.strip():
        raise Refused("give the page's full address")
    url = url.strip()
    if len(url) > MAX_URL_CHARS:
        raise Refused(f"the address is longer than {MAX_URL_CHARS} characters")
    if any(ord(ch) < 33 for ch in url):
        raise Refused("the address has a space or a control character in it")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("the address cannot be read") from None
    if parts.scheme not in ("http", "https"):
        raise Refused("only http and https pages can be read")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Refused("an address with a login in it is not read")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise Refused("the address names no host")
    port = port or (443 if parts.scheme == "https" else 80)
    loopback_test = settings.test_allow_loopback and host in ("127.0.0.1", "::1")
    if port not in ALLOWED_PORTS and not loopback_test:
        raise Refused("only the ordinary web ports, 80 and 443, are read")
    if host == "localhost" or host.endswith(_REFUSED_SUFFIXES) or host in settings.refuse_hosts:
        raise Refused("that host is not on the public internet")
    if "." not in host and ":" not in host and not settings.test_allow_loopback:
        raise Refused("a host name without a dot is not on the public internet")
    return parts, host, port


def resolve_public(host: str, port: int, settings: Settings) -> str:
    """One checked address for ``host``. Every address the name gives must be
    public, or none is used."""

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        candidates = [literal]
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError):
            raise Refused(f"the name {host} does not resolve", 502, "error") from None
        candidates = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    if not candidates:
        raise Refused(f"the name {host} does not resolve", 502, "error")
    for address in candidates:
        if not address_is_public(address, settings):
            raise Refused("that address is not on the public internet")
    ipv4 = [a for a in candidates if a.version == 4]
    return str((ipv4 or candidates)[0])


# --- reading one page -------------------------------------------------------------


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _decode_body(data: bytes, encoding: str) -> bytes:
    encoding = encoding.lower().strip()
    if encoding in ("", "identity"):
        return data
    if encoding not in ("gzip", "x-gzip", "deflate"):
        raise Refused(f"the page is sent with an encoding the door does not read ({encoding})", 502, "error")
    try:
        if encoding in ("gzip", "x-gzip"):
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        else:
            decompressor = zlib.decompressobj()
        out = decompressor.decompress(data, MAX_PAGE_BYTES + 1)
    except (zlib.error, gzip.BadGzipFile):
        raise Refused("the page's compressed body cannot be read", 502, "error") from None
    return out


def _charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip().strip('"')
    return "utf-8"


def _is_text(content_type: str) -> bool:
    kind = content_type.split(";")[0].strip().lower()
    return kind in TEXT_TYPES or kind.endswith("+json") or kind.endswith("+xml")


def read_page(url: str, settings: Settings) -> dict[str, Any]:
    """GET one public page, following up to five checked redirects."""

    deadline = time.monotonic() + FETCH_SECONDS
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        parts, host, port = check_url(current, settings)
        address = resolve_public(host, port, settings)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("the page took longer than 20 seconds", 504, "error")
        cls = _PinnedHTTPSConnection if parts.scheme == "https" else _PinnedHTTPConnection
        connection = cls(host, port, address, timeout=min(remaining, 10.0))
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        try:
            connection.request("GET", target, headers={
                "Host": parts.netloc.rsplit("@", 1)[-1],
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/json;q=0.9,*/*;q=0.1",
                "Accept-Encoding": "gzip, deflate",
                "Connection": "close",
            })
            reply = connection.getresponse()
            if reply.status in (301, 302, 303, 307, 308):
                location = reply.getheader("Location") or ""
                connection.close()
                if not location:
                    raise Refused("the page redirected without saying where", 502, "error")
                current = urllib.parse.urljoin(current, location)
                continue
            content_type = reply.getheader("Content-Type") or "text/plain"
            if not _is_text(content_type):
                connection.close()
                raise Refused(f"the page is not text ({content_type.split(';')[0]}); only pages "
                              "are read, not files or programs", 415)
            chunks: list[bytes] = []
            size = 0
            while size <= MAX_PAGE_BYTES:
                if time.monotonic() > deadline:
                    raise Refused("the page took longer than 20 seconds", 504, "error")
                chunk = reply.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            data = b"".join(chunks)
            truncated = size > MAX_PAGE_BYTES
            data = _decode_body(data[: MAX_PAGE_BYTES + 1], reply.getheader("Content-Encoding") or "")
            truncated = truncated or len(data) > MAX_PAGE_BYTES
            data = data[:MAX_PAGE_BYTES]
            status = reply.status
        except (OSError, http.client.HTTPException, ssl.SSLError) as error:
            raise Refused(f"the page could not be read: {type(error).__name__}: {error}", 502, "error") from None
        finally:
            connection.close()
        text_raw = data.decode(_charset(content_type), errors="replace") if data else ""
        kind = content_type.split(";")[0].strip().lower()
        if kind in ("text/html", "application/xhtml+xml"):
            title, text = html_to_text(text_raw, current)
        else:
            title, text = "", text_raw
        if len(text) > MAX_TEXT_CHARS:
            text, truncated = text[:MAX_TEXT_CHARS], True
        return {"url": url, "final_url": current, "http_status": status, "content_type": kind,
                "title": title, "text": text, "truncated_source": truncated}
    raise Refused(f"the page redirected more than {MAX_REDIRECTS} times", 502, "error")


# --- HTML to text -------------------------------------------------------------------

_SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "canvas", "object", "head", "button"}
_QUIET = {"nav", "footer"}  # their words are left out, their links kept
_BLOCKS = {"p", "div", "section", "article", "main", "header", "aside", "ul", "ol", "dl", "table",
           "thead", "tbody", "tr", "blockquote", "figure", "figcaption", "form", "details", "summary",
           "dt", "dd", "hr"}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


class _Text(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.out: list[str] = []
        self.title: list[str] = []
        self.skip = 0
        self.quiet = 0
        self.pre = 0
        self.in_title = False
        self.links: OrderedDict[str, str] = OrderedDict()
        self.link_href: str | None = None
        self.link_text: list[str] = []

    def _emit(self, text: str) -> None:
        if not self.skip and not self.quiet:
            self.out.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self.in_title = True
            return
        if tag == "body":
            # A page that never closes its <head> still has its body read.
            self.skip = 0
            return
        if tag in _SKIP:
            self.skip += 1
            return
        if tag in _QUIET:
            self.quiet += 1
        if tag in _HEADINGS:
            self._emit("\n\n" + "#" * _HEADINGS[tag] + " ")
        elif tag == "li":
            self._emit("\n- ")
        elif tag == "pre":
            self.pre += 1
            self._emit("\n```\n")
        elif tag == "code" and not self.pre:
            self._emit("`")
        elif tag == "br":
            self._emit("\n")
        elif tag in ("td", "th"):
            self._emit(" | ")
        elif tag in _BLOCKS:
            self._emit("\n\n")
        if tag == "a":
            href = dict(attrs).get("href") or ""
            absolute = urllib.parse.urljoin(self.base, href)
            if absolute.startswith(("http://", "https://")):
                self.link_href = absolute.split("#", 1)[0] or absolute
                self.link_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
            return
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if tag in _HEADINGS or tag in _BLOCKS:
            self._emit("\n\n")
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self._emit("\n```\n")
        elif tag == "code" and not self.pre:
            self._emit("`")
        if tag in _QUIET:
            self.quiet = max(0, self.quiet - 1)
        if tag == "a" and self.link_href:
            words = " ".join("".join(self.link_text).split())
            if words and self.link_href not in self.links and len(self.links) < MAX_LINKS:
                self.links[self.link_href] = words[:100]
            self.link_href = None

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title.append(data)
            return
        if self.skip:
            return
        if self.link_href is not None:
            self.link_text.append(data)
        if self.pre:
            self._emit(data)
            return
        words = " ".join(data.split())
        if words:
            before = " " if data[:1].isspace() else ""
            after = " " if data[-1:].isspace() else ""
            self._emit(before + words + after)


def html_to_text(page: str, base: str) -> tuple[str, str]:
    """``(title, text)``: readable text with headings, lists, code and table
    rows, then the page's links."""

    parser = _Text(base)
    try:
        parser.feed(page)
        parser.close()
    except Exception:  # noqa: BLE001 — a broken page still gives what was read
        pass
    raw = "".join(parser.out)
    lines: list[str] = []
    in_code = False
    for line in raw.split("\n"):
        if line.strip() == "```":
            in_code = not in_code
            lines.append("```")
            continue
        lines.append(line.rstrip() if in_code else " ".join(line.split()))
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    text = text.strip()
    if parser.links:
        text += "\n\nLinks on this page:\n" + "\n".join(
            f"- {words}: {href}" for href, words in parser.links.items()
        )
    return html.unescape(" ".join("".join(parser.title).split())), text


# --- search ------------------------------------------------------------------------


def search(query: str, max_results: int, settings: Settings) -> list[dict[str, str]]:
    body = json.dumps({
        "query": query,
        "max_results": max_results,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }).encode("utf-8")
    parts = urllib.parse.urlsplit(settings.search_url)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    kwargs: dict[str, Any] = {"timeout": SEARCH_SECONDS}
    if parts.scheme == "https":
        kwargs["context"] = ssl.create_default_context()
    connection = cls(parts.hostname, parts.port, **kwargs)
    try:
        connection.request("POST", parts.path or "/search", body=body, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.search_key}",
            "User-Agent": USER_AGENT,
        })
        reply = connection.getresponse()
        data = reply.read(MAX_PAGE_BYTES)
        if reply.status != 200:
            raise Refused(f"the search provider answered HTTP {reply.status}", 502, "error")
    except (OSError, http.client.HTTPException, ssl.SSLError) as error:
        raise Refused(f"the search provider could not be reached: {type(error).__name__}", 502, "error") from None
    finally:
        connection.close()
    try:
        answer = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError:
        raise Refused("the search provider's answer is not JSON", 502, "error") from None
    results = answer.get("results") if isinstance(answer, dict) else None
    kept: list[dict[str, str]] = []
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        kept.append({
            "title": " ".join(str(item.get("title") or "").split())[:200],
            "url": url[:MAX_URL_CHARS],
            "snippet": " ".join(str(item.get("content") or "").split())[:SNIPPET_CHARS],
        })
    return kept[:max_results]


# --- the service ---------------------------------------------------------------------


class Door:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(IN_FLIGHT)
        self.day = ""
        self.searches = 0

    def page(self, url: str) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            hit = self.cache.get(url)
            if hit is not None and now - hit[0] < CACHE_SECONDS:
                self.cache.move_to_end(url)
                return hit[1]
        result = read_page(url, self.settings)
        with self.lock:
            self.cache[url] = (now, result)
            while len(self.cache) > CACHE_ENTRIES:
                self.cache.popitem(last=False)
        return result

    def count_search(self) -> None:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self.lock:
            if today != self.day:
                self.day, self.searches = today, 0
            if self.searches >= self.settings.searches_per_day:
                raise Refused("the day's search allowance is used; read pages you already know "
                              "with fetch_page", 429, "limit")
            self.searches += 1


def _int(value: Any, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise Refused("offset, max_chars and max_results are whole numbers")
    return max(low, min(high, value))


def make_handler(door: Door, log: Any = None) -> type[BaseHTTPRequestHandler]:
    """The request handler; log lines go to ``log`` (standard output when not given)."""
    class Handler(BaseHTTPRequestHandler):
        server_version = "factory-web-door/1"
        sys_version = ""

        def _send(self, status: int, answer: dict[str, Any]) -> None:
            data = json.dumps(answer, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _log(self, kind: str, asked: str, outcome: str, status: int, size: int, started: float) -> None:
            # Called before the answer is sent: the line is there by the time the caller has its
            # answer, and a caller that has gone away still leaves its line.
            line = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "client": self.client_address[0], "kind": kind, "asked": asked[:MAX_URL_CHARS],
                    "outcome": outcome, "status": status, "chars": size,
                    "ms": int((time.monotonic() - started) * 1000)}
            out = log if log is not None else sys.stdout
            try:
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
                out.flush()
            except (OSError, ValueError):  # a log that cannot be written never costs the caller its answer
                pass

        def log_message(self, *args: Any) -> None:  # the one JSON line is the log
            pass

        def do_GET(self) -> None:  # noqa: N802
            started = time.monotonic()
            if self.path != "/health":
                self._log("other", self.path, "refused", 404, 0, started)
                self._send(404, {"status": "refused", "reason": "the door answers POST /fetch, "
                                 "POST /search and GET /health"})
                return
            self._send(200, {"status": "ok", "search": "configured" if door.settings.search_key
                             else "not configured"})

        def do_POST(self) -> None:  # noqa: N802
            started = time.monotonic()
            kind = {"/fetch": "fetch", "/search": "search"}.get(self.path, "other")
            asked = ""
            try:
                if kind == "other":
                    raise Refused("the door answers POST /fetch, POST /search and GET /health", 404)
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_BODY_BYTES:
                    raise Refused("the request must be a JSON object of at most 8 KB")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(body, dict):
                    raise Refused("the request must be a JSON object")
                if not door.slots.acquire(timeout=30):
                    raise Refused("the door is busy; try again shortly", 429, "limit")
                try:
                    if kind == "fetch":
                        asked = str(body.get("url") or "")
                        offset = _int(body.get("offset"), 0, 0, MAX_TEXT_CHARS)
                        chars = _int(body.get("max_chars"), DEFAULT_CHARS, 1_000, MAX_CHARS)
                        page = door.page(asked)
                        text = page["text"]
                        part = text[offset: offset + chars]
                        answer = {"status": "ok", **{k: v for k, v in page.items() if k != "text"},
                                  "text": part, "offset": offset, "total_chars": len(text)}
                        size = len(part)
                    else:
                        asked = " ".join(str(body.get("query") or "").split())
                        if not asked:
                            raise Refused("the search words are empty")
                        if len(asked) > MAX_QUERY_CHARS:
                            raise Refused(f"the search words are longer than {MAX_QUERY_CHARS} characters")
                        if not door.settings.search_key:
                            raise Refused("search is not configured on this door; fetch_page still "
                                          "reads pages whose address you know", 503, "not_configured")
                        count = _int(body.get("max_results"), 5, 1, MAX_RESULTS)
                        door.count_search()
                        results = search(asked, count, door.settings)
                        answer = {"status": "ok", "results": results}
                        size = sum(len(r["snippet"]) for r in results)
                finally:
                    door.slots.release()
            except Refused as refusal:
                self._log(kind, asked, refusal.word, refusal.status, 0, started)
                self._send(refusal.status, {"status": refusal.word, "reason": refusal.reason})
                return
            except (ValueError, UnicodeDecodeError):
                self._log(kind, asked, "refused", 400, 0, started)
                self._send(400, {"status": "refused", "reason": "the request is not readable JSON"})
                return
            except Exception as error:  # noqa: BLE001 — one bad page never stops the door
                self._log(kind, asked, "error", 500, 0, started)
                self._send(500, {"status": "error", "reason": f"the door failed: {type(error).__name__}"})
                return
            self._log(kind, asked, "ok", 200, size, started)
            self._send(200, answer)

    return Handler


def main() -> None:
    settings = Settings(dict(os.environ))
    door = Door(settings)
    server = ThreadingHTTPServer(settings.bind, make_handler(door))
    server.daemon_threads = True
    sys.stdout.write(json.dumps({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "start",
        "listening": f"{settings.bind[0]}:{settings.bind[1]}",
        "search": "configured" if settings.search_key else "not configured",
    }) + "\n")
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
