"""Solver router — net-cost provider ordering, circuit-breaker, balance, type-routing.

Phase 6 of the HTTP-lane scale spec. The engine previously called the single
cheapest solver for ANY widget on every lead. This adds:

  * **Type-routing (the cost saver).** reCAPTCHA v3 / Turnstile are *risk scores*,
    not puzzles — a clean HTTP client often passes them with NO token. So on the
    first attempt for those kinds we try the POST tokenless and only pay a solve
    if it is rejected. v2 / hCaptcha (real puzzles) solve up front.
  * **Net-cost ordering.** Providers are ranked by price ÷ success-rate (recent,
    from ``store.solver_health``), not headline price, so a provider that fails
    half the time never wins on price alone.
  * **Circuit-breaker.** A provider whose recent failures cross a threshold is
    skipped for a cooldown and the next provider is used.
  * **Balance.** Best-effort per-provider balance read for a low-balance alert.

Everything degrades gracefully: with no keys, ``solve`` returns (None, None) and
the caller submits tokenless exactly as before.
"""

from __future__ import annotations

import json
import time
import urllib.request

from . import store

# Kinds that usually clear on a clean client without a paid solve — try POST first.
BROWSER_FIRST_KINDS = {"recaptcha_v3", "turnstile", "cloudflare_turnstile", "recaptcha_v2_v3_v3"}

BREAKER_FAILS = 3
BREAKER_COOLDOWN_SECS = 300.0
MIN_SAMPLES = 5.0


def should_solve(kind: str, attempt: int = 0) -> bool:
    """Whether to spend a solve on this attempt for ``kind`` (type-routing)."""
    if kind in ("recaptcha_v3", "turnstile", "cloudflare_turnstile"):
        return attempt > 0            # try the POST tokenless on the first attempt
    return True                       # v2 / hCaptcha / image: real puzzles, solve now


def _providers():
    try:
        from captcha_bypass.solvers import available_solvers
        return available_solvers()
    except Exception:
        return []


def _breaker_open(provider: str, now: float) -> bool:
    h = store.solver_health_get(provider) or {}
    cu = h.get("cooldown_until")
    return bool(cu and cu > now)


def _net_cost(solver) -> float:
    """Price ÷ success-rate proxy for the cheapest kind this solver covers."""
    h = store.solver_health_get(getattr(solver, "name", "?")) or {}
    ok, fail = int(h.get("ok") or 0), int(h.get("fail") or 0)
    rate = (ok / (ok + fail)) if (ok + fail) >= MIN_SAMPLES else 1.0
    base = min(solver.price.values()) if getattr(solver, "price", None) else 999.0
    return base / max(0.05, rate)


def choose_providers(kind: str) -> list:
    """Providers that support ``kind``, breaker-closed first, then net-cheapest."""
    now = store.now()
    cands = [s for s in _providers() if kind in getattr(s, "supports", ())]
    cands.sort(key=lambda s: (1 if _breaker_open(getattr(s, "name", "?"), now) else 0,
                              _net_cost(s)))
    return cands


def _record(solver, ok: bool, elapsed_ms: int, error: str = "") -> None:
    name = getattr(solver, "name", "?")
    h = store.solver_health_get(name) or {}
    fails = int(h.get("fail") or 0) + (0 if ok else 1)
    cooldown = store.now() + BREAKER_COOLDOWN_SECS if (not ok and fails >= BREAKER_FAILS) else None
    store.solver_health_record(name, ok=ok, elapsed_ms=elapsed_ms, error=error,
                               cooldown_until=cooldown)


def solve(kind: str, sitekey: str, url: str) -> tuple[str | None, str | None]:
    """Solve ``kind`` via the best provider; record health; (token, provider)."""
    for s in choose_providers(kind):
        t0 = time.time()
        try:
            tok = s.solve(kind, sitekey, url)
        except Exception as exc:
            _record(s, False, int((time.time() - t0) * 1000), str(exc)[:120])
            continue
        dt = int((time.time() - t0) * 1000)
        if tok:
            _record(s, True, dt)
            store.event("solver_spend", f"solved {kind} via {s.name}",
                        data={"provider": s.name, "kind": kind, "ms": dt,
                              "usd_per_1k": (getattr(s, "price", {}) or {}).get(kind)})
            return tok, s.name
        _record(s, False, dt, "empty token")
    return None, None


def provider_for(kind: str):
    """The solver the router would pick for a kind (for balance checks / display)."""
    provs = choose_providers(kind)
    return provs[0] if provs else None


_BALANCE_URL = {
    "capmonster": ("POST", "https://api.capmonster.cloud/getBalance", "clientKey"),
    "capsolver": ("POST", "https://api.capsolver.com/getBalance", "clientKey"),
    "twocaptcha": ("GET", "https://2captcha.com/res.php?action=getbalance&key={key}&json=1", None),
    "anticaptcha": ("POST", "https://api.anti-captcha.com/getBalance", "clientKey"),
}


def balance(solver, *, timeout: float = 10.0) -> float | None:
    """Best-effort provider balance in USD, or None. Never raises."""
    name = getattr(solver, "name", "?")
    spec = _BALANCE_URL.get(name)
    if not spec:
        return None
    method, url, keyfield = spec
    try:
        if method == "GET":
            req = urllib.request.Request(url.format(key=solver.key))
        else:
            body = json.dumps({keyfield: solver.key}).encode()
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for k in ("balance", "Balance"):
            if k in data:
                return float(data[k])
    except Exception:
        return None
    return None


def low_balance_alerts(*, threshold: float = 1.0) -> list[dict]:
    """Providers currently below ``threshold`` USD (for a panel/health alert)."""
    out: list[dict] = []
    for s in _providers():
        bal = balance(s)
        if bal is not None and bal < threshold:
            out.append({"provider": s.name, "balance": bal})
            store.event("solver_low_balance", f"{s.name} balance {bal} < {threshold}",
                        data={"provider": s.name, "balance": bal})
    return out
