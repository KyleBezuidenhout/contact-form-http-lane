"""Submit builder — turn a parsed form + values into the exact outgoing request.

Mirrors the app's submit-time behaviour (no JS engine): resolve the action URL
against the page, choose the encoding the form declares (urlencoded / multipart),
carry hidden inputs and any captcha response fields, and let the platform
simulator re-route JS/AJAX forms to their native contract.

Proven inputs:
  * form fields/enums       - spec/form-parse.json
  * sim dispatch + captcha  - spec/simulator-dispatch.json
  * honeypot field names    - spec/plugins.json
  * wire header/encodings   - spec/wire.json
The multipart part ORDER is inferred (only the content-type template is proven).
"""

from __future__ import annotations

import json as _json
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from . import discovery, specs, wire
from .forms import Form, FormControl

_SIM = specs.load("simulator-dispatch")
_PLUG = specs.load("plugins")


@dataclass
class SubmitPlan:
    """Everything needed to issue a submit, diffable field-by-field."""

    method: str
    url: str
    content_type: str
    pairs: list[tuple[str, str]] = field(default_factory=list)
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    platform: str | None = None
    xhr: bool = False


def action_url(form: Form, page_url: str) -> str:
    """Absolutise the form action against the page URL (FUN_0077e46c semantics)."""
    action = (form.action or "").strip()
    if not action or action == "#":
        return page_url
    return discovery.normalise(action, page_url)


def is_honeypot(control: FormControl) -> bool:
    """True if the control name matches a shipped honeypot field (prefix '*' aware)."""
    name = (control.name or control.id or "").lower()
    for hp in _PLUG.get("honeypot_fields", []):
        pat = hp["name"].lower()
        if pat.endswith("*"):
            if name.startswith(pat[:-1]):
                return True
        elif pat == name:
            return True
    return False


def _submittable(form: Form) -> list[FormControl]:
    """Controls that participate in the body: real inputs + textareas + selects.

    Hidden inputs ARE carried (tokens/nonces); the app carries them verbatim.
    Submit/image/reset/file/button controls are not body fields.
    """
    out = []
    for c in form.controls:
        if c.is_submit or c.type in ("button", "image", "reset", "file"):
            continue
        out.append(c)
    return out


def _value_for(control: FormControl, values: dict) -> str:
    if control in values:
        return values[control]
    if control.name and control.name in values:
        return values[control.name]
    if control.id and control.id in values:
        return values[control.id]
    return control.value or ""


# Platforms whose AJAX endpoint requires a specific body encoding (else 415).
# CF7's REST feedback route accepts ONLY multipart; Squarespace wants JSON.
_JSON_PLATFORMS = ("squarespace", "webflow")
_MULTIPART_PLATFORMS = ("contact form 7",)


def _choose_encoding(form: Form, *, force: str | None, xhr: bool, platform: str | None) -> str:
    if force:
        return force
    plat = (platform or "").strip().lower()
    if "multipart" in (form.enctype or "") or plat in _MULTIPART_PLATFORMS:
        return "multipart"
    if xhr and plat in _JSON_PLATFORMS:
        return "json"
    return "urlencoded"


def build_multipart(pairs: list[tuple[str, str]], boundary: str) -> bytes:
    """Encode pairs as multipart/form-data with CRLF body (proven template)."""
    chunks: list[bytes] = []
    for name, value in pairs:
        chunks.append(f"--{boundary}\r\n".encode("latin-1"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("latin-1"))
        chunks.append(value.encode("utf-8", "replace"))
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("latin-1"))
    return b"".join(chunks)


def random_boundary() -> str:
    """Boundary drawn from the proven charset (wire content-types boundary token)."""
    import random
    cs = wire._W["content_types"]["boundary_charset"]["value"]
    return "----" + "".join(random.choice(cs) for _ in range(24))


def captcha_field(kind: str) -> str | None:
    return _SIM["captcha_response_fields"].get(kind)


