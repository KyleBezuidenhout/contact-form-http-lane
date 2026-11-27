"""Captcha handling for the browser lane (Lane B).

Provider-agnostic. The flow is always the same four steps:

    detect(page) -> {kind, sitekey, url, invisible, action}
    token = token_for(detect, keys, strategy)     # paid solve OR free test-key
    inject_js(kind, token)                         # into the response field
    ...normal submit proceeds...

Two solvers are wired: **CapMonster** (cheap) and **2Captcha** (fallback). To hold
cost down, each solve picks a provider dynamically:

    strategy="cheapest" (default) -> the provider with the lowest price for THIS
                                     captcha kind that still has a key; the other
                                     is the automatic fallback on error.
    strategy="rotate"            -> round-robin across providers run-to-run, to
                                     spread load / dodge a single account's limits.

Keys load from the environment or a gitignored `.captcha.env`; they are NEVER
committed. Only stdlib is used (urllib), so the solver is importable and unit
-testable without Playwright. The network calls block, so the async engine runs
them via `asyncio.to_thread`.

testform.net caveat: its captcha fixtures use the vendors' TEST/sim sitekeys and
only presence-gate the response field, so a *paid* solve cannot be exercised
there. Test sitekeys short-circuit to a free token (`source="test-key"`), which
validates the detect -> inject -> submit -> land plumbing for $0. Real paid
solving is proven separately against a real sitekey.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import urllib.parse
from dataclasses import dataclass, field

# --- key loading -----------------------------------------------------------

def load_keys(env_path: str = ".captcha.env") -> dict:
    """Keys from the process env, overlaid with a local `.captcha.env` if present.
    Returns {"capmonster": str|None, "twocaptcha": str|None}.

    Also surfaces a LOCAL solver (W6): XEvil / CapMonster 2 desktop expose a
    CapMonster-compatible API on localhost. Set `CAPMONSTER_LOCAL_URL` (or
    `LOCAL_SOLVER_URL`) to enable it as the FREE first rung. No key needed; if one
    is required the value of `CAPMONSTER_LOCAL_KEY` (default "0") is sent.
    """
    vals = {}
    try:
        if os.path.exists(env_path):
            for line in open(env_path, encoding="utf-8"):
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    except Exception:
        pass

    def _env(k):
        return os.environ.get(k) or vals.get(k) or None

    return {
        "capmonster": _env("CAPMONSTER_KEY"),
        "twocaptcha": _env("TWOCAPTCHA_KEY"),
        # NOTE: these are NOT provider keys — they gate/param the local rung.
        "local": _env("CAPMONSTER_LOCAL_URL") or _env("LOCAL_SOLVER_URL"),
        "local_key": _env("CAPMONSTER_LOCAL_KEY") or "0",
    }


# --- cost table (USD per 1000 solves, approx 2026) -------------------------
# Used ONLY to rank providers for the "cheapest" strategy and to estimate spend.
# Not a billing source. CapMonster consistently undercuts 2Captcha, so cheapest
# -first naturally routes to CapMonster unless its key is absent/erroring.
PRICE_PER_1000 = {
    # CapMonster recaptcha2 calibrated from a measured live solve ($0.0006 = $0.60/1000).
    "capmonster": {"recaptcha2": 0.60, "recaptcha3": 1.00, "hcaptcha": 0.60, "turnstile": 0.80},
    # 2Captcha recaptcha calibrated from a measured live solve ($0.00299 = $2.99/1000).
    "twocaptcha": {"recaptcha2": 2.99, "recaptcha3": 2.99, "hcaptcha": 2.99, "turnstile": 2.99},
    # Local (W6) — $0 marginal (you already own it); listed for ranking completeness.
    "local": {"recaptcha2": 0.0, "recaptcha3": 0.0, "hcaptcha": 0.0, "turnstile": 0.0},
}


def est_cost(provider: str, kind: str) -> float:
    return PRICE_PER_1000.get(provider, {}).get(kind, 0.0) / 1000.0


# --- solver health: net-cost, circuit-breaker, type-routing (Phase 4) -------
# Kinds that are *risk scores*, not puzzles: a clean browser often passes them
# with no token, so we try the submit FIRST and only pay a solve if rejected.
BROWSER_FIRST_KINDS = {"recaptcha3", "turnstile"}

# Provider whose recent failures cross BREAKER_FAILS is benched for a cooldown.
BREAKER_FAILS = 3
BREAKER_COOLDOWN_SECS = 300.0
MIN_SAMPLES = 5.0            # successes+fails before the success-rate is trusted

# Low-balance alert floor (USD). A provider under this is flagged/benched.
LOW_BALANCE_USD = 1.0


def should_solve(kind: str, attempt: int = 0) -> bool:
    """Type-routing: whether to spend a paid solve on this attempt.
    v3/Turnstile -> submit tokenless on attempt 0 (browser-first), solve only on a
    retry; every other kind (v2, hCaptcha, image) is a real puzzle -> solve now."""
    if kind in BROWSER_FIRST_KINDS:
        return attempt > 0
    return True


def _health(provider: str) -> dict:
    try:
        from . import store
        return store.solver_health_get(provider) or {}
    except Exception:
        return {}


def _breaker_open(provider: str, now: float | None = None) -> bool:
    now = now if now is not None else time.time()
    cu = _health(provider).get("cooldown_until")
    return bool(cu and cu > now)


def net_cost(provider: str, kind: str) -> float:
    """Headline price divided by the recent success rate — a provider that fails
    half the time should never win on price alone. Untrusted until MIN_SAMPLES."""
    h = _health(provider)
    ok, fail = int(h.get("ok") or 0), int(h.get("fail") or 0)
    rate = (ok / (ok + fail)) if (ok + fail) >= MIN_SAMPLES else 1.0
    base = PRICE_PER_1000.get(provider, {}).get(kind, 9e9)
    return base / max(0.05, rate)


def _record_solve(provider: str, ok: bool, elapsed_ms: int, error: str = "") -> None:
    """Persist a solve outcome; trip the breaker after BREAKER_FAILS in a row."""
    try:
        from . import store
        h = store.solver_health_get(provider) or {}
        fails = int(h.get("fail") or 0) + (0 if ok else 1)
        cooldown = (store.now() + BREAKER_COOLDOWN_SECS) if (not ok and fails >= BREAKER_FAILS) else None
        store.solver_health_record(provider, ok=ok, elapsed_ms=elapsed_ms,
                                   error=str(error)[:120], cooldown_until=cooldown)
    except Exception:
        pass



# --- test / sim sitekeys (free short-circuit, never spend a solve) ---------
# The vendor "always-pass" demo keys + testform.net's own sim keys.
_TEST_SITEKEYS = {
    "6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI",   # google reCAPTCHA v2 test
    "6LeIxAcTAAAAAGG-vFI1TnRWxMZNFuojJ4WifJWe",   # google test secret pair
    "1x00000000000000000000AA",                    # turnstile always-pass (visible)
    "1x00000000000000000000BB",                    # turnstile always-pass (invisible)
    "2x00000000000000000000AB",                    # turnstile always-block
    "3x00000000000000000000FF",                    # turnstile forced-interaction
    "10000000-ffff-ffff-ffff-000000000001",        # hcaptcha always-pass test
    "20000000-ffff-ffff-ffff-000000000002",        # hcaptcha
    "30000000-ffff-ffff-ffff-000000000003",        # hcaptcha
}


def is_test_sitekey(sitekey: str) -> bool:
    if not sitekey:
        return True
    return sitekey in _TEST_SITEKEYS or "-sim-" in sitekey or sitekey.lower().startswith("sim")


# A plausibly-shaped dummy token for presence-gated fixtures. Long enough to
# pass a length check; obviously fake so it can never be mistaken for a real solve.
_TEST_TOKEN = "TESTKEY." + ("0" * 240) + ".SIMULATED-NO-SOLVE"


# --- balance monitor (Phase 4) ---------------------------------------------
# Confirmed endpoints: CapMonster POST getBalance {clientKey}; 2Captcha
# res.php?action=getbalance&key=...&json=1. Both already used ad hoc in the wild.

def balance(provider: str, key: str | None = None, *, timeout: int = 10) -> float | None:
    """Best-effort provider balance in USD (None if unavailable). Never raises."""
    if key is None:
        key = load_keys().get(provider)
    if not key:
        return None
    try:
        if provider == "capmonster":
            r = _post_json("https://api.capmonster.cloud/getBalance",
                           {"clientKey": key}, timeout=timeout)
            bal = r.get("balance")
        elif provider == "twocaptcha":
            r = _get(f"https://2captcha.com/res.php?action=getbalance&key={key}&json=1",
                     timeout=timeout)
            bal = r.get("request") if str(r.get("status")) == "1" else None
        else:
            return None
        return float(bal)
    except Exception:
        return None


def low_balance_alerts(*, threshold: float = LOW_BALANCE_USD, keys: dict | None = None) -> list[dict]:
    """Providers whose balance is under `threshold` USD. Emits a store event each."""
    keys = keys if keys is not None else load_keys()
    out: list[dict] = []
    for prov in ("capmonster", "twocaptcha"):
        if not keys.get(prov):
            continue
        bal = balance(prov, keys[prov])
        if bal is not None and bal < threshold:
            out.append({"provider": prov, "balance": bal})
            try:
                from . import store
                store.event("solver_low_balance", f"{prov} balance {bal} < {threshold}",
                            data={"provider": prov, "balance": bal})
            except Exception:
                pass
    return out


# --- in-page JS ------------------------------------------------------------
# Detect the first captcha widget and read its sitekey. Covers reCAPTCHA v2/v3,
# hCaptcha and Turnstile, by the standard render attributes/classes. Lazy/async
# loaders (Rocket Loader, WP `data-rocket-src`, ads `data-src`) and explicit-render
# setups put the loader URL on a non-`src` attribute, and v3 is commonly loaded
# with no visible widget at all — so we also scan every script's candidate URL
# attributes and, last resort, the presence of a response field.
DETECT_JS = r"""
(() => {
  const pick = (el, attr) => (el && el.getAttribute(attr)) || "";
  // A script's "real" URL may live on a lazy/async loader attribute, not `src`.
  const urls = s => [s.src, s.getAttribute && s.getAttribute('data-rocket-src'),
                     s.getAttribute && s.getAttribute('data-src'),
                     s.getAttribute && s.getAttribute('data-lazy-src')]
                     .filter(Boolean).join(' ');
  const scripts = [...document.scripts];
  // reCAPTCHA (v2 checkbox / invisible): div.g-recaptcha[data-sitekey]
  let el = document.querySelector('.g-recaptcha[data-sitekey], [data-sitekey][class*="g-recaptcha"]');
  if (el) return JSON.stringify({kind:"recaptcha2", sitekey:pick(el,'data-sitekey'),
     invisible: pick(el,'data-size')==='invisible'});
  // reCAPTCHA v3: loaded via api.js?render=KEY, no visible widget
  let s = scripts.find(s => /recaptcha\/api\.js\?.*render=/.test(urls(s)));
  if (s) { const m=(urls(s)).match(/render=([^&\s"']+)/); if(m && m[1]!=='explicit')
     return JSON.stringify({kind:"recaptcha3", sitekey:decodeURIComponent(m[1]), invisible:true,
       action: (document.querySelector('[data-action]')||{}).getAttribute? pick(document.querySelector('[data-action]'),'data-action'):""}); }
  const anySitekey = sel => (document.querySelector(sel)||{}).getAttribute
     ? pick(document.querySelector(sel),'data-sitekey') : "";
  // hCaptcha: .h-captcha[data-sitekey]
  el = document.querySelector('.h-captcha[data-sitekey], [data-sitekey][class*="h-captcha"]');
  if (el) return JSON.stringify({kind:"hcaptcha", sitekey:pick(el,'data-sitekey'), invisible:false});
  // Turnstile: .cf-turnstile[data-sitekey]
  el = document.querySelector('.cf-turnstile[data-sitekey], [data-sitekey][class*="turnstile"]');
  if (el) return JSON.stringify({kind:"turnstile", sitekey:pick(el,'data-sitekey'), invisible:false});
  // --- additive fallbacks (lazy loaders / no widget yet / explicit render) ---
  if (scripts.some(s => /challenges\.cloudflare\.com\/turnstile/.test(urls(s))))
     return JSON.stringify({kind:"turnstile", sitekey:anySitekey('.cf-turnstile[data-sitekey],[data-sitekey][class*="turnstile"]'), invisible:false, via:"script"});
  if (scripts.some(s => /(hcaptcha\.com|js\.hcaptcha\.com)/.test(urls(s))))
     return JSON.stringify({kind:"hcaptcha", sitekey:anySitekey('.h-captcha[data-sitekey],[data-sitekey][class*="h-captcha"]'), invisible:false, via:"script"});
  if (scripts.some(s => /recaptcha\/api\.js/.test(urls(s))) ||
      document.querySelector('textarea[name="g-recaptcha-response"],input[name="g-recaptcha-response"]'))
     return JSON.stringify({kind:"recaptcha2", sitekey:anySitekey('.g-recaptcha[data-sitekey],[data-sitekey][class*="g-recaptcha"]'), invisible:false, via:"script"});
  return JSON.stringify({kind:null});
})()
"""

# Field name per kind that the form submits the token in.
_RESP_FIELD = {
    "recaptcha2": "g-recaptcha-response",
    "recaptcha3": "g-recaptcha-response",
    "hcaptcha": "h-captcha-response",
    "turnstile": "cf-turnstile-response",
}


def inject_js(kind: str, token: str) -> str:
    """JS that writes `token` into the kind's response field (creating a hidden
    input in the form if the field is absent), and fires any data-callback the
    widget declared, so the page behaves as if the user solved it."""
    field = _RESP_FIELD.get(kind, "g-recaptcha-response")
    tok = json.dumps(token)
    fld = json.dumps(field)
    return r"""
(() => {
  const name = %s, token = %s;
  let set = 0;
  document.querySelectorAll('textarea[name="'+name+'"], input[name="'+name+'"]').forEach(e => {
    e.value = token; set++;
  });
  if (!set) {
    const form = document.querySelector('form') || document.body;
    const inp = document.createElement('input');
    inp.type = 'hidden'; inp.name = name; inp.value = token;
    form.appendChild(inp); set++;
  }
  // fire the widget's success callback if one was declared inline
  try {
    const w = document.querySelector('[data-callback]');
    const cb = w && w.getAttribute('data-callback');
    if (cb && typeof window[cb] === 'function') window[cb](token);
  } catch (e) {}
  return JSON.stringify({set, field: name});
})()
""" % (fld, tok)


# --- solvers (stdlib only; blocking) ---------------------------------------

def _post_json(url: str, payload: dict, timeout: int = 30) -> dict:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _get(url: str, timeout: int = 30) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


class SolverError(Exception):
    pass


# CapMonster task type per kind
_CM_TASK = {
    "recaptcha2": "RecaptchaV2TaskProxyless",
    "recaptcha3": "RecaptchaV3TaskProxyless",
    "hcaptcha": "HCaptchaTaskProxyless",
    "turnstile": "TurnstileTaskProxyless",
}


def solve_capmonster(key: str, kind: str, sitekey: str, url: str, *,
                     action: str = "", min_score: float = 0.3,
                     poll_timeout: int = 120) -> str:
    task = {"type": _CM_TASK[kind], "websiteURL": url, "websiteKey": sitekey}
    if kind == "recaptcha3":
        task["minScore"] = min_score
        if action:
            task["pageAction"] = action
    r = _post_json("https://api.capmonster.cloud/createTask", {"clientKey": key, "task": task})
    if r.get("errorId"):
        raise SolverError(f"capmonster create: {r.get('errorCode')} {r.get('errorDescription')}")
    tid = r["taskId"]
    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        time.sleep(3)
        g = _post_json("https://api.capmonster.cloud/getTaskResult",
                       {"clientKey": key, "taskId": tid})
        if g.get("errorId"):
            raise SolverError(f"capmonster result: {g.get('errorCode')}")
        if g.get("status") == "ready":
            sol = g.get("solution", {})
            return sol.get("gRecaptchaResponse") or sol.get("token") or ""
    raise SolverError("capmonster timeout")


_2C_METHOD = {
    "recaptcha2": ("userrecaptcha", "googlekey"),
    "recaptcha3": ("userrecaptcha", "googlekey"),
    "hcaptcha": ("hcaptcha", "sitekey"),
    "turnstile": ("turnstile", "sitekey"),
}


def solve_2captcha(key: str, kind: str, sitekey: str, url: str, *,
                   action: str = "", min_score: float = 0.3,
                   poll_timeout: int = 150) -> str:
    method, keyparam = _2C_METHOD[kind]
    q = {"key": key, "method": method, keyparam: sitekey, "pageurl": url, "json": "1"}
    if kind == "recaptcha3":
        q.update({"version": "v3", "min_score": str(min_score)})
        if action:
            q["action"] = action
    r = _get("https://2captcha.com/in.php?" + urllib.parse.urlencode(q))
    if str(r.get("status")) != "1":
        raise SolverError(f"2captcha in: {r.get('request')}")
    cid = r["request"]
    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        time.sleep(5)
        g = _get(f"https://2captcha.com/res.php?key={key}&action=get&id={cid}&json=1")
        if str(g.get("status")) == "1":
            return g["request"]
        if g.get("request") not in ("CAPCHA_NOT_READY", "CAPTCHA_NOT_READY"):
            raise SolverError(f"2captcha res: {g.get('request')}")
    raise SolverError("2captcha timeout")


_SOLVERS = {"capmonster": solve_capmonster, "twocaptcha": solve_2captcha}

# W6 — LOCAL solver rung (XEvil / CapMonster 2 on the Windows box). Free marginal
# cost + no per-solve bill, so it goes FIRST. Speaks the CapMonster HTTP protocol,
# so it is literally solve_capmonster pointed at a localhost base URL. Only enabled
# when a local URL is configured; failures fall through to the paid providers.
_LOCAL_BASE = {"url": ""}
# Local solvers cover the puzzle types well but v3/Turnstile poorly — still worth
# a first shot at zero cost, so we try local for every kind, then fall through.
_LOCAL_SKIP_KINDS: set[str] = set()


def solve_local(base_url: str, local_key: str, kind: str, sitekey: str, url: str, *,
                action: str = "", min_score: float = 0.3, poll_timeout: int = 120) -> str:
    base = base_url.rstrip("/")
    task = {"type": _CM_TASK[kind], "websiteURL": url, "websiteKey": sitekey}
    if kind == "recaptcha3":
        task["minScore"] = min_score
        if action:
            task["pageAction"] = action
    r = _post_json(base + "/createTask", {"clientKey": local_key, "task": task})
    if r.get("errorId"):
        raise SolverError(f"local create: {r.get('errorCode')} {r.get('errorDescription')}")
    tid = r["taskId"]
    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        time.sleep(2)
        g = _post_json(base + "/getTaskResult", {"clientKey": local_key, "taskId": tid})
        if g.get("errorId"):
            raise SolverError(f"local result: {g.get('errorCode')}")
        if g.get("status") == "ready":
            sol = g.get("solution", {})
            return sol.get("gRecaptchaResponse") or sol.get("token") or ""
    raise SolverError("local timeout")


def _has_local(keys: dict) -> bool:
    return bool(keys.get("local"))


_SOLVERS["local"] = solve_local


def choose_providers(kind: str, keys: dict, strategy: str = "cheapest",
                     rotate_state: list | None = None) -> list[str]:
    """Order the available providers for this solve.

    cheapest -> best *net* cost (price ÷ recent success-rate) first; a provider
                with an open circuit-breaker is pushed to the back (fallback).
    rotate   -> round-robin the starting provider across calls, then fall back
                to the rest. Cost-neutral by call; spreads load across accounts.

    Local (W6) is always first when configured — it is free marginal cost, and its
    failures fall through to the paid providers automatically.
    """
    avail = [p for p in ("capmonster", "twocaptcha") if keys.get(p)]
    if _has_local(keys):
        avail = ["local"] + avail
    if not avail:
        return []
    if strategy == "rotate" and len(avail) > 1:
        i = (rotate_state[0] if rotate_state else 0) % len(avail)
        if rotate_state is not None:
            rotate_state[0] = i + 1
        return avail[i:] + avail[:i]
    # cheapest (default): the free local rung leads; then breaker-closed, net-cost,
    # name — so a local miss still reaches the cheapest healthy paid provider.
    return sorted(avail, key=lambda p: (0 if p == "local" else 1,
                                        1 if _breaker_open(p) else 0,
                                        net_cost(p, kind), p))


@dataclass
class SolveResult:
    token: str
    source: str = ""          # "test-key" | provider name
    provider: str = ""        # which solver produced it ("" for test-key)
    cost: float = 0.0         # estimated USD for this solve
    tried: list = field(default_factory=list)   # [(provider, ok|err-msg)]
    error: str = ""
    browser_first: bool = False   # True = submit tokenless first, solve on retry


def token_for(detect: dict, keys: dict, *, strategy: str = "cheapest",
              rotate_state: list | None = None, poll_timeout: int = 120,
              attempt: int = 0) -> SolveResult:
    """Obtain a token for a detected widget. Free for test sitekeys; otherwise the
    cheapest (or rotated) real solver, with the other as fallback.

    `attempt` drives type-routing: a browser-first kind (v3/Turnstile) returns an
    empty `SolveResult` with `browser_first=True` on attempt 0, so the caller can
    submit tokenless and only come back for a paid solve if the submit is rejected.
    """
    kind = detect.get("kind")
    sitekey = detect.get("sitekey") or ""
    url = detect.get("url") or ""
    if kind not in _RESP_FIELD:
        return SolveResult("", error=f"unknown kind {kind!r}")

    if not should_solve(kind, attempt):
        return SolveResult("", source="browser-first", browser_first=True)

    if is_test_sitekey(sitekey):
        return SolveResult(_TEST_TOKEN, source="test-key")

    order = choose_providers(kind, keys, strategy, rotate_state)
    if not order:
        return SolveResult("", error="no solver key available")

    res = SolveResult("")
    for prov in order:
        t0 = time.time()
        try:
            if prov == "local":
                tok = solve_local(keys["local"], keys.get("local_key", "0"), kind,
                                  sitekey, url, action=detect.get("action", ""),
                                  poll_timeout=poll_timeout)
                cost = 0.0            # free marginal cost
            else:
                tok = _SOLVERS[prov](keys[prov], kind, sitekey, url,
                                     action=detect.get("action", ""),
                                     poll_timeout=poll_timeout)
                cost = est_cost(prov, kind)
            dt = int((time.time() - t0) * 1000)
            if tok:
                res.token, res.source, res.provider = tok, prov, prov
                res.cost = cost
                res.tried.append((prov, "ok"))
                _record_solve(prov, True, dt)
                return res
            res.tried.append((prov, "empty token"))
            _record_solve(prov, False, dt, "empty token")
        except Exception as e:  # noqa: BLE001 — fall through to the next provider
            res.tried.append((prov, str(e)[:120]))
            _record_solve(prov, False, int((time.time() - t0) * 1000), str(e)[:120])
    res.error = "all solvers failed"
    return res
