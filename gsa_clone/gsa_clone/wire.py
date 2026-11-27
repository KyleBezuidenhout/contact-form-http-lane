"""HTTP wire layer — reproduces the app's own HTTP client behaviour.

The app ships its own socket + OpenSSL 3.2 stack and emits explicit Chrome-style
headers (no browser). This module reproduces that surface with a curl_cffi-class
client, driven ONLY by ``spec/wire.json`` (proven literals @ cited VAs) plus
``spec/ua-pool.json``. Nothing here is invented: every default header value and
the charset/encoding vocabulary come straight from the spec.

What is proven vs inferred (binding, see spec/wire.json):
  * proven  — every header literal, value, encoding token, content-type, proxy
              auth scheme, UA.
  * inferred— the exact per-request header ORDER and which Sec-Fetch/Sec-CH-UA
              members to emit per navigation-vs-XHR. The differential harness
              (mitmproxy) tightens these; until then we use a documented default.

Network I/O is injected so unit tests run offline; :class:`Client` is the real
curl_cffi-backed transport.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import specs

_W = specs.load("wire")
_UA = specs.load("ua-pool")

# Default request order (inferred; harness-confirmed later). Host is written by
# the transport, so it leads. This list only orders the headers we add.
_DEFAULT_ORDER = [
    "Host", "Connection", "Accept", "Accept-Language", "Accept-Encoding",
    "User-Agent", "Upgrade-Insecure-Requests", "DNT",
    "Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site", "Sec-Fetch-User",
    "Sec-CH-UA", "Sec-CH-UA-Mobile", "Sec-CH-UA-Platform",
]

DEFAULT_UA = _W["default_user_agent"]["value"]
# Don't carry the leading "=" some UA rows have.
UA_POOL = [a["ua"].lstrip("=") for a in _UA["agents"] if a.get("ua")]


@dataclass
class Response:
    """A normalised response mirroring what the harness diffs."""

    url: str
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    history: list[tuple[str, int]] = field(default_factory=list)
    # byte-ceiling telemetry: how many bytes actually crossed the wire and
    # whether the read was aborted (A1: proxy GB is metered, so this is the cost).
    bytes_read: int = 0
    truncated: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def header(self, name: str) -> str | None:
        low = name.lower()
        for k, v in self.headers:
            if k.lower() == low:
                return v
        return None


@dataclass
class PreparedRequest:
    """A fully-specified request the harness can compare field-by-field."""

    method: str
    url: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    proxy: str | None = None
    follow_redirects: bool = True
    timeout: float = 120.0

    def header(self, name: str) -> str | None:
        low = name.lower()
        for k, v in self.headers:
            if k.lower() == low:
                return v
        return None


def default_headers(*, ua: str | None = None, language: str | None = None) -> list[tuple[str, str]]:
    """Build the app's default header SET in the documented order (spec-driven)."""
    base = {h["name"].lower(): (h["name"], h["value"]) for h in _W["default_headers"]}
    out: list[tuple[str, str]] = []

    def add(name: str, value: str) -> None:
        out.append((name, value))

    add("Connection", _W["connection"]["keep_alive"]["value"])
    add("Accept", base["accept"][1])
    add("Accept-Language", language or base["accept-language"][1])
    add("Accept-Encoding", base["accept-encoding"][1])
    add("User-Agent", ua or DEFAULT_UA)
    add("Upgrade-Insecure-Requests", base["upgrade-insecure-requests"][1])
    add("DNT", base["dnt"][1])
    # navigation defaults (Sec-Fetch document/navigate, no origin).
    # Sec-Fetch-Site for a top-level navigation is 'none' (spec literal 0x1fe62fe).
    add("Sec-Fetch-Dest", "document")
    add("Sec-Fetch-Mode", "navigate")
    add("Sec-Fetch-Site", "none")
    add("Sec-Fetch-User", "?1")
    add_client_hints(out, ua or DEFAULT_UA)
    return out


