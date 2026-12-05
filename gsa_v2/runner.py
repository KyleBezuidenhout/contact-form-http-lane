"""Runner: drive one campaign tick through the engine using the panel's store.

This is the seam that replaces the CSV/WebContact.exe bridge. A "tick" pulls
due leads and sends them **concurrently** (a worker pool sized to the app's
``max threads``), rotating proxies per request from the campaign's pool with the
app's own rotate/ban/health policy, then writes each outcome back to the store.

Scale-grade behaviour, all from the extracts (nothing invented):
  * N threads, not one sequential loop            (config.ini max threads=30)
  * per-request proxy chosen by Delphi rotation    (proxy-timing.json FUN_00761744)
  * a proxy that fails its transport is banned for
    ``ban timeout`` and the next live proxy is    (FUN_00761744 + reuse_policy)
    used for the retry — the pool is never hammered
  * optional pre-flight judge health test         (FUN_007a02d4)
  * a send is only 'sent' when the response reads
    as a confirmation, not merely 2xx             (status-bitmask 0x080)

Retry policy (small, conservative — credits/limits are real):
  * success          -> lead 'sent',    log 'success_confirmed'
  * filtered         -> lead 'skipped', no retry
  * proxy_dead       -> retryable up to max_attempts on another proxy, then 'failed'
  * captcha_*        -> retryable up to max_attempts, then 'failed'
  * form answered    -> retryable ONCE (the POST already landed), then 'failed'
  * everything else  -> retryable up to max_attempts, then 'failed'
"""

from __future__ import annotations

import concurrent.futures as _cf
import os
import re
import threading
import time
from dataclasses import dataclass, field

from .engine import Engine

_NON_RETRYABLE = {"filtered", "no_form"}
_BACKOFF_BASE = 60.0

# A failure whose detail starts with this reached the form and came back with an
# HTTP response ("submit http 200; json ok=false"): the fields go out again
# byte-identical, so a retry only buys a fresh nonce and a fresh spintax render.
# Two tries is the cap — a third POST is how one lead comes back as three copies
# of the same message in a real inbox. Failures *before* the form (timeout, dead
# proxy, a 5xx on the POST) keep the full max_attempts ladder: those are the
# network's fault and a different proxy genuinely changes the outcome.
_SUBMIT_ANSWERED = "submit http "
_SUBMIT_ANSWERED_ATTEMPTS = 2

# Captcha tokens are valid ~120s. Caching a solved (kind, sitekey) token for a
# short window mirrors the app's shipped recaptcha_cache.dat and stops a run
# from paying to solve the SAME widget once per lead.
_CAPTCHA_TTL = float(os.environ.get("GSA_CAPTCHA_CACHE_TTL", "100"))
_CAPTCHA_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_CAPTCHA_LOCK = threading.RLock()

# Pools whose pre-flight health test ran, and when — re-tested once the ban
# window has passed so a window-banned (not truly dead) proxy gets re-checked.
_HEALTH_DONE: dict[str, float] = {}
_HEALTH_LOCK = threading.RLock()

# Reuse the *proven* captcha response-field literals from form-parse.json, rather
# than guessing which widget a page carries. Ordered most-specific first, because
# reCAPTCHA's container is `g-recaptcha` and turnstile's is `cf-turnstile`.
# Kinds are the SPEC names (what the submit builder maps field names for).
_CAPTCHA_KIND_MARKERS: tuple[tuple[str, str], ...] = (
    ("hcaptcha", "h-captcha"),
    ("cloudflare_turnstile", "cf-turnstile"),
    ("cloudflare_turnstile", "challenges.cloudflare.com"),
    ("recaptcha_v2_v3", "g-recaptcha"),
    ("recaptcha_v2_v3", "recaptcha"),
)

# A v3 (invisible) reCAPTCHA usually carries an invisible size or a
# `grecaptcha.execute` call — used only for COST routing (v3 is browser-first).
_RECAPTCHA_V3_HINT = re.compile(r"invisible|grecaptcha\.execute|size=[\"']invisible", re.I)

