"""The web door (deploy/estate/web-door.py, 12 December 2026).

ai-transition docs/designs/web-tools-and-sandbox-reach-2026-12-12.md. Every
test here runs on this machine's loopback: a stand-in page server and a
stand-in search provider. The door's own test-only setting
WEB_DOOR_TEST_ALLOW_LOOPBACK lets it read the stand-in pages; everything else
it refuses is checked with that setting off. Nothing reaches the internet.
"""

from __future__ import annotations

import gzip
import importlib.util
import io
import ipaddress
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

DOOR_FILE = Path(__file__).resolve().parents[3] / "deploy" / "estate" / "web-door.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("web_door", DOOR_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["web_door"] = module
    spec.loader.exec_module(module)
    return module


door = _load()


def settings(**env: str) -> Any:
    base = {"WEB_DOOR_BIND": "127.0.0.1:31826", "WEB_DOOR_SEARCH_KEY_FILE": ""}
    return door.Settings({**base, **env})


# --- settings ------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0.0.0.0:31826", "[::]:31826", "31826", "host:31826",
                                   "10.0.0.1:0", "10.0.0.1:99999", "::1:31826"])
def test_it_listens_on_one_specific_address_only(value: str) -> None:
    with pytest.raises(SystemExit):
        door.parse_bind(value)


def test_a_specific_address_is_accepted() -> None:
    assert door.parse_bind("192.0.2.1:31826") == ("192.0.2.1", 31826)
    assert door.parse_bind("[fd00::1]:31826") == ("fd00::1", 31826)


def test_the_key_is_read_whole_or_by_name(tmp_path: Path) -> None:
    whole = tmp_path / "key"
    whole.write_text("tvly-abc\n")
    assert door.read_search_key(str(whole), "") == "tvly-abc"
    named = tmp_path / "env"
    named.write_text("OTHER=1\nexport TAVILY_API_KEY='tvly-xyz'\n")
    assert door.read_search_key(str(named), "TAVILY_API_KEY") == "tvly-xyz"
    with pytest.raises(SystemExit):
        door.read_search_key(str(named), "MISSING")
    spaced = tmp_path / "spaced"
    spaced.write_text("two words")
    with pytest.raises(SystemExit):
        door.read_search_key(str(spaced), "")
    assert door.read_search_key(str(tmp_path / "absent"), "") == ""


# --- what may be read ----------------------------------------------------------


@pytest.mark.parametrize("address", [
    "10.1.2.3", "172.16.0.1", "192.168.1.1", "127.0.0.1", "169.254.169.254", "100.64.0.1",
    "192.0.2.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "fc00::1", "fe80::1",
    "::ffff:10.0.0.1", "::ffff:8.8.8.8", "2002:0a00:0001::1", "64:ff9b::0a00:0001", "2001:db8::1",
])
def test_addresses_that_are_not_public_are_refused(address: str) -> None:
    assert not door.address_is_public(ipaddress.ip_address(address), settings())


@pytest.mark.parametrize("address", ["8.8.8.8", "151.101.1.69", "2606:4700:4700::1111"])
def test_public_addresses_are_read(address: str) -> None:
    assert door.address_is_public(ipaddress.ip_address(address), settings())


def test_an_operator_can_refuse_more_addresses() -> None:
    extra = settings(WEB_DOOR_REFUSE_ADDRESSES="8.8.8.0/24, 2606:4700::/32")
    assert not door.address_is_public(ipaddress.ip_address("8.8.8.8"), extra)
    assert not door.address_is_public(ipaddress.ip_address("2606:4700:4700::1111"), extra)


@pytest.mark.parametrize(("url", "word"), [
    ("ftp://example.com/", "http and https"),
    ("file:///etc/passwd", "http and https"),
    ("https://example.com:8443/", "80 and 443"),
    ("http://user:pw@example.com/", "login"),
    ("https://localhost/", "public internet"),
    ("https://printer.local/", "public internet"),
    ("https://gateway.internal/", "public internet"),
    ("https://intranet/", "without a dot"),
    ("https://example.com/a b", "space"),
    ("https://example.com/" + "a" * 2100, "longer than"),
    ("", "full address"),
])
def test_addresses_refused_before_any_lookup(url: str, word: str) -> None:
    with pytest.raises(door.Refused) as refused:
        door.check_url(url, settings(WEB_DOOR_REFUSE_HOSTS="factory.example"))
    assert word in refused.value.reason


def test_a_named_factory_host_is_refused() -> None:
    with pytest.raises(door.Refused):
        door.check_url("https://factory.example/", settings(WEB_DOOR_REFUSE_HOSTS="factory.example"))


