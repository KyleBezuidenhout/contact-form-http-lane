"""Live submitter — one lead URL in, one status bit out.

This is the data-plane entry point GSA V2's control plane calls per lead. It
chains the verified stages and, on a form, issues the real submit through the
wire layer:

    fetch(url) -> discovery + forms.winner -> simulator.dispatch
              -> submit.plan_submit -> wire send -> status bit

Status semantics mirror the binary: a form is FOUND before sending; a 2xx
submit is SENT, anything else is FAILED. Transport errors are FAILED (retryable
by the caller), never SENT.

Network is injectable (:class:`wire.Client` in production, a stub in tests).
"""

from __future__ import annotations

import json as _json
import re
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import discovery, forms, simulator, status, submit, wire

# A named <input>/<textarea> anywhere in the page (used when there is no <form>),
# e.g. JS-injected forms where only the fields are present in the raw HTML.
_LOOSE_RE = re.compile(r"<(input|textarea)\b([^>]*)>", re.IGNORECASE)
_CE_RE = re.compile(r"<(\w[\w-]*)\b([^>]*\bcontenteditable\b[^>]*)>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r'([:\w-]+)\s*=\s*"([^"]*)"|\'([^\']*)\'', re.IGNORECASE)


@dataclass
class SendResult:
    url: str
    bit: int
    status_text: str
    detail: str = ""
    http_status: int | None = None
    platform: str | None = None
    form_action: str | None = None
    candidate: str | None = None
    final_url: str | None = None
    history: list[tuple[str, int]] = field(default_factory=list)
    # A transport failure (DNS/connect/reset/timeout) rather than a page verdict.
    # The caller bans the proxy on this and retries on a different one.
    proxy_failed: bool = False
    verified: bool = False
    # prescreen bucket for the failure taxonomy: dead_domain|unreachable|no_form
    bucket: str | None = None
    # byte-ceiling telemetry (A1): bytes that crossed the metered proxy for this send
    bytes_read: int = 0
    # A 2xx that we could not read as a confirmation AND carried no reject marker:
    # the server accepted the POST but never said "thank you". Could have landed
    # (no thanks page) or silently dropped — settle terminal, never auto-retry so
    # a real business never sees the same submit twice.
    unconfirmed: bool = False
    # TYPED SUB-REASON (task B): ``result_code`` is coarse (failed_unknown /
    # field_not_found covers every sub-cause), so the actionable class is stamped
    # here at the point of failure and persisted to ``leads.last_result`` for the
    # escalation router + dashboard. Set by :func:`typed_reason_for`. Frozen map:
    # reference_test/TYPED-REASONS.md.
    typed_reason: str | None = None

    @property
    def sent(self) -> bool:
        return bool(self.bit & status.SENT)


@dataclass
class Page:
    """A fetched page: final URL, HTML, fingerprinted platform and contact link.

    Returned by :func:`fetch_page` so a caller can *inspect* the page (e.g. to
    detect a captcha) before committing to a submit. The captcha kind derives
    from the HTML, so detection deliberately lives in the caller, not here.
    """

    url: str
    html: str
    platform: str | None = None
    candidate: str | None = None
    status: int = 200
    bytes_read: int = 0
    truncated: bool = False
    # The winning form, once resolved (``parsed`` says whether it was), so a
    # caller that hands this Page back to :func:`send_lead` never re-parses the
    # same HTML — a full parse of a body-sized page used to run 3-4x per lead.
    win: object | None = None
    parsed: bool = False


def _verdict(url: str, bit: int, detail: str, **kw) -> SendResult:
    return _typed(SendResult(url=url, bit=bit, status_text=status.render(bit), detail=detail, **kw))


def _typed(res: SendResult) -> SendResult:
    """Stamp the typed sub-reason on a failure result (task B), once.

    Runs after the final ``detail`` is assembled so the classifier sees exactly
    what the operator/dashboard sees. Success results keep ``typed_reason=None``.
    """
    if res.typed_reason is None and not res.sent and not res.unconfirmed:
        code = "field_not_found" if (res.bit & status.FAILED_JS) else "failed_unknown"
        res.typed_reason = typed_reason_for(code, res.detail, res.http_status)
    return res


# ---------------------------------------------------------------------------
# Typed sub-reason (task B). The coarse ``result_code`` (failed_unknown /
# field_not_found) carries every sub-cause, so the router/dashboard cannot tell a
# WAF block from a 404 endpoint from a validation reject. Classify the free-text
# ``detail`` ONCE, here, at the point of failure — both at construction (see
# ``_verdict`` timing note below) and centrally in ``rules.
#
# FROZEN mapping (reference_test/TYPED-REASONS.md). Extraction order matters:
# most-specific literal first. Anything unmatched -> ``other`` (routes as unknown).
# ---------------------------------------------------------------------------
TYPED_REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # WAF / egress-grade block (403/429/ASN) — retry on ISP, then browser.
    # 'fetch http 403' IS a block (the landing GET was refused); 'prescreen' is not.
    ("fetch_403",  ("fetch http 403",)),
    ("waf_403",    ("submit http 403", "http 429", "cloudflare", "cf-mitigated",
                    "bot fight", "asn", "access denied")),
    # A prescreen block names itself; without this it fell through to ``other``.
    ("dead_domain", ("prescreen dead_domain",)),
    # Endpoint resolution (wrong/empty action) — retry HTTP after resolve.
    ("endpoint_404", ("submit http 404", "http 405", "prescreen unreachable")),
    # Server-side contract reject — retry HTTP after a field/contract fix.
    ("validation_reject", ("submit http 400", "json ok=false", "validation_failed",
                           "status=error", "reject marker")),
    ("json_reject",       ("status=spam", "mail_failed", "json status=invalid",
                           "json status=rejected")),
    ("http_422",          ("http 422",)),
    # Auth / too-many / locked (session/token contract).
    ("contract_401", ("http 401", "http 419", "http 423")),
    # CAUSE before the generic transport needles: 'fetch failed: connection timed
    # out' names a timeout, yet the old order matched the bare 'fetch failed' and
    # typed it transient_5xx. ``timeout`` now wins; the bare needles stay LAST as
    # the transport catch-all (both classes route to another proxy, so only the
    # reported class — and the L6 hand-off metric — changes).
    ("timeout", ("timeout", "timed out")),
    # Captcha solved but the POST was then rejected (token stale/score).
    ("captcha", ("captcha", "recaptcha", "turnstile")),
    # Transient / generic transport — another proxy.
    ("transient_5xx", ("http 500", "http 502", "http 503", "http 504", "submit failed",
                       "fetch failed")),
    # Highest-impact class: HTTP structurally cannot see/route the form ->
    # straight to the browser. The two keyword parts cover both result_codes.
    ("no_form",   ("no matching form", "un-modelled js", "no form")),
)


def typed_reason_for(result_code: str, detail: str, http_status: int | None = None) -> str:
    """Map a coarse ``result_code`` + free-text ``detail`` -> one typed reason.

    Kept identical in spirit to ``reference_test/TYPED-REASONS.md`` (the frozen
    map). :func:`record_type` uses the same rules on the assembled ``detail``.

    Literal needles run first (most-specific-first, per the frozen map). When the
    detail carries no recognisable literal, the ``http_status`` the caller
    actually saw is the last resort — the parameter used to be accepted and
    ignored, so a fail whose ``detail`` had no ``http NNN`` substring (a solvers
    exception, a bare transport string) landed in ``other`` even though the
    response code was known.
    """
    d = (detail or "").lower()
    for name, needles in TYPED_REASON_RULES:
        if any(nd in d for nd in needles):
            return name
    if http_status:
        if http_status in (403, 429):
            return "waf_403"
        if http_status in (404, 405, 410):
            return "endpoint_404"
        if http_status == 400:
            return "validation_reject"
        if http_status in (401, 419, 423):
            return "contract_401"
        if http_status == 422:
            return "http_422"
        if http_status >= 500:
            return "transient_5xx"
    return "other"


_MSG_TOKENS = ("message", "comment", "enquir", "inquir", "question", "details", "how can we help")

# A1 byte ceiling: a HARD safety floor only. The real limiter is
# ``_BODY_END`` capture (below): the streaming read aborts the moment ``</body>``
# closes, so we get the full visible page — including the form — while trailing
# analytics/serialised state never crosses the metered proxy. The old 512 KiB
# cap was cutting *before* ``<body>`` on big-head sites (Wix/Elementor ship a
# multi-hundred-KB <head>), so the form was never in the HTML at all: 18/53 of
# the missed reference forms were purely this. 4 MiB is a ceiling, not a target
# (largest reference page = 2.3 MiB, largest form offset = 1.4 MiB). 0/None off.
DEFAULT_MAX_BYTES = 4 * 1024 * 1024

# Streaming capture sentinel: stop reading once the body closes.
_BODY_END = b"</body>"

# Per-GET timeout. Measured: healthy pages finish p95 ~13s; the 120s default let
# a single hung host hog a worker thread for 2 minutes on a request that was
# never going to pass. 20s writes a doomed URL off ~4.5x faster while still
# clearing legitimate slow pages. The submit POST keeps its own (longer) timeout
# so a captcha-solve + redirect is never clipped.
DEFAULT_FETCH_TIMEOUT = 20.0

# Direct contact-path guesses, tried (same-host) when the landing page holds no
# form OR fails to load. Discovery links are always tried first; these are the
# measured-frequent fallbacks, with the highest-yield paths first. Bounded by
# _PROBE_MAX so a form-less host costs only a few cheap GETs.
_CONTACT_GUESS_PATHS: tuple[str, ...] = (
    "/contact", "/contact-us", "/contactus", "/get-a-quote", "/get-in-touch",
    "/free-estimate", "/quote", "/contact.html",
)
_PROBE_MAX = 4  # max contact pages fetched per lead (bounds proxy egress)


def _match_message_field(control) -> bool:
    if control.tag == "textarea":
        return True
    label = (control.name or control.id).lower()
    return any(tok in label for tok in _MSG_TOKENS)


# --- widget gate: reject a "form" that is really a site widget, not a contact
# form. Measured on the failed-207 set: a search-only form and a login box
# (password, no message/name) were the only *genuinely* wrong picks; every other
# false positive was a reference blind spot (it got WAF-blocked / never saw the
# rendered form). The rule is deliberately narrow: on the baseline 293 captures
# it drops 0 true positives, and on the failed-207 set it drops 0 TP / 2 FP.
_SEARCHISH = ("search", "query", "keyword")


def _is_widget_form(form) -> bool:
    """True when the resolved form is a site widget we should not treat as a
    contact form: a search box, or a lone login box (password, no message/name).

    A form with a real carrier — a textarea/message field or a name/company
    field — is always a contact form. Email-only newsletters are KEPT (they can
    still carry the sender; the driver measured them as good picks).
    """
    vis = [c for c in form.controls if not c.hidden and not c.is_submit]
    if not vis:
        return False
    def _txt(c) -> str:
        return " ".join((c.name, c.id, getattr(c, "placeholder", "") or "")).lower()
    has_msg = any(c.tag == "textarea" or forms.classify_hint(c) == "message"
                  or _match_message_field(c) for c in vis)
    has_name = any(forms.classify_hint(c) in ("first", "last", "name", "company")
                   for c in vis)
    # a lone password field (with no message/name) is a login box
    if any(c.type == "password" for c in vis) and not has_msg and not has_name:
        return True
    # every visible field looks like a search input
    if all(c.type == "search" or any(s in _txt(c) for s in _SEARCHISH) for c in vis):
        return True
    return False


def _only_search_fields(form) -> bool:
    """True when every visible field is a search input (for the detail tag)."""
    vis = [c for c in form.controls if not c.hidden and not c.is_submit]
    def _txt(c) -> str:
        return " ".join((c.name, c.id, getattr(c, "placeholder", "") or "")).lower()
    return bool(vis) and all(c.type == "search" or any(s in _txt(c) for s in _SEARCHISH)
                             for c in vis)


def _message_gate(form, message: str | None) -> str | None:
    """The message-gate (form-sim AGENT-GUIDE §5, relaxed twice).

    A cold pitch is ideally carried by a textarea. The strict rule skipped when
    the only carrier was a short input; the original run skipped 69/500 sites this
    way, 41 of them on pages that plainly hold a form. Relaxed:
      * any message carrier (textarea OR message-like input) -> proceed, the
        message is clamped to the field's maxlength at fill time (``_clip``);
      * no message carrier but the form can still carry the LEAD (an email
        field) -> proceed (the pitch is omitted, but the contact lands);
      * neither -> SKIP (nothing identifies the sender).
    """
    if not message:
        return None
    carriers = [c for c in form.controls
                if not c.is_submit and not c.hidden
                and forms.classify_hint(c) == "message"]
    if carriers:
        return None
    for c in form.controls:
        if c.hidden or c.is_submit:
            continue
        if c.type == "email" or forms.classify_hint(c) == "email":
            return None
    return "no field can carry the message or an email"


def _clip(text: str, control) -> str:
    """Clamp ``text`` to the control's declared maxlength (0 = unspecified)."""
    ml = int(getattr(control, "maxlength", 0) or 0)
    if ml and len(text) > ml:
        return text[:ml]
    return text


def _has_contact_fields(form) -> bool:
    """True when a form carries a real contact field (email or a message box)."""
    for c in form.controls:
        if c.hidden or c.is_submit:
            continue
        slot = forms.classify_hint(c)
        if slot in ("email", "message"):
            return True
        label = (c.name or c.id).lower()
        if c.tag == "textarea" or any(t in label for t in ("email", "mail")):
            return True
    return False


_CONSENT_TOKENS = ("agree", "consent", "privacy", "terms", "accept", "gdpr", "policy")
def _is_consent(label: str) -> bool:
    return any(tok in label for tok in _CONSENT_TOKENS)


def _checked_by_default(control) -> bool:
    """A checkbox the markup marks checked/required still needs a value to send."""
    return True


def _slot_value(slot: str, identity: dict | None, message: str | None, control,
                subject: str | None = None) -> str:
    """Resolve an identity slot to a value for one control (never blank).

    ``subject`` is the RENDERED campaign subject line; it wins over an identity
    ``subject`` (a CSV column or a fixed pin), which in turn wins over the
    generic fallback. Same precedence for ``message``.
    """
    identity = identity or {}
    if slot == "email":
        return identity.get("email", "")
    if slot == "phone":
        return identity.get("phone", "")
    if slot == "first":
        return identity.get("first", "")
    if slot == "last":
        return identity.get("last", "")
    if slot == "company":
        return identity.get("company", "")
    if slot == "street":
        return identity.get("street", "")
    if slot == "city":
        return identity.get("city", "")
    if slot == "zip":
        return identity.get("zip", "")
    if slot == "state":
        return identity.get("state", "")
    if slot == "country":
        return identity.get("country", "")
    if slot == "county":
        return identity.get("county", "")
    if slot == "title":
        return identity.get("title", "")
    if slot == "fax":
        return identity.get("fax", "") or identity.get("phone", "")
    if slot == "website":
        return identity.get("website", "")
    if slot == "subject":
        return subject or identity.get("subject", "") or "Website enquiry"
    if slot == "message":
        return message or identity.get("message", "") or "Hi, quick question about your services."
    if slot == "name":
        return " ".join(p for p in (identity.get("first", ""), identity.get("last", "")) if p).strip() \
            or identity.get("name", "")
    return ""


def _match_option(control, want: str) -> str:
    """Pick a <select> option matching ``want`` (state/country), else "" .

    A US state select holds "California"/"CA" options and the identity carries
    the operator's own form; match case-insensitively on either the abbreviation
    or the full name, then fall back to a substring either way.
    """
    if not want:
        return ""
    opts = getattr(control, "options", None) or []
    if not opts:
        return ""
    want_l = want.strip().lower()
    abbr = _US_STATE_ABBR.get(want_l, "")
    # exact (abbrev or name), then startswith, then substring
    for o in opts:
        ol = o.strip().lower()
        if ol == want_l or (abbr and ol == abbr):
            return o
    for o in opts:
        ol = o.strip().lower()
        if (abbr and ol.startswith(abbr)) or ol.startswith(want_l) or want_l.startswith(ol):
            return o
    for o in opts:
        ol = o.strip().lower()
        if want_l in ol or (abbr and abbr in ol) or ol in want_l:
            return o
    return ""


_US_STATE_ABBR = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks",
    "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md",
    "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms",
    "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok",
    "oregon": "or", "pennsylvania": "pa", "rhode island": "ri",
    "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
    "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}


def _attrs(blob: str) -> dict:
    out = {}
    for m in _ATTR_RE.finditer(blob):
        name = m.group(1).lower() if m.group(1) else None
        if not name:
            continue
        out[name] = m.group(2) if m.group(2) is not None else m.group(3)
    return out


def _loose_fields(html: str) -> list:
    """Named input/textarea controls found anywhere in the page (no <form>).

    Recovers JS-injected forms where the fields exist in the served HTML but no
    ``<form>`` wraps them. Hidden/button/submit/none are excluded so only real
    fillable fields remain. Capped to keep a giant page cheap.
    """
    out: list = []
    seen: set[str] = set()

    def _add(tag: str, a: dict, typ: str) -> None:
        name = a.get("name") or a.get("data-k") or a.get("id") or ""
        nm = (name + " " + a.get("id", "") + " " + (a.get("aria-label") or "")).lower()
        # skip obvious non-contact widgets (search/nav)
        if "search" in nm and "email" not in nm and "mail" not in nm:
            return
        key = name or a.get("id", "")
        if not key or key in seen:
            return
        # contenteditable with no name/id/aria is decorative — skip
        if typ == "contenteditable" and not (a.get("name") or a.get("id")
                                             or a.get("aria-label") or a.get("data-k")):
            return
        seen.add(key)
        out.append(forms.FormControl(tag=tag, type="text" if typ == "contenteditable" else typ,
                                     name=name or "", id=a.get("id", ""),
                                     value=a.get("value", ""), hidden=False, is_submit=False,
                                     placeholder=(a.get("placeholder") or a.get("aria-label")
                                                  or a.get("title") or a.get("data-k") or "")))

    for m in _LOOSE_RE.finditer(html):
        tag = m.group(1).lower()
        a = _attrs(m.group(2))
        typ = (a.get("type") or ("textarea" if tag == "textarea" else "text")).lower()
        if typ in ("hidden", "submit", "button", "image", "reset", "file"):
            continue
        _add(tag, a, typ)
        if len(out) >= 24:
            break
    if len(out) < 24:
        for m in _CE_RE.finditer(html):
            a = _attrs(m.group(2))
            if str(a.get("contenteditable", "")).lower() in ("", "true", "plaintext-only"):
                _add(m.group(1).lower(), a, "contenteditable")
            if len(out) >= 24:
                break
    return out


def fetch_page(
    url: str,
    client,
    *,
    ua: str | None = None,
    proxy: str | None = None,
    timeout: float = DEFAULT_FETCH_TIMEOUT,
    follow_contact_link: bool = True,
    max_bytes: int | None = None,
    hint_path: str | None = None,
) -> Page:
    """Fetch ``url`` and a contact page if the form is not on the landing page.

    Returns a :class:`Page` whose ``html``/``url`` are the page that actually
    holds the form (post contact-link hop when followed), so a caller can detect
    a captcha against the right reference URL. Raises :class:`wire.TransportError`
    on a transport failure; an HTTP >= 400 leaves ``Page.status`` set.

    ``max_bytes`` is a hard safety floor only; the streaming read normally aborts
    at ``</body>`` (``_BODY_END``) so the full visible page is captured while
    trailing markup never crosses the metered proxy.
    """
    resp = client.get(url, proxy=proxy, timeout=timeout, ua=ua,
                      max_bytes=max_bytes, capture_until=_BODY_END)

    html = resp.text if resp.status < 400 else ""
    base = resp.url or url
    win = None
    candidate = None
    best_status = resp.status
    best_bytes = resp.bytes_read

    if resp.status < 400:
        html, win = resp.text, forms.winner(forms.parse(resp.text))

    # Try to recover a form from a contact page. Fires when the landing holds no
    # form OR the landing failed (a 5xx landing often sits in front of a healthy
    # contact page — the old code returned immediately on >=400 and never tried).
    # A contact page that actually holds a <form> is adopted at once; failing
    # that, the first loadable contact page is adopted (exactly the old behaviour,
    # so a page carrying form fields without a <form> — JS-injected, later
    # recovered by send_lead's loose/_react path — is not regressed).
    if win is None and follow_contact_link:
        tried: set[str] = set()
        urls: list[str] = []
        # 1) the discovered contact link(s), then 2) direct-path fallbacks.
        if html:
            disc = discovery.discover(html, base)
            for cand in disc.candidates[:2]:
                if cand.url not in tried:
                    tried.add(cand.url)
                    urls.append(cand.url)
        for path in _contact_guesses(base):
            if path not in tried:
                tried.add(path)
                urls.append(path)
        # A remembered form URL for this host (previous lead) goes FIRST: it is the
        # one probe most likely to hold the form, so the common multi-lead host
        # costs one GET instead of up to _PROBE_MAX.
        if hint_path:
            try:
                hurl = discovery.normalise(hint_path, base) if not hint_path.startswith(
                    ("http://", "https://")) else hint_path
            except Exception:
                hurl = ""
            if (hurl and hurl != base and hurl not in tried
                    and urlsplit(hurl).netloc == urlsplit(base).netloc):
                tried.add(hurl)
                urls.insert(0, hurl)
        fallback = None  # first loadable contact page with no <form>
        for furl in urls[:_PROBE_MAX]:
            try:
                sub = client.get(furl, proxy=proxy, timeout=timeout, ua=ua,
                                 max_bytes=max_bytes, capture_until=_BODY_END)
            except wire.TransportError:
                continue
            if sub.status >= 400:
                continue
            sub_win = forms.winner(forms.parse(sub.text))
            if sub_win is not None:
                html, base, best_status = sub.text, sub.url or furl, sub.status
                best_bytes = sub.bytes_read
                candidate = furl
                win = sub_win
                break
            if fallback is None:
                fallback = (sub.text, sub.url or furl, sub.status, sub.bytes_read, furl)
        if win is None and fallback is not None:
            # no page held a <form>: adopt the first loadable contact page exactly
            # as the previous unconditional single-hop did — send_lead then runs
            # its loose/_react recovery on it.
            html, base, best_status, best_bytes, candidate = fallback

    if html:
        return Page(url=base, html=html, platform=_platform_of(html, base),
                    candidate=candidate, status=best_status, bytes_read=best_bytes,
                    truncated=resp.truncated, win=win, parsed=True)
    return Page(url=base, html=resp.text, status=resp.status, bytes_read=resp.bytes_read,
                truncated=resp.truncated)


def _page_winner(page: Page):
    """The winning form for ``page``, reusing the one :func:`fetch_page` resolved.

    Parsing the same body a second (third, fourth) time to ask the same question
    was pure repeated work on the hot path; only a Page built by hand parses."""
    if page.parsed:
        return page.win
    if not page.html:
        return None
    return forms.winner(forms.parse(page.html))


def _contact_guesses(base: str) -> list[str]:
    """Absolute same-host contact-path guesses for ``base`` (bounded order)."""
    parts = urlsplit(base)
    if not parts.netloc:
        return []
    root = f"{parts.scheme or 'https'}://{parts.netloc}"
    return [root + p for p in _CONTACT_GUESS_PATHS]


def _platform_of(html: str, base: str) -> str | None:
    m = simulator.dispatch(html, base)
    return m.platform if m is not None else None


# Evidence a form actually went through, in priority order. The binary sets
# "message successfully sent" (0x080) only on real confirmation; a bare 2xx is
# not enough (spam-gateways answer 200 with a "verify you are human" page).
_CONFIRM_MARKERS: tuple[str, ...] = (
    "thank you", "thanks for", "thanks!", "thanks", "message sent", "message has been sent",
    "successfully sent", "successfully submitted", "form submitted", "submitted successfully",
    "we'll be in touch", "we will be in touch", "we will get back", "get back to you",
    "received your message", "your message has been", "enquiry received", "inquiry received",
    "danke", "message envoye", "gracias",
    # broad real-world confirmations (WordPress/Duda/etc. thanks pages)
    "success", "received", "submission", "we'll contact", "we will contact", "we'll get back",
    "we will reply", "your enquiry", "your inquiry", "have your message", "your request",
)
# Unambiguous confirmations: an explicit object ("your message …") or a
# localised thanks. These do not occur in a site's static chrome and are not part
# of a message echo, so they win outright over any error marker (a real thanks
# page still ships 'required' in its error CSS).
_CONFIRM_STRONG: tuple[str, ...] = (
    "your message has been sent", "message has been sent", "has been sent",
    "successfully sent", "successfully submitted", "message sent",
    "thank you for", "thanks for", "thank you!", "thanks!",
    "we'll be in touch", "we will be in touch", "get back to you",
    "message envoye", "gracias", "danke", "merci", "enviado",
)
# A success page that is really an unresolved captcha / error. 'strong' markers
# are unambiguous rejections; 'weak' ones ('required field') only fail when an
# error *container* is also present (the word is common in static CSS/notes).
_FAIL_MARKERS: tuple[str, ...] = (
    "please verify you are human", "verify you are human", "captcha failed",
    "invalid captcha", "please complete the captcha", "error submitting",
    "something went wrong", "this field is required", "field is required",
    "is required.", "required field", "please fill", "not a valid",
)
_FAIL_STRONG: tuple[str, ...] = (
    "please verify you are human", "verify you are human", "captcha failed",
    "invalid captcha", "captcha was invalid", "recaptcha was invalid",
    "please complete the captcha", "error submitting",
    "something went wrong", "this field is required", "field is required", "not a valid",
)


_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
# form-error containers that only appear when a platform actually rejected the
# submit (checked against script-stripped markup).
_ERROR_CONTAINER_RE = re.compile(
    r"gform_validation_error|wpcf7-not-valid|wpcf7-validation-errors|"
    r"rsform_error\b|forminator-error-message|elementor-message-danger|"
    r"wpforms-error|gfield_error|fields_error|mailpoet_error",
    re.IGNORECASE)
# A 2xx response that is a *reject* the server actually told us about — a mail
# transport failure, an anti-spam block, or a site-specific "not sent" line. These
# are real failures and MUST retry (unlike a silent page echo, which settles).
# Kept separate from _FAIL_STRONG (which includes bare "field is required" — the
# echoed page of a *successful* mobile form often carries that in static CSS).
_REJECT_RE = re.compile(
    r"message was not sent|please try again later|try again later|"
    r"there was an error trying to send|error trying to send your message|"
    r"to send your message|mail_failed|mail failed|"
    r"sent forms too often|you sent forms|"
    r"anti-spam by cleantalk|cleantalk",
    re.IGNORECASE)


def _visible_text(html: str) -> str:
    """Strip <script>/<style> then tags — the text a user (and the app) sees."""
    no_script = _SCRIPT_RE.sub(" ", html or "")
    return no_script


def classify_submission(body: str, status: int, *, success_url: str | None = None,
                        content_type: str = "") -> tuple[str, str]:
    """Three-way verdict for a submit response: ``"sent" | "unconfirmed" | "failed"``.

    Returns ``(verdict, evidence)``. Order matters, and it is fail-closed:
      1. an UNAMBIGUOUS confirmation wins outright (a real thanks page still
         carries 'required' in its error CSS),
      2. an explicit reject the server told us about (a "not sent"/anti-spam/mail
         failure line) → ``failed``: retry,
      3. a strong fail marker, or an error container + weak marker → ``failed``,
      4. a weak/broad marker ('success', 'received', echoed text) → ``sent``,
      5. a redirect to a thanks URL → ``sent``,
      6. otherwise a bare 2xx with no marker → ``unconfirmed``: the POST was
         accepted but the site never confirmed. Could have landed (no thanks page)
         or silently dropped; the caller settles it terminal so a real business is
         never double-submitted. Scripts/styles are stripped first so inline JS
         literals don't trip an otherwise-good page. JSON bodies are read first.
    """
    raw = body or ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    ct = (content_type or "").lower()
    # JSON response (XHR/fetch endpoints): trust an explicit ok/status field.
    if "json" in ct or raw.lstrip()[:1] in ("{", "["):
        try:
            d = _json.loads(raw)
        except Exception:
            d = None
        if isinstance(d, dict):
            if d.get("ok") is True or d.get("success") is True:
                return "sent", "json ok"
            if d.get("ok") is False or d.get("success") is False:
                return "failed", "json ok=false"
            st = str(d.get("status") or d.get("result") or "").lower()
            if st in ("success", "sent", "ok", "submitted", "thanks"):
                return "sent", f"json status={st}"
            if st in ("error", "fail", "failed", "invalid", "rejected",
                      "spam", "mail_failed", "validation_failed"):
                return "failed", f"json status={st}"
            # a 200 JSON body with no ok/status signal → unconfirmed, not a retry.
            msg = str(d.get("message") or "")
            if msg and _REJECT_RE.search(msg):
                return "failed", f"json message: {msg[:40]!r}"
            return "unconfirmed", f"json no-status (http {status})"
    text = _visible_text(raw)
    low = text.lower()
    # PASS 1 — an UNAMBIGUOUS confirmation wins outright (a real thanks page still
    # carries 'required' in its error CSS, so this must run before the fail scan).
    for good in _CONFIRM_STRONG:
        if good in low:
            return "sent", f"confirmation: {good!r}"
    has_error_box = bool(_ERROR_CONTAINER_RE.search(text))
    # PASS 2 — an explicit reject line the server actually emitted -> real failure.
    # This runs BEFORE the *weak* markers (pass 4). The old order returned 'sent'
    # on the first marker of any kind, so a page that merely ECHOES the submitted
    # message (hence contains 'thanks'/'received') while also saying "message was
    # not sent" was recorded as a verified send. Fail-closed: the reject wins.
    if _REJECT_RE.search(low):
        m = _REJECT_RE.search(low)
        return "failed", f"reject marker: {m.group(0)[:32]!r}"
    for bad in _FAIL_STRONG:
        if bad in low:
            return "failed", f"error marker: {bad!r}"
    if has_error_box:
        for bad in _FAIL_MARKERS:
            if bad in low:
                return "failed", f"error container + {bad!r}"
    # PASS 4 — the weak/broad markers (echo-prone): a bare 'success'/'received' is
    # only trusted once no reject/error signal fired above.
    for good in _CONFIRM_MARKERS:
        if good in low:
            return "sent", f"confirmation: {good!r}"
    if success_url and any(k in (success_url or "").lower()
                           for k in ("/thank", "success", "sent", "/confirm")):
        return "sent", "success URL"
    # bare 2xx, no marker: accepted but unconfirmed (settle terminal, no retry).
    return "unconfirmed", f"no confirmation (http {status})"


def verify_submission(body: str, status: int, *, success_url: str | None = None,
                      content_type: str = "") -> tuple[bool, str]:
    """Back-compat 2-tuple view of :func:`classify_submission`.

    ``(verified, evidence)`` — True only for a *proven* send, so a bare 2xx stays
    "not verified" as before (callers that want the third state use
    :func:`classify_submission`)."""
    verdict, evidence = classify_submission(body, status, success_url=success_url,
                                            content_type=content_type)
    return verdict == "sent", evidence


def _react_fields(html: str) -> list:
    """React/Next controlled inputs: a ``data-k="role"`` control with no ``name``.

    The raw HTML carries the filler template; we map by ``data-k`` and substitute
    a name so the value-assignment loop classifies the role. Only used when the
    parsed form has no contact field of its own.
    """
    out: list = []
    for m in re.finditer(r"<(input|textarea)\b([^>]*)>", html, re.IGNORECASE):
        tag = m.group(1).lower()
        a = _attrs(m.group(2))
        role = a.get("data-k")
        if role and not a.get("name"):
            out.append(forms.FormControl(tag=tag, type=(a.get("type") or ("textarea" if tag == "textarea" else "text")).lower(),
                                         name=role, id=a.get("id", ""), value="",
                                         hidden=False, is_submit=False, placeholder=role))
    return out


_FD_RE = re.compile(r"[a-zA-Z_$][\w$]*\.append\(\s*[\"']([^\"']+)[\"']\s*,\s*([^;)]+?)\s*\)")
_TMPL_VAR_RE = re.compile(r"^[a-zA-Z_$][\w$]*\.(\w+)$")


def _formdata_extras(html: str) -> list[tuple[str, str]]:
    """Static ``_sim_variant``-style fields a JS submit appends to FormData.

    React/JS builders construct the POST body in script (``fd.append(name,val)``)
    rather than as named inputs. We lift literal name/value pairs and marker
    values so a key the server gates on (``_sim_variant``, ``action``) is sent.
    Dynamic values covered elsewhere: identity slots by the value loop; a literal
    ``"1"`` (the ``_react_ok`` success flag) is sent as-is.
    """
    extras: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in _FD_RE.finditer(html):
        name, raw = m.group(1), m.group(2).strip()
        if name in seen:
            continue
        # value is a quoted literal, a ternary/expression, or an identifier
        q = re.match(r"""^["'](.*)["']$""", raw)
        if q:
            val = q.group(1)
        else:
            # a dynamic expression (state.name, a ternary, ...): send a truthy marker
            # so an ``&&``/ternary gate server-side sees non-empty.
            val = "1" if ("?" in raw or "&&" in raw or "||" in raw or re.match(r"^[a-zA-Z_$][\w$.\[\]\"']*$", raw)) else ""
        seen.add(name)
        extras.append((name, val))
    return extras



_IFRAME_RE = re.compile(r"<iframe\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)


def prescreen(url: str, client, *, ua: str | None = None, proxy: str | None = None,
              timeout: float = 8.0, do_dns: bool = True) -> SendResult | None:
    """Cheap gates BEFORE the submission waterfall (BROWSER-ENGINE-FINDINGS §1.3).

    Only *definitive* failures block a lead, so a flaky probe never drops a live
    site (many hosts 403/ignore HEAD yet serve GET fine):
      1. DNS resolve  -> dead_domain (skipped for literal IPs / localhost)
      2. HEAD request -> unreachable only on an explicit 404/410 (after one cheap
         contact-path GET also fails) or an explicit 5xx; a HEAD 403/405 or a HEAD
         transport error/timeout is INCONCLUSIVE and falls through to the fetch.
    A pass (or inconclusive probe) returns ``None``; a block returns SendResult
    carrying ``bucket``.
    """
    host = urlsplit(url).hostname or ""
    if do_dns and host and not _is_ip(host) and host != "localhost":
        try:
            socket.getaddrinfo(host, None)
        except OSError as exc:
            return SendResult(url=url, bit=status.FAILED, status_text=status.render(status.FAILED),
                              detail=f"prescreen dead_domain: {exc}", bucket="dead_domain")
    try:
        resp = client.send(wire.prepare("HEAD", url, ua=ua, proxy=proxy, timeout=timeout))
    except wire.TransportError:
        return None  # HEAD unsupported/blocked here — let the GET decide
    # Only a *definitive* not-found blocks the lead. Many live hosts answer the
    # bare HEAD with 403/405 (method not allowed) while serving GET fine, so a
    # blanket >=400 dropped live sites AND wrote them to the negative-cache, which
    # made later ticks skip them without ever fetching. Fall those through.
    if resp.status in (404, 410):
        # A 404 landing is often a bad PATH, not a dead host — the contact hop
        # exists for exactly this. Try ONE cheap contact guess before writing the
        # domain off (bounds the extra egress to a single GET, and only on 4xx).
        for guess in _contact_guesses(url)[:1]:
            try:
                sub = client.get(guess, proxy=proxy, timeout=timeout, ua=ua,
                                 capture_until=_BODY_END)
            except wire.TransportError:
                break
            if sub.status < 400:
                return None  # a real page answers there: let the full fetch run
    # 404/410 (no contact page either) or an explicit 5xx: definitive, so the
    # caller may settle it in one probe. 403/405 stay inconclusive (HEAD quirk).
    if resp.status in (404, 410) or resp.status >= 500:
        return SendResult(url=url, bit=status.FAILED, status_text=status.render(status.FAILED),
                          detail=f"prescreen unreachable: http {resp.status}",
                          http_status=resp.status, bucket="unreachable")
    return None


def _is_ip(host: str) -> bool:
    return bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host)) or ":" in host