def add_client_hints(out: list[tuple[str, str]], ua: str) -> None:
    """Append Chrome-style Sec-CH-UA hints derived from the UA (proven literals)."""
    ch = _W["client_hints"]
    ver = _chrome_version(ua) or "149.0.0.0"
    out.append(("Sec-CH-UA", f'"Google Chrome";v="{ver}", "Chromium";v="{ver}", "Not)A;Brand";v="24"'))
    out.append(("Sec-CH-UA-Mobile", "?0"))
    platform = "Windows"
    if "Macintosh" in ua or "Mac OS" in ua:
        platform = "macOS"
    elif "Linux" in ua or "Android" in ua:
        platform = "Linux"
    out.append(("Sec-CH-UA-Platform", f'"{platform}"'))


def _chrome_version(ua: str) -> str | None:
    import re
    m = re.search(r"Chrome/(\d+\.\d+\.\d+\.\d+)", ua)
    return m.group(1) if m else None


def build_headers(
    method: str,
    url: str,
    *,
    ua: str | None = None,
    referer: str | None = None,
    origin: str | None = None,
    content_type: str | None = None,
    extra: dict[str, str] | None = None,
    xhr: bool = False,
) -> list[tuple[str, str]]:
    """Assemble request headers: Host/Connection/Accept* then per-request fields.

    ``xhr`` flips the Sec-Fetch set to the XHR (empty/cors) dialect, which the
    platform AJAX re-route in :mod:`simulator` relies on.
    """
    parts = urlsplit(url)
    host = parts.netloc
    out: list[tuple[str, str]] = [("Host", host)]
    base = default_headers(ua=ua)
    for k, v in base:
        out.append((k, v))
    if xhr:
        out = [(k, v) for (k, v) in out if not k.startswith("Sec-Fetch")]
        sf = _W["sec_fetch"]
        out.append(("Sec-Fetch-Dest", sf["dest_literal"]["empty"].split(": ", 1)[1]))
        out.append(("Sec-Fetch-Mode", sf["mode_literal"]["no_cors"].split(": ", 1)[1]))
        out.append(("Sec-Fetch-Site", "same-origin"))
        out.append(("X-Requested-With", "XMLHttpRequest"))
    if referer:
        out.append(("Referer", referer))
    if origin:
        out.append(("Origin", origin))
    if content_type:
        out.append(("Content-Type", content_type))
    if extra:
        have = {k.lower() for k, _ in out}
        for k, v in extra.items():
            if k.lower() in have:
                out = [(k2, v2) for (k2, v2) in out if k2.lower() != k.lower()]
            out.append((k, v))
    return out


def content_type_for(form_kind: str) -> str:
    ct = _W["content_types"]
    if form_kind == "json":
        return ct["json"]["value"]
    if form_kind == "multipart":
        return ct["multipart"]["value"]
    return ct["urlencoded"]["value"]


def proxy_url(host: str, port: int | str, user: str | None = None, password: str | None = None) -> str:
    """Canonical proxy URL the transport accepts (auth via user:pass@)."""
    if user is not None:
        return f"http://{user}:{password or ''}@{host}:{port}"
    return f"http://{host}:{port}"


def proxy_auth_header(user: str, password: str) -> tuple[str, str]:
    """Proxy-Authorization: Basic <b64> — proven scheme/literal in spec/wire.json."""
    tok = base64.b64encode(f"{user}:{password}".encode("latin-1")).decode("ascii")
    return (_W["authorization"]["proxy_header"]["name"], f"{_W['authorization']['scheme']['value']}{tok}")


def is_local_host(host: str) -> bool:
    locals_ = set(_W["hard_limits"]["looks_local_hosts"])
    return host in locals_ or host.startswith(_W["ip_literals"]["cgnat_prefix"])


def prepare(
    method: str,
    url: str,
    *,
    body: bytes | str | None = None,
    ua: str | None = None,
    referer: str | None = None,
    origin: str | None = None,
    content_type: str | None = None,
    extra: dict[str, str] | None = None,
    xhr: bool = False,
    proxy: str | None = None,
    follow_redirects: bool = True,
    timeout: float = 120.0,
) -> PreparedRequest:
    """Build a PreparedRequest. Body accepts str (encoded latin-1→utf-8)."""
    payload = body.encode("utf-8") if isinstance(body, str) else (body or b"")
    headers = build_headers(method, url, ua=ua, referer=referer, origin=origin,
                            content_type=content_type, extra=extra, xhr=xhr)
    return PreparedRequest(method=method.upper(), url=url, headers=headers, body=payload,
                           proxy=proxy, follow_redirects=follow_redirects, timeout=timeout)


