"""Platform AJAX simulator — fingerprint a form page and rewrite the submit
into the platform's native AJAX contract. Proven from
``spec/simulator-dispatch.json`` (FUN_007ad914). No JS engine.

If nothing matches, the pipeline sets mask 0x100 (failed JavaScript protected).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import specs

_SIM = specs.load("simulator-dispatch")
HARD_FAIL_BIT = int(_SIM["hard_fail"]["mask_bit"], 16)


@dataclass
class DispatchMatch:
    platform: str
    trigger: str
    va: str
    action: str = ""
    endpoint: str = ""
    fields: dict[str, str] = field(default_factory=dict)
    headers: list[str] = field(default_factory=list)


def _lift(body: str, tokens: list[str]) -> dict[str, str]:
    """Best-effort token lifter: capture ``token`` + a following quoted value."""
    out: dict[str, str] = {}
    for tok in tokens:
        # e.g. data-form_id="123" / form_id / ajaxurl / "formId": "..."
        pat = re.escape(tok.rstrip("=")) + r"\s*[:=]\s*[\"']?([^\"'\s,;}]+)"
        m = re.search(pat, body, re.IGNORECASE)
        if m:
            out[tok.rstrip("=")] = m.group(1)
    return out


# Platforms whose submit is an AJAX POST to a WordPress admin-ajax.php endpoint.
# The shipped spec leaves several of these endpoints EMPTY or templated (the
# desktop app resolved them from live JS); with no JS engine we resolve them from
# the page. Left empty, the submit falls back to the page URL, which re-renders a
# 200 with no confirmation (or 404s) — the WPForms / CF7 / Squarespace bug.
_WP_AJAX_PLATFORMS = {
    "WPForms", "WPForms fallback", "Forminator", "generic wp ajax",
    "WP User Frontend", "Thrive (tve)", "Elementor Pro", "Cforms (cfs)",
    "Fluent Forms", "UABB", "Fusion Builder", "MK Contact Form",
}
_CF7_PLATFORMS = {"Contact Form 7"}
_SQUARESPACE_PLATFORMS = {"Squarespace"}


def _origin(url: str) -> str:
    p = urlsplit(url or "")
    if not p.netloc:
        return ""
    return f"{p.scheme or 'https'}://{p.netloc}"


def _ajaxurl(html: str, url: str) -> str:
    """The page's admin-ajax.php: the embedded `ajaxurl` if present, else the
    WordPress default relative to the site origin."""
    m = re.search(r'ajaxurl["\']?\s*[:=]\s*["\']([^"\']+)["\']', html, re.IGNORECASE)
    if m:
        return m.group(1).replace("\\/", "/")
    m = re.search(r'["\'](/[^"\']*?/admin-ajax\.php)["\']', html, re.IGNORECASE)
    if m:
        return m.group(1)
    return _origin(url) + "/wp-admin/admin-ajax.php"


def _cf7_endpoint(html: str, url: str) -> str:
    """CF7 REST feedback endpoint for the form id on the page.

    The shipped route literal `/contact-forms/wpcf7.getId($form)/feedback` is a
    JS expression, not a path — resolve the id from the form markup instead.
    """
    fid = None
    m = re.search(r'name=["\']_wpcf7["\'][^>]*value=["\'](\d+)["\']', html, re.IGNORECASE)
    if m:
        fid = m.group(1)
    if not fid:
        m = re.search(r'wpcf7-f(\d+)', html, re.IGNORECASE)
        if m:
            fid = m.group(1)
    if not fid:
        return ""
    return f"{_origin(url)}/wp-json/contact-form-7/v1/contact-forms/{fid}/feedback"


def _resolve_endpoint(entry: dict, platform: str, html: str, url: str) -> str:
    """Resolve a usable submit endpoint for a matched platform.

    Prefer a concrete literal endpoint; then platform-specific resolution for the
    JS-only platforms whose spec entry is empty/templated; finally a resolved
    `ajaxurl` for any WP-AJAX platform.
    """
    raw = (entry.get("endpoint") or entry.get("route") or "").strip()
    # a template (contains a JS expression) is not a real path -> resolve it
    if raw and ("$" in raw or ".get" in raw or "(" in raw):
        raw = ""
    if raw:
        return raw
    if platform in _CF7_PLATFORMS:
        return _cf7_endpoint(html, url)
    if platform in _SQUARESPACE_PLATFORMS:
        return _origin(url) + "/api/form/SaveFormSubmission"
    if platform in _WP_AJAX_PLATFORMS:
        return _ajaxurl(html, url)
    return ""


def dispatch(html: str, url: str = "") -> DispatchMatch | None:
    """Return the first matching platform entry, else None (-> 0x100)."""
    for entry in _SIM["dispatch_order"]:
        trigger = entry["trigger"]
        if trigger.lower() in html.lower():
            tokens = list(entry.get("fields", [])) + list(entry.get("script_vars", []))
            platform = entry.get("platform", "")
            return DispatchMatch(
                platform=platform,
                trigger=trigger,
                va=entry.get("va", ""),
                action=entry.get("action", ""),
                endpoint=_resolve_endpoint(entry, platform, html, url),
                fields=_lift(html, [t for t in tokens if t]),
                headers=list(entry.get("headers", [])),
            )
    return None


def captcha_response_field(kind: str) -> str | None:
    return _SIM["captcha_response_fields"].get(kind)


def prepass_markers() -> list[str]:
    return [m["literal"] for m in _SIM["prepass"]["markers"]]