def test_a_name_with_any_private_address_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def answers(*args: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr(door.socket, "getaddrinfo", answers)
    with pytest.raises(door.Refused) as refused:
        door.resolve_public("rebind.example", 443, settings())
    assert "not on the public internet" in refused.value.reason


def test_a_public_name_gives_the_address_it_was_checked_at(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(door.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700::6810:84e5", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.16.132.229", 443))])
    assert door.resolve_public("docs.example", 443, settings()) == "104.16.132.229"


# --- HTML to text --------------------------------------------------------------

PAGE = """<!doctype html><html><head><title>Search API &amp; keys</title>
<script>steal()</script><style>.x{}</style>
<body><nav><a href="/docs/auth">Authentication</a> Menu words</nav>
<main><h1>Search</h1><p>Send your key in the <code>x-api-key</code> header.</p>
<ul><li>one</li><li>two</li></ul>
<pre>curl -H "x-api-key: $KEY"
  https://api.example.com/v1/search</pre>
<table><tr><th>field</th><th>type</th></tr><tr><td>publish_date</td><td>string</td></tr></table>
<a href="https://example.com/answer#part">The answer</a>
</main><footer>Footer words</footer></body></html>"""


def test_html_keeps_headings_code_lists_tables_and_links() -> None:
    title, text = door.html_to_text(PAGE, "https://docs.example.com/search")
    assert title == "Search API & keys"
    assert "# Search" in text
    assert "Send your key in the `x-api-key` header." in text
    assert "- one" in text and "- two" in text
    assert '```\ncurl -H "x-api-key: $KEY"\n  https://api.example.com/v1/search\n```' in text
    assert "| publish_date | string" in text
    assert "steal()" not in text and ".x{}" not in text
    assert "Menu words" not in text and "Footer words" not in text
    links = text.split("Links on this page:")[1]
    assert "- Authentication: https://docs.example.com/docs/auth" in links
    assert "- The answer: https://example.com/answer" in links


def test_a_page_that_never_closes_its_head_still_has_its_body() -> None:
    _, text = door.html_to_text("<html><head><title>t</title><body><p>Body text</p>", "https://x.example/")
    assert "Body text" in text


# --- the running door, on loopback -------------------------------------------------