# The clone spec names reCAPTCHA 'recaptcha_v2_v3'; map ours -> solver kinds.
_SOLVER_KIND = {
    "recaptcha_v2_v3": "recaptcha_v2",
    "hcaptcha": "hcaptcha",
    "cloudflare_turnstile": "turnstile",
}


def _captcha_kinds(html: str) -> list[str]:
    """Widget kinds on a page, spec-aligned ('recaptcha_v2_v3', 'hcaptcha', ...)."""
    low = html.lower()
    out: list[str] = []
    for kind, marker in _CAPTCHA_KIND_MARKERS:
        if marker in low and kind not in out:
            out.append(kind)
    return out


# v3 (and the WPForms v3 flavour) load via `api.js?render=<sitekey>` with NO
# data-sitekey attribute; also flag the WPForms container class. A v3 solve with
# a missing key is what made both providers answer ERROR_WRONG_GOOGLEKEY.
_RECAPTCHA_V3_STRONG = re.compile(
    r"api\.js\?render=|wpforms-is-recaptcha-type-v3|recaptcha/api\.js\?render=", re.I)


def _browser_first(html: str, kind: str) -> bool:
    """True when ``kind`` should be tried tokenless on the first POST (v3/Turnstile
    are risk scores, not puzzles — a clean HTTP client often clears them for $0)."""
    if kind == "cloudflare_turnstile":
        return True
    if kind == "recaptcha_v2_v3":
        return bool(_RECAPTCHA_V3_HINT.search(html) or _RECAPTCHA_V3_STRONG.search(html))
    return False


def _extract_sitekey(html: str, kind: str) -> str | None:
    """Best-effort sitekey lift from markup (data-sitekey / iframe k= / render=)."""
    if kind == "recaptcha_v2_v3":
        pats = (r'data-sitekey=["\']([^"\']+)',
                r'/recaptcha/[^"\']*[?&]k=([^&"\']+)',
                # v3: api.js?render=<sitekey>  (optionally url-encoded ?render%3D)
                r'render(?:%3D|=)(6L[A-Za-z0-9_-]{10,})')
    elif kind == "cloudflare_turnstile":
        pats = (r'data-sitekey=["\']([^"\']+)',
                r'challenges\.cloudflare\.com[^"\']*[?&]k=([^&"\']+)')
    else:  # hcaptcha
        pats = (r'data-sitekey=["\']([^"\']+)', r'hcaptcha\.com[^"\']*[?&]sitekey=([^&"\']+)')
    for pat in pats:
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            return m.group(1)
    # last resort: any bare reCAPTCHA sitekey literal in the page
    m = re.search(r'(6L[A-Za-z0-9_-]{30,})', html)
    return m.group(1) if m else None


@dataclass
class TickOutcome:
    campaign_id: int
    attempted: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    retried: int = 0
    captured: int = 0
    errors: list[str] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"campaign_id": self.campaign_id, "attempted": self.attempted,
                "sent": self.sent, "skipped": self.skipped, "failed": self.failed,
                "retried": self.retried, "captured": self.captured,
                "errors": self.errors, "results": self.results}


def _identity_for(store, campaign_id: int) -> dict:
    """Map campaign_identity rows to the engine's identity dict.

    Modes 'fixed'/'value'/'' carry a literal value; 'map' pulls from a lead
    column (best-effort here). A single full ``name`` is split into first/last.
    """
    out: dict[str, str] = {}
    try:
        rows = store.list_identity(campaign_id)
    except Exception:
        return out
    alias = {"first name": "first", "first": "first", "last name": "last", "last": "last",
             "email": "email", "e-mail": "email", "phone": "phone", "tel": "phone",
             "company": "company", "phone number": "phone"}
    for r in rows:
        fv = str(r.get("field") or "").strip().lower()
        if not r.get("value"):
            continue
        val = str(r["value"])
        if fv in ("name", "full name", "your name", "contact name"):
            parts = val.split()
            out["first"] = parts[0] if parts else ""
            out["last"] = " ".join(parts[1:]) if len(parts) > 1 else ""
            continue
        out[alias.get(fv, fv)] = val
    return out


