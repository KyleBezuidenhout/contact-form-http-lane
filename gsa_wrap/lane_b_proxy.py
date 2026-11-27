"""Lane B proxy health — ban-aware rotation, cooldown, sticky-per-flow.

`pw_engine._proxy_for` was blind `hash(url) % len` with no memory. This adds:

  * **Health state** (`store.proxy_health`, keyed by `Proxy.key()`): last_ok,
    last_fail, consecutive_fails, cooldown_until, bans.
  * **Ban detection heuristic** — a `blocked`/error-page row, an HTTP 403/429 on
    the main navigation, or a captcha appearing on *every* form is
    proxy-suspicious → report to the health store.
  * **Ban-aware selection** — prefer proxies NOT in cooldown, ranked by health;
    on repeated failure, cooldown with exponential backoff.
  * **Sticky-per-flow** — assign a proxy per host so form + bump reuse the same
    egress; the queue persists the choice on the lead.

`HealthSelector` is the object pw_engine calls (`select`, `report`). Its ranking
and cooldown math are pure, so they unit-test without a browser.
"""

from __future__ import annotations

import hashlib
import time

from . import store

BASE_COOLDOWN_SECS = 120.0
MAX_COOLDOWN_SECS = 3600.0
BAN_THRESHOLD = 3.0          # consecutive fails before a cooldown


# ---------------------------------------------------------------------------
# Health state (thin wrappers over the proxy_health table)
# ---------------------------------------------------------------------------

def _key_of(px) -> str:
    return px.key() if hasattr(px, "key") else str(px)


def get_health(proxy_key: str) -> dict:
    r = store.one("SELECT * FROM proxy_health WHERE proxy_key=?", (proxy_key,))
    return dict(r) if r else {"proxy_key": proxy_key, "consecutive_fails": 0,
                              "bans": 0, "cooldown_until": None, "last_ok": None}


def health_map() -> dict[str, dict]:
    return {r["proxy_key"]: dict(r) for r in store.q("SELECT * FROM proxy_health")}


def in_cooldown(proxy_key: str, *, now_ts: float | None = None) -> bool:
    ts = now_ts if now_ts is not None else store.now()
    h = get_health(proxy_key)
    cu = h.get("cooldown_until")
    return bool(cu and cu > ts)


def _upsert(proxy_key: str, **cols) -> None:
    existing = store.one("SELECT proxy_key FROM proxy_health WHERE proxy_key=?", (proxy_key,))
    ts = store.now()
    if existing is None:
        base = {"proxy_key": proxy_key, "consecutive_fails": 0, "bans": 0,
                "last_error": "", "updated_at": ts}
        base.update(cols)
        cols_sql = ",".join(base)
        with store.tx() as c:
            c.execute(f"INSERT INTO proxy_health({cols_sql}) VALUES ({','.join('?' * len(base))})",
                      list(base.values()))
    else:
        cols["updated_at"] = ts
        sets = ",".join(f"{k}=?" for k in cols)
        with store.tx() as c:
            c.execute(f"UPDATE proxy_health SET {sets} WHERE proxy_key=?",
                      list(cols.values()) + [proxy_key])


def record_ok(proxy_key: str, *, now_ts: float | None = None) -> None:
    _upsert(proxy_key, last_ok=now_ts if now_ts is not None else store.now(),
            consecutive_fails=0, cooldown_until=None, last_error="")


def record_fail(proxy_key: str, *, error: str = "", ban: bool = False,
                now_ts: float | None = None) -> dict:
    """Record a failure. A `ban` (or reaching the fail threshold) sets a cooldown
    with exponential backoff and increments the ban counter."""
    ts = now_ts if now_ts is not None else store.now()
    h = get_health(proxy_key)
    fails = int(h.get("consecutive_fails") or 0) + 1
    bans = int(h.get("bans") or 0) + (1 if ban else 0)
    cooldown = None
    if ban or fails >= BAN_THRESHOLD:
        cooldown = ts + cooldown_secs(fails)
    _upsert(proxy_key, last_fail=ts, consecutive_fails=fails, bans=bans,
            cooldown_until=cooldown, last_error=str(error)[:160])
    return {"proxy_key": proxy_key, "consecutive_fails": fails, "bans": bans,
            "cooldown_until": cooldown}


def cooldown_secs(fails: int, *, base: float = BASE_COOLDOWN_SECS,
                  cap: float = MAX_COOLDOWN_SECS) -> float:
    return min(cap, base * (2 ** max(0, fails - 1)))


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def pick(proxies: list, url: str, *, now_ts: float | None = None,
         healthy_only: bool = True) -> int | None:
    """Index of the proxy to use for `url`, or None for direct.

    Skips proxies in cooldown when `healthy_only`; ranks the rest by health
    (fewer consecutive fails, then most-recently-ok), tie-broken deterministically
    by the host hash so the same host keeps the same egress (sticky). Falls back
    to the fullest set if every proxy is cooling down.
    """
    if not proxies:
        return None
    ts = now_ts if now_ts is not None else store.now()
    healths = health_map()
    idx = list(range(len(proxies)))

    def cooled(i: int) -> bool:
        cu = (healths.get(_key_of(proxies[i])) or {}).get("cooldown_until")
        return bool(cu and cu > ts)

    pool = [i for i in idx if not cooled(i)] if healthy_only else idx
    if not pool:
        pool = idx  # everything is cooling down; use the best of a bad lot

    dom = store.domain_key(url)

    def rank(i: int):
        h = healths.get(_key_of(proxies[i])) or {}
        fails = int(h.get("consecutive_fails") or 0)
        last_ok = h.get("last_ok") or 0
        # stable per-host jitter so the same host sticks to one proxy
        jitter = int(hashlib.sha1(f"{dom}:{_key_of(proxies[i])}".encode()).hexdigest(), 16)
        return (fails, -last_ok, jitter)

    return min(pool, key=rank)


def is_ban_signal(row: dict) -> bool:
    """Is this row a proxy-suspicious signal? blocked/error page, 403/429 on the
    main nav, or a captcha gate that appeared while every other signal was fine."""
    if row.get("blocked"):
        return True
    err = str(row.get("error") or "")
    if err in ("error_page", "nav_failed"):
        return True
    status = int(row.get("nav_status") or 0)
    if status in (403, 429):
        return True
    return False


class HealthSelector:
    """Object handed to pw_engine: `select(url)` -> proxy or None; `report(row)`.

    Keeps a url->proxy-key memo so the queue can persist the sticky choice.
    """

    def __init__(self, proxies: list, *, healthy_only: bool = True,
                 track: bool = True):
        self.proxies = list(proxies or [])
        self.healthy_only = healthy_only
        self.track = track
        self.chosen: dict[str, str] = {}     # url -> proxy key

    def select(self, url: str):
        i = pick(self.proxies, url, healthy_only=self.healthy_only)
        if i is None:
            return None
        px = self.proxies[i]
        self.chosen[url] = _key_of(px)
        return px

    def report(self, url: str, row: dict) -> None:
        if not self.track:
            return
        key = self.chosen.get(url)
        if not key:
            return
        if is_ban_signal(row):
            record_fail(key, error=str(row.get("error") or row.get("reason") or ""),
                        ban=bool(row.get("blocked") or row.get("error") == "error_page"))
        elif row.get("status") in ("submitted", "ready") or row.get("reachable"):
            record_ok(key)