class _Pages(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        port = self.server.server_address[1]
        routes: dict[str, tuple[int, dict[str, str], bytes]] = {
            "/page": (200, {"Content-Type": "text/html; charset=utf-8"}, PAGE.encode()),
            "/long": (200, {"Content-Type": "text/plain"}, ("0123456789" * 3000).encode()),
            "/zipped": (200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"},
                        gzip.compress(b"compressed words")),
            "/hop": (302, {"Location": f"http://127.0.0.1:{port}/page"}, b""),
            "/to-private": (302, {"Location": "http://10.0.0.1/admin"}, b""),
            "/loop": (302, {"Location": "/loop"}, b""),
            "/program": (200, {"Content-Type": "application/octet-stream"}, b"\x7fELF"),
            "/huge": (200, {"Content-Type": "text/plain"}, b"a" * (2 * 1024 * 1024 + 10)),
        }
        status, headers, body = routes.get(self.path, (404, {"Content-Type": "text/plain"}, b"no"))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class _Provider(BaseHTTPRequestHandler):
    seen: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append({"auth": self.headers.get("Authorization"), "body": body})
        answer = json.dumps({"answer": "A HOSTED MODEL'S SUMMARY", "results": [
            {"title": "Docs", "url": "https://docs.example.com/a", "content": "snippet  one", "score": 0.9,
             "raw_content": "everything"},
            {"title": "Bad", "url": "javascript:alert(1)", "content": "x"},
        ]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args: Any) -> None:
        pass


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    pages, provider = _serve(_Pages), _serve(_Provider)
    _Provider.seen = []
    key = tmp_path / "key"
    key.write_text("tvly-test-key")
    config = door.Settings({
        "WEB_DOOR_BIND": "127.0.0.1:31826",
        "WEB_DOOR_SEARCH_KEY_FILE": str(key),
        "WEB_DOOR_SEARCH_URL": f"http://127.0.0.1:{provider.server_address[1]}/search",
        "WEB_DOOR_SEARCHES_PER_DAY": "3",
        "WEB_DOOR_TEST_ALLOW_LOOPBACK": "1",
    })
    log = io.StringIO()
    server = ThreadingHTTPServer(("127.0.0.1", 0), door.make_handler(door.Door(config), log))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {"door": f"http://127.0.0.1:{server.server_address[1]}",
               "pages": f"http://127.0.0.1:{pages.server_address[1]}", "log": log}
    finally:
        for s in (server, pages, provider):
            s.shutdown()
            s.server_close()


def _ask(base: str, route: str, body: Any) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    request = urllib.request.Request(base + route, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_a_page_is_read_as_text_in_parts(running: dict[str, Any]) -> None:
    status, answer = _ask(running["door"], "/fetch", {"url": running["pages"] + "/hop", "max_chars": 1000})
    assert status == 200 and answer["status"] == "ok"
    assert answer["final_url"] == running["pages"] + "/page"
    assert answer["title"] == "Search API & keys" and "`x-api-key`" in answer["text"]
    status, first = _ask(running["door"], "/fetch", {"url": running["pages"] + "/long", "max_chars": 1000})
    assert first["total_chars"] == 30000 and len(first["text"]) == 1000
    status, later = _ask(running["door"], "/fetch",
                         {"url": running["pages"] + "/long", "offset": 29500, "max_chars": 1000})
    assert later["offset"] == 29500 and len(later["text"]) == 500
    _, zipped = _ask(running["door"], "/fetch", {"url": running["pages"] + "/zipped"})
    assert zipped["text"] == "compressed words"


@pytest.mark.parametrize(("path", "status", "word"), [
    ("/to-private", 400, "public internet"),
    ("/loop", 502, "redirected more than 5"),
    ("/program", 415, "not text"),
])
def test_what_the_door_will_not_read(running: dict[str, Any], path: str, status: int, word: str) -> None:
    code, answer = _ask(running["door"], "/fetch", {"url": running["pages"] + path})
    assert code == status and word in answer["reason"]


def test_a_page_larger_than_the_limit_is_cut_and_says_so(running: dict[str, Any]) -> None:
    _, answer = _ask(running["door"], "/fetch", {"url": running["pages"] + "/huge"})
    assert answer["truncated_source"] is True and answer["total_chars"] == door.MAX_TEXT_CHARS


def test_bad_requests_get_plain_sentences(running: dict[str, Any]) -> None:
    assert _ask(running["door"], "/fetch", b"not json")[0] == 400
    assert _ask(running["door"], "/fetch", [1])[0] == 400
    assert _ask(running["door"], "/fetch", {"url": running["pages"] + "/page", "offset": "x"})[0] == 400
    assert _ask(running["door"], "/elsewhere", {"url": "x"})[0] == 404
    assert _ask(running["door"], "/fetch", {"url": "x" * 9000})[0] == 400


def test_search_passes_only_title_address_and_snippet(running: dict[str, Any]) -> None:
    status, answer = _ask(running["door"], "/search", {"query": "  example  api ", "max_results": 50})
    assert status == 200
    assert answer == {"status": "ok", "results": [
        {"title": "Docs", "url": "https://docs.example.com/a", "snippet": "snippet one"}]}
    sent = _Provider.seen[0]
    assert sent["auth"] == "Bearer tvly-test-key"
    assert sent["body"]["query"] == "example api" and sent["body"]["max_results"] == 10
    assert sent["body"]["include_answer"] is False and sent["body"]["include_raw_content"] is False


def test_the_daily_search_allowance_is_kept(running: dict[str, Any]) -> None:
    codes = [_ask(running["door"], "/search", {"query": f"q{i}"})[0] for i in range(4)]
    assert codes == [200, 200, 200, 429]


def test_every_request_writes_one_log_line_without_the_key(running: dict[str, Any]) -> None:
    _ask(running["door"], "/fetch", {"url": running["pages"] + "/page"})
    _ask(running["door"], "/search", {"query": "words"})
    _ask(running["door"], "/fetch", {"url": "http://10.0.0.1/"})
    lines = [json.loads(line) for line in running["log"].getvalue().splitlines()]
    assert [(line["kind"], line["outcome"]) for line in lines] == [
        ("fetch", "ok"), ("search", "ok"), ("fetch", "refused")]
    assert lines[0]["asked"] == running["pages"] + "/page" and lines[1]["asked"] == "words"
    assert "tvly-test-key" not in running["log"].getvalue()


def test_a_log_that_cannot_be_written_does_not_cost_the_caller_its_answer(running: dict[str, Any]) -> None:
    running["log"].close()
    status, answer = _ask(running["door"], "/fetch", {"url": running["pages"] + "/page"})
    assert status == 200 and answer["status"] == "ok"
    assert _ask(running["door"], "/fetch", {"url": "http://10.0.0.1/"})[0] == 400


def test_without_a_key_search_says_so_and_pages_still_work(tmp_path: Path) -> None:
    config = door.Settings({"WEB_DOOR_BIND": "127.0.0.1:31826",
                            "WEB_DOOR_SEARCH_KEY_FILE": str(tmp_path / "none")})
    server = _serve(door.make_handler(door.Door(config), io.StringIO()))
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        code, answer = _ask(base, "/search", {"query": "x"})
        assert code == 503 and answer["status"] == "not_configured"
        with urllib.request.urlopen(base + "/health", timeout=10) as reply:
            assert json.loads(reply.read()) == {"status": "ok", "search": "not configured"}
        code, answer = _ask(base, "/fetch", {"url": "http://127.0.0.1/"})
        assert code == 400 and "public internet" in answer["reason"]
    finally:
        server.shutdown()
        server.server_close()