def _make_identity_for(store, campaign_id: int):
    """A ``identity_for(lead) -> dict`` builder for Phase 5 (per-lead identity +
    optional sender-mailbox pool). Returns None when the helper is unavailable, so
    the caller falls back to the campaign-wide identity."""
    try:
        from gsa_wrap import http_lane as _hl
    except Exception:
        return None

    def _f(lead: dict) -> dict:
        try:
            return _hl.per_lead_identity(campaign_id, lead)
        except Exception:
            return {}
    return _f


def _load_solver():
    """Best-effort captcha solver factory; None when no API key is configured.

    Uses the repo's own ``captcha_bypass.solvers.get_solver`` (cheapest available
    provider) — not a browser, just the HTTP solver API. Import is soft so a box
    without solver keys (or without the package) still sends.
    """
    try:
        import sys
        from pathlib import Path
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from captcha_bypass.solvers import get_solver
        return get_solver
    except Exception:
        return None


def _setting(store, section: str, key: str, default):
    """Read one panel setting via ref, honouring the schema type.

    Primary source is the panel's OWN settings store (`gsa_wrap.settings`), so
    the HTTP lane no longer needs the desktop app's config.ini. Falls back to a
    config.ini read for keys the store does not know, then to ``default`` so a
    mis-shaped value never stops a send.
    """
    try:
        from gsa_wrap import settings as _settings
        ref = f"{section}::{key}"
        if ref in _settings.DEFAULTS:
            val = _settings.get(ref)
            if isinstance(default, bool):
                return bool(val)
            if isinstance(default, int):
                return int(val)
            return val
        from gsa_wrap import config_io
        typed = config_io.read_typed()
        val = typed.get(section, {}).get(key)
        if val is None:
            return default
        if isinstance(default, bool):
            return bool(val)
        if isinstance(default, int):
            return int(val)
        return val
    except Exception:
        return default


def _captcha_cached(kind: str, sitekey: str, url: str, solver, attempt: int = 0,
                    browser_first: bool = False):
    """Solve ``(kind, sitekey)`` via the router (breaker-aware, net-cost ordered)
    with a short-lived token cache. ``browser_first`` (v3/Turnstile) skips the
    solve on attempt 0 — the caller tries the POST tokenless first."""
    try:
        from gsa_wrap import solver_router as _sr
        cachekey = (kind, sitekey)
        now = time.time()
        with _CAPTCHA_LOCK:
            hit = _CAPTCHA_CACHE.get(cachekey)
            if hit and hit[1] > now:
                return hit[0], "cache"
        if browser_first and attempt == 0:
            return None, None
        token, provider = _sr.solve(_SOLVER_KIND.get(kind, kind), sitekey, url)
        if token:
            with _CAPTCHA_LOCK:
                _CAPTCHA_CACHE[cachekey] = (token, now + _CAPTCHA_TTL)
        return token, provider
    except Exception:
        # fall back to the legacy single-solver path if the router is unavailable
        try:
            if browser_first and attempt == 0:
                return None, None
            s = solver(_SOLVER_KIND.get(kind, kind))
            token = s.solve(_SOLVER_KIND.get(kind, kind), sitekey, url) if s is not None else None
            return token, (getattr(s, "name", None) if token else None)
        except Exception:
            return None, None


def _solve_on_page(page, solver, attempt: int = 0) -> dict[str, str]:
    """Solve the captcha on an ALREADY-FETCHED page, so the probe costs no GET.

    Returns ``{kind: token}`` (spec kind names — what the submit builder maps) for
    the engine. Any solve failure degrades to the empty plan — the lead is never
    dropped because of a solver hiccup.
    """
    kinds = _captcha_kinds(page.html)
    if not kinds or solver is None:
        return {}
    tokens: dict[str, str] = {}
    for kind in kinds:
        sitekey = _extract_sitekey(page.html, kind)
        if not sitekey:
            continue
        token, _provider = _captcha_cached(kind, sitekey, page.url, solver, attempt,
                                           browser_first=_browser_first(page.html, kind))
        if token:
            tokens[kind] = token
    return tokens


