"""Engine adapter: locate gsa_clone, hold the wire client, expose one send call.

``gsa_clone`` is a sibling project. Rather than vendor it, we import it from a
configurable path (env ``GSA_CLONE_PATH`` or the known project layout) and fail
loudly if it or its specs are missing. The panel then only talks to :class:`Engine`.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

_CLONE_CANDIDATES = [
    Path(os.environ["GSA_CLONE_PATH"]) if os.environ.get("GSA_CLONE_PATH") else None,
    Path(__file__).resolve().parent.parent / "gsa_clone",          # sibling of gsa_v2
    Path(r"C:\Users\User\Desktop\Contact Form\gsa_clone"),          # PC layout
    Path.home() / "Desktop" / "Contact Form" / "gsa_clone",
]


class EngineNotFound(RuntimeError):
    pass


def _real_clone_candidates() -> list[Path]:
    """Parent dirs that actually contain a usable ``gsa_clone/gsa_clone/sender.py``."""
    return [c for c in _CLONE_CANDIDATES if c and (c / "gsa_clone" / "sender.py").exists()]


def load_clone():
    """Import and return the real ``gsa_clone`` package.

    Robust against the layout where the project root is ALSO named ``gsa_clone``
    (so a bare ``import gsa_clone`` can hit the outer dir as a namespace package
    with no attributes). We purge any stale import and require the package to
    actually expose ``sender``.
    """
    import importlib

    def _usable(mod) -> bool:
        return hasattr(mod, "sender") and hasattr(mod, "wire")

    # 1. already importable AND usable
    try:
        mod = importlib.import_module("gsa_clone")
        if _usable(mod):
            return mod
    except ImportError:
        pass

    # 2. try each real candidate parent, purging stale caches first
    for cand in _real_clone_candidates():
        if str(cand) not in sys.path:
            sys.path.insert(0, str(cand))
        for name in [n for n in list(sys.modules) if n == "gsa_clone" or n.startswith("gsa_clone.")]:
            del sys.modules[name]
        importlib.invalidate_caches()
        mod = importlib.import_module("gsa_clone")
        if _usable(mod):
            return mod

    raise EngineNotFound(
        "gsa_clone not found (needs sender.py+wire.py); set GSA_CLONE_PATH. Tried: "
        + ", ".join(str(c) for c in _CLONE_CANDIDATES if c))


@dataclass
class EngineResult:
    url: str
    bit: int
    status_text: str
    sent: bool
    detail: str = ""
    http_status: int | None = None
    platform: str | None = None
    result_code: str = "failed_unknown"
    proxy_failed: bool = False
    verified: bool = False
    # 2xx with no confirmation/error marker: accepted but silent — settle terminal.
    unconfirmed: bool = False
    # Typed sub-reason for the escalation router + dashboard (see sender.TYPED_REASON_RULES).
    typed_reason: str | None = None
    bucket: str | None = None
    # The URL that actually held the form (the followed contact hop when the
    # landing had none). The runner persists it as the host's form memory, so
    # without it the hint always pointed back at the formless landing page.
    candidate: str | None = None
    # Resolved form action the POST was built against (null when the loose/JS
    # recovery was used) — the raw "where did the form post to" fact.
    form_action: str | None = None
    bytes_read: int = 0


_RESULT_CODE_BY_BIT_NAME = {
    "SENT": "success_confirmed",
    "FAILED_JS": "field_not_found",
    "FAILED": "failed_unknown",
    "NO_FORM": "field_not_found",
    "NO_LINKS": "failed_unknown",
    "FILTERED": "filtered",
}


class Engine:
    """Thin, stateful wrapper over ``gsa_clone`` with a reusable transport."""

    def __init__(self, *, client=None, identity: dict | None = None,
                 ua: str | None = None, proxy: str | None = None,
                 timeout: float = 120.0, verify: bool = True,
                 max_bytes: int | None = None, prescreen_first: bool = False):
        self._clone = load_clone()
        self._wire = self._clone.wire
        self._sender = self._clone.sender
        self._status = self._clone.status
        self.identity = identity or {}
        self.ua = ua
        self.proxy = proxy
        self.timeout = timeout
        self.verify = verify
        self._client = client
        self.max_bytes = max_bytes
        self.prescreen_first = prescreen_first

    def _ensure_client(self):
        if self._client is None:
            self._client = self._wire.Client(verify=self.verify)
        return self._client

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def prescreen(self, url: str, *, proxy: str | None = None, timeout: float = 8.0):
        """Cheap DNS+HEAD gate for ``url`` (None when the host is worth a fetch)."""
        return self._sender.prescreen(url, self._ensure_client(), ua=self.ua,
                                      proxy=self.proxy if proxy is None else proxy,
                                      timeout=timeout)

    def fetch(self, url: str, *, proxy: str | None = None,
              follow_contact_link: bool = True, hint: str | None = None):
        """One GET (plus contact hop). Returns the clone's ``Page``, which the
        caller can reuse for the submit so the page is fetched exactly once.

        ``hint`` is a remembered form-bearing URL for this host, probed first.
        """
        return self._sender.fetch_page(
            url, self._ensure_client(), ua=self.ua,
            proxy=self.proxy if proxy is None else proxy,
            follow_contact_link=follow_contact_link, max_bytes=self.max_bytes,
            hint_path=hint)

    def failure(self, url: str, detail: str):
        """A transport-failure result (FAILED + ``proxy_failed``), shaped exactly
        like send_lead's own so a failed *fetch* still bans the proxy."""
        return self._sender._verdict(url, self._status.FAILED, detail, proxy_failed=True)

    def send(self, url: str, *, message: str | None = None,
             subject: str | None = None,
             captcha: dict[str, str] | None = None,
             identity: dict | None = None,
             capture: bool = False,
             page=None, proxy: str | None = None, hint: str | None = None) -> EngineResult:
        r = self._sender.send_lead(
            url, self._ensure_client(),
            identity=identity or self.identity, message=message, subject=subject,
            captcha=captcha,
            ua=self.ua, proxy=self.proxy if proxy is None else proxy,
            timeout=self.timeout,
            max_bytes=self.max_bytes, prescreen_first=self.prescreen_first,
            capture=capture, page=page, hint_path=hint,
        )
        code = _RESULT_CODE_BY_BIT_NAME.get(
            next((n for n in _RESULT_CODE_BY_BIT_NAME if getattr(self._status, n, None) == r.bit), ""),
            "failed_unknown")
        unconfirmed = bool(getattr(r, "unconfirmed", False))
        if unconfirmed:
            code = "unconfirmed"
        # TYPED SUB-REASON (task B): for a FAILURE the actionable class replaces the
        # coarse code (failed_unknown/field_not_found) so the send_log + leads row
        # carry a routable class (no_form/waf_403/endpoint_404/...). Success and
        # `unconfirmed` keep their own codes and stay out of the failure router.
        typed = getattr(r, "typed_reason", None)
        if typed is None and not r.sent and not unconfirmed:
            typed = self._sender.typed_reason_for(code, r.detail, r.http_status)
        if typed and not r.sent and not unconfirmed:
            code = typed
        return EngineResult(url=url, bit=r.bit, status_text=r.status_text, sent=r.sent,
                            detail=r.detail, http_status=r.http_status,
                            platform=r.platform, result_code=code,
                            proxy_failed=getattr(r, "proxy_failed", False),
                            verified=getattr(r, "verified", False),
                            unconfirmed=unconfirmed,
                            typed_reason=typed,
                            bucket=getattr(r, "bucket", None),
                            candidate=getattr(r, "candidate", None),
                            form_action=getattr(r, "form_action", None),
                            bytes_read=getattr(r, "bytes_read", 0))
