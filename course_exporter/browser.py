"""Browser seam over an OpenClaw node: the owner's logged-in Chrome evaluates the page scripts; cookies stay there."""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from contextlib import contextmanager
from typing import Any, Callable, Generator, Mapping
from urllib.parse import urlsplit

from .media import redact
from .model import BrowserError, PageNotReady, UnsupportedMedia

LOST_TAB = "tab not found"
POLL_SECONDS = 1.5
SETTLE_POLLS = 2
"""Polls in a row with the same text length before a page counts as rendered."""
EXPAND_ROUNDS = 4
PDF_MAGIC = b"%PDF-"
FETCH_CEILING_BYTES = 12 << 20
"""Largest body fetch() returns: its base64 has to fit the gateway's 25 MiB WebSocket payload with room to spare."""
FETCH_MAX_HEADERS = 4
FETCH_MAX_HEADER_VALUE = 64
FORBIDDEN_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization", "set-cookie"})
"""Credentials stay in the owner's browser: fetch() never carries one on the bridge."""
_HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")
_IDENTITY = {None, "", "identity"}
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")

Runner = Callable[..., subprocess.CompletedProcess]

_READY = "!!document.querySelector({selector})"
_TEXT_LENGTH = "document.readyState === 'complete' ? document.body.innerText.length : -1"
_EXPAND = r"""(async () => {
    for (let round = 0; round < %d; round++) {
        const closed = [...document.querySelectorAll('[role="button"][aria-expanded="false"]')];
        if (!closed.length) return 0;
        closed.forEach(button => button.click());
        await new Promise(done => setTimeout(done, %d));
    }
    return document.querySelectorAll('[role="button"][aria-expanded="false"]').length;
})()""" % (EXPAND_ROUNDS, int(POLL_SECONDS * 1000))
_FETCH = r"""(async () => {
    const url = new URL(%(url)s);
    if (url.origin !== location.origin) return {refused: 'the tab left the origin'};
    let response;
    try {
        response = await fetch(url, {headers: %(headers)s, redirect: 'manual', credentials: 'same-origin',
                                     cache: 'no-store'});
    } catch (error) {
        return {failed: 'network error'};
    }
    if (response.type === 'opaqueredirect') return {refused: 'redirect'};
    if (!response.ok) return {status: response.status};
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.length;
        if (size > %(ceiling)d) {
            await reader.cancel();
            return {refused: 'body over %(ceiling)d bytes'};
        }
        chunks.push(value);
    }
    const body = new Uint8Array(size);
    let at = 0;
    for (const chunk of chunks) { body.set(chunk, at); at += chunk.length; }
    let binary = '';
    for (let i = 0; i < size; i += 0x8000) binary += String.fromCharCode(...body.subarray(i, i + 0x8000));
    return {b64: btoa(binary), contentLength: response.headers.get('content-length'),
            contentEncoding: response.headers.get('content-encoding')};
})()"""