def _render_copy(store, campaign: dict, lead: dict) -> tuple[str, str]:
    """``(subject, body)`` for one lead, spintax applied. Never raises."""
    try:
        from gsa_wrap import scheduler as _sched
        r = _sched.render_one(campaign, lead)
        return r.subject or "", r.body or ""
    except Exception:
        return "", str(lead.get("message") or "")


def _campaign_proxies(store, campaign: dict) -> list[str]:
    """Every proxy in the campaign's pool as canonical ``http://user:pass@host:port``.

    Reads the pool file the campaign is pinned to (``proxy_pool_slug``). Empty
    when the campaign has no pool, or the pool has no file — so a pool-less
    campaign sends direct, exactly as before.
    """
    slug = campaign.get("proxy_pool_slug")
    if not slug:
        return []
    try:
        from gsa_wrap import proxies as _proxies
        pool = store.get_pool(str(slug))
        if not pool or not pool.get("file"):
            return []
        res = _proxies.read_pool(pool["file"])
        return ["http://" + e.to_gsa() for e in res.entries]
    except Exception:
        return []


def _proxies_for_lead(proxies: list[str], url: str) -> list[str]:
    """Rotate leads across the pool, deterministically by URL.

    Kept for callers that want a single pick; the tick itself uses
    :class:`gsa_clone.proxy.ProxyPolicy` so a *retry* can advance past a banned
    proxy (this helper always returns the same slot).
    """
    if not proxies:
        return []
    if len(proxies) == 1:
        return proxies
    return [proxies[hash(url) % len(proxies)]]


def _ban_setting(store) -> int:
    """ban timeout (minutes) from the panel settings, clamped like the app.

    Prefers an explicitly STORED value in either section (Google first), so a
    user's misc::ban timeout is honoured even though Google:: also has a default.
    Never raises: a store without the settings table still yields the default.
    """
    try:
        from gsa_wrap import settings as _settings
        for section in ("Google", "misc"):
            ref = f"{section}::ban timeout"
            try:
                if _settings.get_raw(ref) is not None:
                    return max(10, int(_settings.get(ref)))
            except Exception:
                break
    except Exception:
        pass
    for section in ("Google", "misc"):
        v = _setting(store, section, "ban timeout", None)
        if v is not None:
            return max(10, int(v))
    return 10


def _build_policy(store, pool: list[str], campaign: dict):
    """A ProxyPolicy from the campaign pool + the app's stop-on-no-proxy knob."""
    if not pool:
        return None
    try:
        from gsa_v2.engine import load_clone
        clone = load_clone()
        return clone.proxy.ProxyPolicy(
            pool,
            ban_timeout_ms=_ban_setting(store) * 60000,
            source=str(campaign.get("proxy_pool_slug") or "pool"),
            stop_on_no_proxy=bool(_setting(store, "misc", "stop project on no proxy", True)),
        )
    except Exception:
        return None