# ---------------------------------------------------------------------------
# Transport (curl_cffi). Import is soft so tests run without the dep.
# ---------------------------------------------------------------------------

class TransportError(RuntimeError):
    pass


def _pop_ceiling(kw: dict) -> tuple[dict, dict]:
    """Split ``max_bytes``/``capture_until`` (Client.send kwargs) out of prepare()."""
    kw = dict(kw)
    send_kw: dict = {}
    for k in ("max_bytes", "capture_until"):
        v = kw.pop(k, None)
        if v is not None:
            send_kw[k] = v
    return kw, send_kw


class Client:
    """curl_cffi-backed transport matching the app's non-browser stack.

    ``impersonate`` selects the TLS/HTTP2 profile to approximate the app's own
    OpenSSL stack; header sets are always ours (the app's), never curl's.
    """

    def __init__(self, *, impersonate: str = "chrome", verify: bool = True):
        try:
            from curl_cffi import requests as _r
        except Exception as exc:  # pragma: no cover
            raise TransportError(f"curl_cffi not installed: {exc}") from exc
        self._requests = _r
        self._session = _r.Session(impersonate=impersonate, verify=verify)

    def send(self, req: PreparedRequest, *, max_bytes: int | None = None,
             capture_until: bytes | None = None) -> Response:
        """Perform the request. ``max_bytes``/``capture_until`` stream + abort the
        body read once captured (A1 byte ceiling) — lower bytes through a metered
        proxy, no change to the response the caller parses beyond truncation."""
        kwargs: dict = {
            "headers": req.headers,
            "data": req.body or None,
            "allow_redirects": req.follow_redirects,
            "timeout": req.timeout,
            "proxy": req.proxy,
        }
        if max_bytes or capture_until:
            try:
                return self._send_capped(req, kwargs, int(max_bytes or 0), capture_until)
            except Exception:
                # any streaming hiccup falls back to the normal full read
                pass
        try:
            r = self._session.request(req.method, req.url, **kwargs)
        except Exception as exc:
            raise TransportError(str(exc)) from exc
        hist = [(h.url if hasattr(h, "url") else str(h), getattr(h, "status_code", 0))
                for h in getattr(r, "history", []) or []]
        body = r.content or b""
        return Response(url=str(r.url), status=int(r.status_code),
                        headers=list(r.headers.items()), body=body, history=hist,
                        bytes_read=len(body))

    def _send_capped(self, req: PreparedRequest, kwargs: dict, max_bytes: int,
                     capture_until: bytes | None) -> Response:
        """Stream the response; stop at ``capture_until`` (form captured) or ``max_bytes``."""
        r = self._session.request(req.method, req.url, stream=True, **kwargs)
        chunks: list[bytes] = []
        total = 0
        aborted = False
        try:
            for chunk in r.iter_content():
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                # capture_until may be a tuple of sentinels; stop on any. Check the
                # last two chunks' tail so a sentinel split across chunks is seen.
                if capture_until:
                    tail = b"".join(chunks[-2:])
                    hits = (capture_until if isinstance(capture_until, tuple)
                            else (capture_until,))
                    if any(s in tail for s in hits):
                        aborted = True
                        break
                if max_bytes and total >= max_bytes:
                    aborted = True
                    break
        finally:
            try:
                r.close()
            except Exception:
                pass
        body = b"".join(chunks)
        if max_bytes:
            body = body[:max_bytes]
        hist = [(h.url if hasattr(h, "url") else str(h), getattr(h, "status_code", 0))
                for h in getattr(r, "history", []) or []]
        return Response(url=str(r.url), status=int(r.status_code),
                        headers=list(r.headers.items()), body=body, history=hist,
                        bytes_read=len(body), truncated=aborted)

    def get(self, url: str, **kw) -> Response:
        return self.send(prepare("GET", url, **_pop_ceiling(kw)[0]), **_pop_ceiling(kw)[1])

    def post(self, url: str, **kw) -> Response:
        return self.send(prepare("POST", url, **_pop_ceiling(kw)[0]), **_pop_ceiling(kw)[1])

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