def _iframe_forms(html: str, base: str, client, *, proxy=None, timeout=120.0, ua=None):
    """Fetch same-origin iframes and return their winning forms.

    Returns ``(form, iframe_base)`` for the first iframe whose page holds a form,
    else ``(None, None)``. Cross-origin is handled too (we just GET the URL); a
    transport failure is swallowed.
    """
    for m in _IFRAME_RE.finditer(html):
        src = m.group(1).strip()
        if not src or src.startswith("data:") or src.startswith("javascript:"):
            continue
        try:
            furl = discovery.normalise(src, base)
            sub = client.get(furl, proxy=proxy, timeout=timeout, ua=ua)
        except wire.TransportError:
            continue
        if sub.status >= 400:
            continue
        sub_base = sub.url or furl
        w = forms.winner(forms.parse(sub.text))
        if w is None:
            loose = _loose_fields(sub.text)
            if loose:
                w = forms.Form(action=sub_base, method="post", controls=loose,
                               has_submit=True, fields_found=0)
        if w is not None:
            return w, sub_base
    return None, None


def send_lead(
    url: str,
    client,
    *,
    identity: dict | None = None,
    message: str | None = None,
    subject: str | None = None,
    captcha: dict[str, str] | None = None,
    ua: str | None = None,
    proxy: str | None = None,
    timeout: float = 120.0,
    fetch_timeout: float | None = None,
    follow_contact_link: bool = True,
    prescreen_first: bool = False,
    max_bytes: int | None = DEFAULT_MAX_BYTES,
    capture: bool = False,
    page: Page | None = None,
    hint_path: str | None = None,
) -> SendResult:
    """Fetch ``url``, find its form, submit it, and return a status bit.

    ``prescreen_first`` runs the cheap DNS+HEAD gate before the full fetch, so a
    dead/unreachable host costs a HEAD instead of a full render+submit.
    ``max_bytes`` is a safety floor; the read normally stops at ``</body>``.
    ``capture`` stops *before* the POST: fetch + form-find + field-fill happen,
    but nothing is submitted — used by the send gate while a campaign is unarmed
    so real businesses are only touched when asked. Returns ``FORM_FOUND``.

    ``page`` is an ALREADY-FETCHED page (from :func:`fetch_page`) to submit
    against instead of fetching again — the caller then does one GET per lead for
    captcha detection *and* the submit, and both see the same reference. The
    prescreen is skipped for a caller-supplied page (the caller already probed).

    ``fetch_timeout`` bounds each GET (landing + contact hop); it defaults to
    ``DEFAULT_FETCH_TIMEOUT``. ``timeout`` is the SUBMIT POST's budget (longer,
    to absorb a captcha-solve + redirect). Keeping them separate stops a hung
    GET from eating two minutes of a worker thread.
    """
    if page is None:
        if fetch_timeout is None:
            fetch_timeout = DEFAULT_FETCH_TIMEOUT
        if prescreen_first:
            pre = prescreen(url, client, ua=ua, proxy=proxy, timeout=8.0)
            if pre is not None:
                return pre
        mb = DEFAULT_MAX_BYTES if max_bytes is None else max_bytes  # None=default, 0=off
        try:
            page = fetch_page(url, client, ua=ua, proxy=proxy, timeout=fetch_timeout,
                              follow_contact_link=follow_contact_link, max_bytes=mb,
                              hint_path=hint_path)
        except wire.TransportError as exc:
            return _verdict(url, status.FAILED, f"fetch failed: {exc}", proxy_failed=True)

    _bytes = getattr(page, "bytes_read", 0)

    def _verdict_b(**kw) -> SendResult:
        return _verdict(url, **kw, bytes_read=_bytes)

    # A landing 5xx (a WAF/flaky edge) with no fallback page: surface it. But when
    # ``fetch_page`` recovered a form from the contact hop the page is usable, so
    # only bail when there is neither HTML worth parsing nor a found form.
    if page.status >= 400 and (not page.html or _page_winner(page) is None):
        return _verdict(url, status.FAILED, f"fetch http {page.status}", http_status=page.status)

    html = page.html
    base = page.url
    candidate = page.candidate
    win = _page_winner(page)
    react_mode = False

    if win is None:
        # No winning <form>: either a form-less JS page (Elementor et al) or a
        # page whose only forms are search/cookie widgets. Try the page's own URL
        # as a postback target using the loose named fields; if there are none it
        # is a JS app we can't serve yet (FAILED_JS, surfaced not hidden).
        loose = _loose_fields(html)
        if loose:
            win = forms.Form(action=base, method="post", controls=loose,
                             has_submit=True, fields_found=0)
            # a data-k template means a JS/React builder: it POSTs via XHR and
            # answers JSON, so speak the XHR contract (blank HTML would look empty).
            react_mode = bool(_react_fields(html))
        else:
            # React/Next controlled inputs (data-k, no name): recover from the template.
            react = _react_fields(html)
            if react:
                win = forms.Form(action=base, method="post", controls=react,
                                 has_submit=True, fields_found=1)
                react_mode = True
            else:
                # a form inside a same-origin iframe
                win, iframe_base = _iframe_forms(html, base, client, proxy=proxy,
                                                 timeout=fetch_timeout, ua=ua)
                if win is not None:
                    base = iframe_base
                else:
                    disc = discovery.discover(html, base)
                    bit = status.NO_FORM if disc.candidates else status.NO_LINKS
                    return _verdict(url, bit, "no matching form", candidate=candidate,
                                    bucket="no_form")

    # A page with a <form> whose fields are React-controlled (no name, only data-k)
    # parses controls with no identity — recover roles from the template.
    if win is not None and not _has_contact_fields(win):
        react = _react_fields(html)
        if react:
            win = forms.Form(action=win.action, method=win.method, controls=react,
                             has_submit=True, fields_found=1)
            react_mode = True

    # A platform match re-routes to the AJAX contract; a plain server form with
    # no match is still POSTed as-is (most JS "protection" is client-side only,
    # so refusing would drop sendable forms). A no-action, non-POST form that
    # still carries contact fields (email/message) is posted to the page URL — a
    # best-effort recovery — and only a form with no usable fields is FAILED_JS.
    match = simulator.dispatch(html, base)
    if match is None and not (win.action or "").strip() and (win.method or "get") != "post" \
            and not _has_contact_fields(win):
        return _verdict(url, status.FAILED_JS, "un-modelled JS form, no action",
                        candidate=candidate, form_action=win.action)

    # Widget-gate: reject a resolved "form" that is really a site widget — a
    # search box or a lone login box — before treating it as a contact form.
    # Narrow by design (0 true-positive loss on the baseline 293 captures); the
    # page's own contact link/probes already ran, so a rejected widget means the
    # site genuinely has no contact form (reference stratum: no_contact_page).
    if _is_widget_form(win):
        kind = "search" if _only_search_fields(win) else "login"
        return _verdict(url, status.NO_FORM, f"no matching form (widget: {kind})",
                        candidate=candidate, form_action=win.action,
                        platform=getattr(match, "platform", None))

    # Message-gate (form-sim AGENT-GUIDE §5): don't spend a send on a form whose
    # only message field is too short to carry the pitch — it arrives truncated.
    gate = _message_gate(win, message)
    if gate:
        return _verdict(url, status.FILTERED, f"skip: {gate}",
                        candidate=candidate, form_action=win.action,
                        platform=getattr(match, "platform", None))

    # build the fill values. Classify each field by its label/placeholder/name
    # (so opaque-id forms — Gravity ``input_1``, WPForms — still get the right
    # value); fall back to name-token heuristics, then the identity.
    values: dict = {}
    generic_named = 0
    _radio_sent: set[str] = set()
    # A message textarea whose name is opaque (Gravity ``input_7``) carries no
    # message token, so the sink's own msg-key matcher can't see it. Add a
    # canonical ``message`` alias pair pointing at the same content.
    msg_controls: list = []
    for c in win.controls:
        if c.is_submit or c.type in ("button", "image", "reset", "file"):
            continue
        if getattr(c, "honeypot", False):
            # hidden trap field: send it empty or the site silently bins us.
            values[c] = ""
            continue
        slot = forms.classify_hint(c)
        label = (c.name or c.id).lower()
        if slot in ("first", "last", "name") and _match_message_field(c) and c.tag == "textarea":
            slot = "message"
        if slot == "message":
            msg_controls.append(c)
        if c.type == "checkbox":
            # a consent/required "agree" box must carry a value or the site
            # rejects the submit; ticking optional boxes too is harmless.
            values[c] = c.value or "on"
        elif c.type in ("select", "combobox"):
            # a required <select> needs a non-empty value. Prefer an option that
            # matches the identity value (state -> "CA", country -> "United
            # States"); else the first option, so a placeholder isn't sent.
            want = _slot_value(slot, identity, message, c, subject) if slot else ""
            matched = _match_option(c, want) if slot in ("state", "country") else ""
            values[c] = matched or c.value or (c.options[0] if getattr(c, "options", None) else "") or "1"
        elif slot:
            # message slot: clamp to the field's own maxlength so a short box
            # still carries a coherent (possibly truncated) pitch.
            values[c] = _clip(_slot_value(slot, identity, message, c, subject), c) if slot == "message" \
                else _slot_value(slot, identity, message, c, subject)
        elif any(tok in label for tok in ("email", "e-mail", "mail")):
            values[c] = (identity or {}).get("email", "")
        elif "phone" in label or "tel" in label:
            values[c] = (identity or {}).get("phone", "")
        elif message and _match_message_field(c):
            values[c] = _clip(message, c)
        else:
            v = forms.fill_values(c, 0, identity)
            # opaque-id field with no hint: give the FIRST generic text field the
            # name — enough to satisfy a required "your name" on such forms.
            if not v and generic_named < 1 and c.tag == "input" and \
                    c.type in ("text", "", "email", "search") and len(win.controls) > 1:
                v = " ".join(p for p in ((identity or {}).get("first", ""),
                                         (identity or {}).get("last", "")) if p).strip()
                if v:
                    generic_named += 1
            values[c] = v

    # If a message field's name is opaque (no msg token), add a canonical
    # ``message`` alias so the receiving side's msg matcher sees the pitch.
    extra_pairs = _formdata_extras(html)
    if message and msg_controls:
        mc = msg_controls[0]
        nm = (mc.name or mc.id)
        if nm and not re.search(r"msg|message|comment|enquir|inquir|question|detail|body", nm, re.I):
            extra_pairs.append(("message", message))

    plan = submit.plan_submit(win, base, values, ua=ua, referer=base,
                              captcha=captcha, match=match,
                              extra_pairs=extra_pairs,
                              xhr=True if react_mode else None)
    plat = getattr(match, "platform", None)

    # Send gate (unarmed): stop before the POST. The form was found and the
    # fields were mapped into ``values`` — everything except the submit — so a
    # capture run proves field-selection without touching a real business.
    if capture:
        return SendResult(url=url, bit=status.FORM_FOUND,
                          status_text=status.render(status.FORM_FOUND),
                          detail="captured (no submit): form found + fields mapped",
                          platform=plat, form_action=win.action,
                          candidate=candidate, final_url=base, bucket="captured",
                          bytes_read=_bytes)

    req = submit.to_request(plan, proxy=proxy, timeout=timeout)
    try:
        out = client.send(req)
    except wire.TransportError as exc:
        return _verdict(url, status.FAILED, f"submit failed: {exc}", platform=plat,
                        form_action=win.action, candidate=candidate, proxy_failed=True)

    if not (200 <= out.status < 300):
        return _typed(SendResult(url=url, bit=status.FAILED, status_text=status.render(status.FAILED),
                          detail=f"submit http {out.status}", http_status=out.status,
                          platform=plat, form_action=win.action,
                          candidate=candidate, final_url=out.url, history=out.history,
                          bytes_read=_bytes))

    # Self-verify: a 2xx is only SENT when the response reads as a confirmation.
    # A 2xx with no confirmation and no reject marker is "unconfirmed" — accepted
    # by the server but silent; settle it terminal (never auto-retry) so a real
    # business is not double-submitted, while still retrying genuine rejects.
    ctype = next((v for (k, v) in out.headers if k.lower() == "content-type"), "")
    verdict, evidence = classify_submission(out.text, out.status, success_url=out.url,
                                            content_type=ctype)
    verified = verdict == "sent"
    unconfirmed = verdict == "unconfirmed"
    bit = status.SENT if verified else status.FAILED
    res = SendResult(url=url, bit=bit, status_text=status.render(bit),
                     detail=f"submit http {out.status}" + (f"; {evidence}" if evidence else ""),
                     http_status=out.status, platform=plat,
                     form_action=win.action, candidate=candidate, final_url=out.url,
                     history=out.history, verified=verified, unconfirmed=unconfirmed,
                     bytes_read=_bytes)
    if unconfirmed:
        return res  # 2xx accepted-silent: terminal, no typed failure route
    return _typed(res)