def process_campaign(
    campaign_id: int,
    *,
    store=None,
    engine: Engine | None = None,
    batch: int = 50,
    max_attempts: int = 3,
    ts: float | None = None,
    client=None,
    proxy: str | None = None,
    proxies: list[str] | None = None,
    solve_captcha: bool = True,
    threads: int | None = None,
    health_test: bool = False,
    leads: list[dict] | None = None,
    prescreen: bool = False,
    max_bytes: int | None = None,
    arm: bool | None = None,
) -> TickOutcome:
    """Run one tick for ``campaign_id``. Returns a summary; never raises on a
    single lead (errors are collected so a tick can't be lost).

    Sends up to ``threads`` (default: the app's ``max threads``) leads at once.
    When no engine/client is injected, each worker thread gets its own transport
    and proxies rotate per request via :class:`gsa_clone.proxy.ProxyPolicy`, so
    a dead proxy is banned and the retry lands on a live one.

    If ``engine`` is supplied it is used for every lead (single shared object, as
    tests inject); the pool/rotation still applies when ``proxies``/pool exist.
    """
    if store is None:
        from gsa_wrap import store as store_mod
        store = store_mod

    ts = ts if ts is not None else time.time()
    outcome = TickOutcome(campaign_id=campaign_id)
    _lock = threading.RLock()

    campaign = store.get_campaign(campaign_id) if campaign_id else None
    if campaign is None:
        outcome.errors.append(f"campaign {campaign_id} not found")
        return outcome

    if engine is not None or proxies is not None:
        pool: list[str] = list(proxies or [])
    else:
        pool = _campaign_proxies(store, campaign)

    policy = _build_policy(store, pool, campaign)
    if policy is not None and health_test:
        sig = f"{campaign.get('proxy_pool_slug')}:{len(pool)}"
        now_h = time.time()
        with _HEALTH_LOCK:
            due_test = now_h - _HEALTH_DONE.get(sig, 0) > (_ban_setting(store) * 60)
            if due_test:
                _HEALTH_DONE[sig] = now_h
        if due_test:
            try:
                hr = policy.test_all(_judge_fetch(store))
                outcome.results.append({"health": "tested", **hr})
            except Exception as exc:
                outcome.errors.append(f"health test: {exc}")

    identity = _identity_for(store, int(campaign["id"]))
    solver = _load_solver() if solve_captcha else None
    own_client = engine is None and client is None

    # Send gate: while a campaign is unarmed, real businesses are only CAPTURED
    # (fetch + form-find + fill, no POST). The owned test hosts are always safe
    # to POST, so an unarmed run still lands an end-to-end proof. ``arm`` (bool)
    # overrides the campaign flag when the caller knows better (tests).
    from gsa_wrap import arm as _arm
    if arm is None:
        _armed = _arm.campaign_armed(campaign)
    else:
        _armed = bool(arm)
    if not _armed:
        def _capture_for(url: str) -> bool:
            return not _arm.is_test_host(url)
    else:
        def _capture_for(url: str) -> bool:
            return False

    # Phase 4/5: sticky, health-aware egress + per-lead identity. A per-lead
    # identity (from a sender pool, assigned per domain) rotates identity+IP
    # together; when no pool exists it degrades to the campaign identity.
    ident_for = _make_identity_for(store, int(campaign["id"]))
    try:
        from gsa_wrap import lane_b_proxy as _pxhealth
        selector = _pxhealth.HealthSelector(pool) if pool else None
    except Exception:
        selector = None

    step = None
    try:
        step = store.first_step(int(campaign["id"]))
    except Exception:
        step = None
    step_id = int(step["id"]) if step else None

    if engine is None and client is None:
        try:
            from gsa_v2.engine import load_clone
            client = load_clone().wire.Client()
        except Exception:
            client = None

    due = leads if leads is not None else store.due_leads(int(campaign["id"]), limit=batch, now_ts=ts)

    # Concurrency: explicit arg > env > per-campaign override > AUTO derivation
    # (bounded by live proxies, then CPU). See gsa_wrap.settings.lane_params.
    if threads:
        n_threads = int(threads)
    else:
        n_threads = int(os.environ.get("GSA_MAX_THREADS") or 0)
    if not n_threads:
        try:
            from gsa_wrap import settings as _settings
            proxies_live = None
            slug = campaign.get("proxy_pool_slug")
            if slug:
                pool = store.get_pool(str(slug))
                if pool:
                    proxies_live = int(pool.get("live") or 0) or None
            n_threads = _settings.lane_params("http", campaign=campaign,
                                              proxies_live=proxies_live)["threads"]
        except Exception:
            n_threads = _setting(store, "misc", "max threads", 10)
    n_threads = max(1, min(int(n_threads), len(due) or 1))

    # thread-local transport (one connection pool per worker); a shared injected
    # client/engine is used as-is so tests and callers keep their semantics.
    _tls = threading.local()
    _opened: list = []

    def _thread_client():
        if engine is not None or client is not None:
            return client
        c = getattr(_tls, "client", None)
        if c is None:
            try:
                from gsa_v2.engine import load_clone
                c = load_clone().wire.Client()
            except Exception:
                c = None
            _tls.client = c
            if c is not None:
                _opened.append(c)
        return c

    def _work(lead: dict) -> None:
        lead_id = int(lead["id"])
        url = str(lead.get("url") or "").strip()
        if not url:
            store.set_lead_status(lead_id, "skipped", fetch=False)
            with _lock:
                outcome.skipped += 1
            return

        c = _thread_client()
        attempt = int(lead.get("attempts") or 0)
        if selector is not None:
            lead_proxy = selector.select(url)
        else:
            lead_proxy = policy.choose(url, attempt) if policy else proxy
        if policy is not None and lead_proxy is None and policy.live_count() == 0:
            # every proxy is banned and stop-on-no-proxy is on
            with _lock:
                outcome.errors.append(f"{url}: no live proxy")
            _retry_or_fail(store, lead, ts, max_attempts, outcome, "proxy_dead",
                           "no live proxy", lock=_lock)
            return

        # Phase 5: identity per lead (persisted sticky mailbox / plus-address when a
        # pool is configured); falls back to the campaign identity with no pool.
        lead_identity = (ident_for(lead) if ident_for else None) or identity

        with _lock:
            outcome.attempted += 1
        _capture = _capture_for(url)
        # A remembered form URL for this host (learned from an earlier lead) is
        # probed first, so a multi-lead host pays one probe GET instead of a full
        # contact discovery. A miss costs nothing and is re-learned below.
        try:
            hint = store.form_memory_get(lead.get("domain") or store.domain_key(url))
        except Exception:
            hint = None
        # ONE fetch per lead, reused for captcha detection AND the submit. The
        # probe used to fetch the page and throw it away, then send_lead fetched it
        # again: 2-10 GETs per lead through a metered pool where 1-5 is enough.
        # A caller-injected engine is used as-is (its own client/identity/proxy).
        eng = engine if engine is not None else Engine(
            client=c, identity=lead_identity, proxy=lead_proxy,
            max_bytes=max_bytes, prescreen_first=prescreen)
        try:
            subject, message = _render_copy(store, campaign, lead)
            res = None
            if prescreen:
                res = eng.prescreen(url, proxy=lead_proxy)   # None = worth a fetch
            if res is not None:
                cap_tokens = {}          # the prescreen already settled the lead
            else:
                try:
                    page = eng.fetch(url, proxy=lead_proxy, hint=hint)
                except Exception as fexc:   # transport failure = the proxy's fault
                    res, page = eng.failure(url, f"fetch failed: {fexc}"), None
                else:
                    cap_tokens = (_solve_on_page(page, solver, attempt)
                                  if (solver and page.status < 400) else {})
                    res = eng.send(url, message=message, subject=subject,
                                   captcha=cap_tokens or None,
                                   identity=lead_identity, capture=_capture,
                                   page=page, proxy=lead_proxy, hint=hint)
        except Exception as exc:                      # keep the tick alive
            with _lock:
                outcome.errors.append(f"{url}: {exc}")
            _retry_or_fail(store, lead, ts, max_attempts, outcome, "failed_unknown",
                           str(exc), lock=_lock)
            return

        # One transaction for the whole write-back: the claim already read the
        # network in parallel, so from here it is pure SQL — a single BEGIN/COMMIT
        # per lead instead of one per statement.
        with store.tx():
            # prescreen / byte telemetry: record the bucket + bytes for metrics.
            _bucket = getattr(res, "bucket", None)
            _bytes = getattr(res, "bytes_read", 0)
            if _bucket and store is not None:
                try:
                    dom = lead.get("domain") or store.domain_key(url)
                    store.cache_set(dom, _bucket, _bucket)
                except Exception:
                    pass
            # Learn the URL that actually held a form, so the next lead on this host
            # starts there. `candidate` is the followed contact hop; without one the
            # lead URL itself carried the form. Only a resolved form is remembered —
            # a no_form/waf page teaches nothing.
            if store is not None and not getattr(res, "proxy_failed", False):
                try:
                    if getattr(res, "candidate", None):
                        store.form_memory_set(lead.get("domain") or store.domain_key(url),
                                              str(res.candidate))
                    elif (res.sent or getattr(res, "unconfirmed", False)
                            or _bucket == "captured"):
                        store.form_memory_set(lead.get("domain") or store.domain_key(url), url)
                except Exception:
                    pass

            # a transport failure is the proxy's fault: ban it, land the retry on
            # the next live proxy, and record proxy_dead (never 'sent').
            if getattr(res, "proxy_failed", False) and policy is not None and lead_proxy:
                policy.ban(lead_proxy)
                # CRITICAL: also persist the failure to the health store the *picker*
                # reads (lane_b_proxy). Without this the in-memory ban is discarded
                # each tick, a dead proxy keeps consecutive_fails=0, and (because the
                # ranker sorts never-failed proxies first) it is re-chosen for every
                # host forever — the whole lane wedges. selector.report() below is
                # skipped by the early return, so record it explicitly here.
                try:
                    from gsa_wrap import lane_b_proxy as _pxhealth
                    _pxhealth.record_fail(str(lead_proxy), error=res.detail or "transport",
                                          ban=True)
                except Exception:
                    pass
                with _lock:
                    outcome.results.append({"url": url, "bit": res.bit, "code": "proxy_dead",
                                            "platform": res.platform, "bytes": _bytes})
                _retry_or_fail(store, lead, ts, max_attempts, outcome, "proxy_dead",
                               res.detail, lock=_lock, fast=True)
                return

            # a prescreen block (dead_domain/unreachable) is not the proxy's fault and
            # is not worth retrying immediately — settle in one attempt with the bucket.
            if _bucket in ("dead_domain", "unreachable"):
                with _lock:
                    outcome.results.append({"url": url, "bit": res.bit, "code": _bucket,
                                            "bucket": _bucket, "platform": res.platform})
                    outcome.skipped += 1
                store.set_lead_status(lead_id, "skipped", fetch=False, bump_attempts=True,
                                      reason="dns_fail" if _bucket == "dead_domain" else "timeout",
                                      last_result=_bucket)
                return

            with _lock:
                outcome.results.append({"url": url, "bit": res.bit, "code": res.result_code,
                                        "platform": res.platform, "bytes": _bytes})
            if selector is not None:
                try:
                    selector.report(url, {"status": "submitted" if res.sent else "failed",
                                          "reason": res.result_code,
                                          "reachable": bool(res.http_status),
                                          "nav_status": res.http_status,
                                          "blocked": res.result_code in ("blocked_waf", "filtered")})
                except Exception:
                    pass
            log_id = None
            try:
                log_id = store.log_queue(int(campaign["id"]), lead_id, step_id=step_id,
                                         variation_id=None, subject=subject, body=message,
                                         raw_line=url)
            except Exception:
                log_id = None

            if res.sent:
                _finalise(store, lead_id, log_id, "sent", "success_confirmed", res.detail, ts)
                store.set_lead_status(lead_id, "sent", fetch=False, current_step=step_id,
                                      last_send_at=ts, bump_attempts=True)
                with _lock:
                    outcome.sent += 1
                store.event("send", f"sent {url} via {res.platform or '-'}",
                            campaign_id=int(campaign["id"]))
            elif getattr(res, "unconfirmed", False):
                # 2xx, accepted by the server, but no confirmation page AND no reject
                # marker. Settle TERMINAL (never auto-retry) so a real business is not
                # submitted twice; keep it out of the success count (no success log).
                _finalise(store, lead_id, log_id, "unconfirmed", res.result_code, res.detail, ts)
                store.set_lead_status(lead_id, "unconfirmed", fetch=False, last_result="unconfirmed",
                                      reason="http200_unconfirmed", bump_attempts=True)
                with _lock:
                    outcome.captured += 0
                store.event("send", f"unconfirmed {url} (http 200, no confirmation)",
                            campaign_id=int(campaign["id"]))
            elif _capture and getattr(res, "bucket", None) == "captured":
                # Send gate: form found + fields mapped, nothing POSTed. Park as
                # `filled` / reason `dryrun` (the browser lane's own dry-run words) so
                # the row is neither lost nor marked sent; arming re-queues it.
                store.set_lead_status(lead_id, "filled", fetch=False, reason="dryrun",
                                      last_result="captured",
                                      last_send_at=None, bump_attempts=False)
                _finalise(store, lead_id, log_id, "filled", "captured", res.detail, ts)
                with _lock:
                    outcome.captured += 1
                store.event("capture", f"captured {url} (unarmed — no submit)",
                            campaign_id=int(campaign["id"]))
            elif res.result_code in _NON_RETRYABLE:
                # `no_form` cannot be fixed by another attempt — the lane would re-GET
                # the same HTML for the same answer. Settle it with the honest typed
                # reason so the escalation router can hand it to the browser lane.
                _finalise(store, lead_id, log_id, "skipped", res.result_code, res.detail, ts)
                store.set_lead_status(lead_id, "skipped", fetch=False, reason=res.result_code,
                                      last_result=res.result_code, bump_attempts=True)
                with _lock:
                    outcome.skipped += 1
            else:
                _retry_or_fail(store, lead, ts, max_attempts, outcome, res.result_code,
                               res.detail, log_id, lock=_lock)

    try:
        if due:
            with _cf.ThreadPoolExecutor(max_workers=n_threads) as ex:
                list(ex.map(_work, due))
    finally:
        # close only the per-thread clients we opened (not an injected one)
        if own_client:
            for th in _opened:
                try:
                    th.close()
                except Exception:
                    pass

    return outcome