def plan_submit(
    form: Form,
    page_url: str,
    values: dict,
    *,
    ua: str | None = None,
    referer: str | None = None,
    captcha: dict[str, str] | None = None,
    match: object | None = None,
    force_encoding: str | None = None,
    extra_pairs: list[tuple[str, str]] | None = None,
    xhr: bool | None = None,
) -> SubmitPlan:
    """Build the outgoing submit request for one form.

    ``values`` maps a control, name or id to the value to type. ``captcha`` maps a
    solved *kind* (e.g. ``recaptcha_v2_v3``) to a token written into the proven
    response field. ``match`` is a simulator DispatchMatch: when present the
    request is re-routed to the platform AJAX contract and XHR headers are used.
    """
    captcha = captcha or {}
    url = action_url(form, page_url)

    pairs: list[tuple[str, str]] = []
    for c in _submittable(form):
        pairs.append((c.name or c.id, _value_for(c, values)))

    # static fields a JS submit appends (react/JS builders) — carried verbatim
    if extra_pairs:
        have = {k for k, _ in pairs}
        for k, v in extra_pairs:
            if k and k not in have:
                pairs.append((k, v))
                have.add(k)

    # write solved captcha tokens into their proven response fields
    for kind, token in captcha.items():
        field_name = captcha_field(kind) or kind
        pairs = [(k, v) for (k, v) in pairs if k != field_name]
        pairs.append((field_name, token))

    # AJAX re-route: point the POST at the platform's native endpoint and splice
    # the page-embedded vars (form_id, ajaxurl, nonce…) GSA lifts out of the JS.
    extra_headers: list[tuple[str, str]] = []
    if match is not None:
        endpoint = (getattr(match, "endpoint", "") or getattr(match, "route", "") or "").strip()
        action = (getattr(match, "action", "") or "").strip()
        if endpoint:
            url = discovery.normalise(endpoint, page_url)
        if action and "=" not in action:
            tmp = list(pairs)
            tmp.append(("action", action))
            pairs = tmp
        have = {k for k, _ in pairs}
        for k, v in (getattr(match, "fields", {}) or {}).items():
            if k and k not in have:
                pairs.append((k, v))
                have.add(k)
        for h in (getattr(match, "headers", []) or []):
            for line in str(h).split("|"):
                name, _, val = line.partition(":")
                if name.strip():
                    extra_headers.append((name.strip(), val.strip()))

    method = (form.method or "post").upper()
    if method not in ("GET", "POST"):
        method = "POST"
    # A form with no action whose inputs are JS-injected: the served HTML carries
    # no method, so the synthesized method is 'get' — but the JS that submits it
    # posts. Normalize a no-action GET to POST (the common real-world case).
    if method == "GET" and not (form.action or "").strip():
        method = "POST"

    xhr = match is not None if xhr is None else (xhr or match is not None)
    platform = getattr(match, "platform", None)
    encoding = _choose_encoding(form, force=force_encoding, xhr=xhr, platform=platform)

    if encoding == "multipart":
        boundary = random_boundary()
        content_type = wire.content_type_for("multipart") + boundary
        body = build_multipart(pairs, boundary)
    elif encoding == "json":
        content_type = wire.content_type_for("json")
        body = _json.dumps({k: v for k, v in pairs}).encode("utf-8")
    else:
        content_type = wire.content_type_for("urlencoded")
        body = urlencode(pairs).encode("utf-8")

    origin = None
    if xhr:
        p = urlsplit(page_url)
        origin = f"{p.scheme}://{p.netloc}"

    headers = wire.build_headers(method, url, ua=ua, referer=referer or page_url,
                                 origin=origin, content_type=content_type, xhr=xhr)
    if extra_headers:
        have = {h.lower() for h, _ in headers}
        for h, v in extra_headers:
            if h.lower() not in have:
                headers.append((h, v))
                have.add(h.lower())

    return SubmitPlan(method=method, url=url, content_type=content_type, pairs=pairs,
                      headers=headers, body=body, platform=platform, xhr=xhr)


def to_request(plan: SubmitPlan, *, proxy: str | None = None, timeout: float = 120.0):
    """Convert a SubmitPlan into a wire.PreparedRequest for the transport."""
    url = plan.url
    if plan.method == "GET" and plan.pairs:
        sep = "&" if "?" in url else "?"
        url = url + sep + urlencode(plan.pairs)
        body = b""
    else:
        body = plan.body
    return wire.PreparedRequest(method=plan.method, url=url, headers=list(plan.headers),
                                body=body, proxy=proxy, follow_redirects=True, timeout=timeout)