class OpenClawBrowser:
    """One tab per origin, opened on the first URL of that origin and never navigated (a navigated tab drops out of
    the extension's reach); scripts read other same-origin pages with fetch(). A lost tab is reopened once.
    `render` and `pdf` use a fresh tab of their own and close it."""

    def __init__(self, node: str, profile: str, openclaw: str, timeout_ms: int = 60000,
                 run: Runner = subprocess.run, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._node = node
        self._profile = profile
        self._openclaw = openclaw
        self._timeout_ms = timeout_ms
        self._run = run
        self._sleep = sleep
        self._clock = clock
        self._tabs: dict[str, str] = {}

    def evaluate(self, url: str, script: str) -> Any:
        try:
            return self._evaluate_in(self._tab(url), script)
        except BrowserError as error:
            if LOST_TAB not in str(error):
                raise
            self._tabs.pop(_origin(url), None)
            return self._evaluate_in(self._tab(url), script)

    def render(self, url: str, script: str, ready_selector: str, timeout_s: float = 45) -> Any:
        with self._fresh_tab(url) as target:
            self._wait_for(target, _READY.format(selector=json.dumps(ready_selector)), timeout_s)
            return self._evaluate_in(target, script)

    def pdf(self, url: str, ready_selector: str = "", timeout_s: float = 60) -> bytes:
        with self._fresh_tab(url) as target:
            if ready_selector:
                self._wait_for(target, _READY.format(selector=json.dumps(ready_selector)), timeout_s)
            self._wait_until_settled(target, timeout_s)
            self._evaluate_in(target, _EXPAND)
            payload = self._invoke("POST", "/pdf", {"targetId": target})
        return _pdf_bytes(payload)

    def fetch(self, url: str, headers: Mapping[str, str]) -> bytes:
        """Runs only in a tab this run already opened on the URL's origin through `evaluate`; it never opens one."""
        _refuse_unsafe_request(url, headers)
        origin = _origin(url)
        if origin not in self._tabs:
            raise BrowserError("fetch: no tab of this run is open on that origin")
        script = _FETCH % {"url": json.dumps(url), "headers": json.dumps(dict(headers)), "ceiling": FETCH_CEILING_BYTES}
        return _fetched_body(self._fetch_reply(origin, script))

    def _fetch_reply(self, origin: str, script: str) -> Any:
        """The bridge output of a fetch may hold body bytes, so a failure keeps none of it: a fixed message only."""
        try:
            return self._evaluate_in(self._tabs[origin], script)
        except BrowserError as error:
            lost = LOST_TAB in str(error)
        if lost:
            self._tabs.pop(origin, None)
            raise BrowserError(f"fetch: {LOST_TAB}")
        raise BrowserError("fetch: the bridge call failed")

    def close(self) -> None:
        for target in self._tabs.values():
            self._close_tab(target)
        self._tabs.clear()

    def _tab(self, url: str) -> str:
        origin = _origin(url)
        if origin not in self._tabs:
            self._tabs[origin] = self._open_tab(url)
        return self._tabs[origin]

    @contextmanager
    def _fresh_tab(self, url: str) -> Generator[str]:
        target = self._open_tab(url)
        try:
            yield target
        finally:
            self._close_tab(target)

    def _open_tab(self, url: str) -> str:
        opened = self._call("POST", "/tabs/open", {"url": url})
        target = opened.get("suggestedTargetId") or opened.get("targetId")
        if not target:
            raise BrowserError("tabs/open returned no target id")
        return target

    def _close_tab(self, target: str) -> None:
        try:
            self._call("DELETE", f"/tabs/{target}", None)
        except BrowserError:
            pass

    def _wait_for(self, target: str, condition: str, timeout_s: float) -> None:
        deadline = self._clock() + timeout_s
        while not self._evaluate_in(target, condition):
            if self._clock() >= deadline:
                raise PageNotReady(f"page did not render within {timeout_s:.0f}s")
            self._sleep(POLL_SECONDS)

    def _wait_until_settled(self, target: str, timeout_s: float) -> None:
        """Waits for the load event, then for the text length to hold still: client-rendered pages fill in late."""
        deadline = self._clock() + timeout_s
        last, steady = -1, 0
        while steady < SETTLE_POLLS:
            if self._clock() >= deadline:
                raise BrowserError(f"page did not settle within {timeout_s:.0f}s")
            self._sleep(POLL_SECONDS)
            length = self._evaluate_in(target, _TEXT_LENGTH)
            steady = steady + 1 if isinstance(length, int) and length > 0 and length == last else 0
            last = length

    def _evaluate_in(self, target: str, script: str) -> Any:
        result = self._call("POST", "/act", {"kind": "evaluate", "targetId": target, "fn": f"async () => ({script})"})
        return result.get("result")

    def _call(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        return self._invoke(method, path, body).get("result") or {}

    def _invoke(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        """The proxy reply's payload: `result`, plus `files` for a route that returns one."""
        params: dict[str, Any] = {"method": method, "path": path, "query": {"profile": self._profile}}
        if body is not None:
            params["body"] = body
        args = [self._openclaw, "nodes", "invoke", "--node", self._node, "--command", "browser.proxy",
                "--params", json.dumps(params, ensure_ascii=False), "--json",
                "--timeout", str(self._timeout_ms), "--invoke-timeout", str(self._timeout_ms)]
        try:
            proc = self._run(args, capture_output=True, text=True, timeout=self._timeout_ms / 1000 + 60)
        except subprocess.TimeoutExpired:
            raise BrowserError(f"{path}: openclaw timed out") from None
        if proc.returncode != 0:
            raise BrowserError(f"{path}: openclaw exit {proc.returncode}: {_bridge_text(proc.stderr + proc.stdout)}")
        return _payload(path, proc.stdout)


def _bridge_text(text: str) -> str:
    """Bridge output fit for an error message: no URL, and no base64 run, which may be a fetched body."""
    return redact(_BASE64_RUN.sub("<data>", text), 300)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def _refuse_unsafe_request(url: str, headers: Mapping[str, str]) -> None:
    """Checked before any argv exists: an https URL with no credentials, query or fragment, and a few short,
    credential-free headers."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("fetch takes an https URL only")
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise ValueError("fetch refuses a URL with credentials, a query string or a fragment")
    if len(headers) > FETCH_MAX_HEADERS:
        raise ValueError(f"fetch sends at most {FETCH_MAX_HEADERS} headers")
    for name, value in headers.items():
        if not _HEADER_NAME.fullmatch(name) or name.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"fetch refuses the header {name!r}")
        if len(value) > FETCH_MAX_HEADER_VALUE or not value.isprintable():
            raise ValueError(f"fetch refuses the value of header {name!r}")


def _fetched_body(reply: Any) -> bytes:
    """Decodes the page's reply and checks it is whole; the message never carries the body."""
    if not isinstance(reply, dict):
        raise BrowserError("fetch: the page returned no reply")
    if "status" in reply:
        _refuse_status(reply["status"])
    if "refused" in reply:
        raise UnsupportedMedia(f"fetch refused: {redact(str(reply['refused']), 100)}")
    if "failed" in reply or not isinstance(reply.get("b64"), str):
        raise BrowserError(f"fetch failed: {redact(str(reply.get('failed', 'no body')), 100)}")
    body = _decoded(reply["b64"])
    _check_length(len(body), reply.get("contentLength"), reply.get("contentEncoding"))
    return body


def _refuse_status(status: Any) -> None:
    """A busy or failing server is worth a rerun; any other HTTP error is the site's answer for this file."""
    code = status if isinstance(status, int) else 0
    if code == 429 or code >= 500:
        raise BrowserError(f"fetch failed: HTTP {code}")
    raise UnsupportedMedia(f"fetch refused: HTTP {code}")


def _decoded(b64: str) -> bytes:
    if len(b64) > (FETCH_CEILING_BYTES + 2) // 3 * 4:
        raise UnsupportedMedia(f"fetch refused: body over {FETCH_CEILING_BYTES} bytes")
    try:
        return base64.b64decode(b64, validate=True)
    except ValueError:
        raise BrowserError("fetch: the reply is not base64") from None


def _check_length(received: int, content_length: Any, content_encoding: Any) -> None:
    """Compares the body with Content-Length only when the bytes on the wire are the bytes received."""
    if content_length is None or content_encoding not in _IDENTITY:
        return
    if str(content_length).isdigit() and int(content_length) == received:
        return
    raise UnsupportedMedia(f"fetch refused: received {received} bytes, Content-Length says {content_length}")


def _payload(path: str, stdout: str) -> dict[str, Any]:
    try:
        reply = json.loads(stdout)
    except json.JSONDecodeError:
        raise BrowserError(f"{path}: openclaw printed no JSON") from None
    payload = reply.get("payload") or {}
    result = payload.get("result") or {}
    if not reply.get("ok") or not result.get("ok", True):
        raise BrowserError(f"{path}: browser call not ok: {_bridge_text(str(result.get('error') or reply.get('error')))}")
    return payload


def _pdf_bytes(payload: dict[str, Any]) -> bytes:
    for item in payload.get("files") or []:
        if not isinstance(item, dict) or item.get("mimeType") != "application/pdf":
            continue
        try:
            data = base64.b64decode(item.get("base64") or "", validate=True)
        except ValueError:
            raise BrowserError("/pdf: file envelope is not base64") from None
        if data.startswith(PDF_MAGIC):
            return data
    raise BrowserError("/pdf: the reply carried no PDF")