def _judge_fetch(store):
    """A ``fetch(proxy, url) -> (status, headers, body)`` for the health test.

    Uses a throwaway transport so testing the pool never touches a working
    worker. Headers are upper-cased so ``classify_health`` can look for the
    binary's literal ``HTTP_HOST``; the body feeds the IP-echo fallback.
    """
    def _fetch(proxy: str, url: str):
        from gsa_v2.engine import load_clone
        c = load_clone().wire.Client()
        try:
            r = c.get(url, proxy=proxy, timeout=15.0)
            return r.status, {k.upper(): v for k, v in r.headers}, r.text
        finally:
            try:
                c.close()
            except Exception:
                pass
    return _fetch


def _finalise(store, lead_id, log_id, lead_status, result_code, detail, ts):
    if log_id is None:
        return
    try:
        store.confirm_log(log_id, result_code, detail=detail, ts=ts)
    except Exception:
        pass


def _retry_or_fail(store, lead, ts, max_attempts, outcome, result_code, detail,
                   log_id=None, *, lock=None, fast=False):
    attempts = int(lead.get("attempts") or 0) + 1
    lead_id = int(lead["id"])
    # The form already answered (see _SUBMIT_ANSWERED): one retry, then fail.
    limit = (min(max_attempts, _SUBMIT_ANSWERED_ATTEMPTS)
             if (detail or "").startswith(_SUBMIT_ANSWERED) else max_attempts)
    if attempts < limit:
        # a proxy failure is not the site's fault: short, even backoff so the
        # retry lands quickly on a different (now-unbanned) proxy.
        backoff = (5.0 if fast else _BACKOFF_BASE * (2 ** (attempts - 1)))
        store.set_lead_status(lead_id, "pending", fetch=False, next_due_at=ts + backoff,
                              bump_attempts=True, last_result=result_code)
        if log_id is not None:
            store.confirm_log(log_id, result_code, detail=detail, ts=ts)
        _bump(outcome, "retried", lock)
    else:
        store.set_lead_status(lead_id, "failed", fetch=False, bump_attempts=True, last_result=result_code)
        if log_id is not None:
            store.confirm_log(log_id, result_code, detail=detail, ts=ts)
        _bump(outcome, "failed", lock)


def _bump(outcome, field_name: str, lock=None):
    if lock is None:
        setattr(outcome, field_name, getattr(outcome, field_name) + 1)
    else:
        with lock:
            setattr(outcome, field_name, getattr(outcome, field_name) + 1)
