"""Proxy timing clamps, deterministic rotation seed, validator and the live
rotate/ban/health policy that keeps a large run alive.

Proven from ``spec/proxy-timing.json`` (FUN_00761744 loader, FUN_00593350
Delphi Hash, FUN_007a02d4 validator) plus ``capture/proxy-behaviour.json``
(judge/azenv health endpoints, reuse policy, stop-on-no-proxy).

The binary calls out to four proven primitives and never invents a proxy:

  * ``timing()``        -> clamps (incl. ban timeout = max(10,cfg)*60000 ms)
  * ``rotation_seed()`` -> per-source Delphi hash => stable pseudo-random order
  * ``classify_proxy_result()`` -> azenv result test (200 AND HTTP_HOST)
  * a ban/cooldown table   -> a dead proxy is dropped for ``ban_timeout`` and
                              the next live proxy (by advancing the seeded
                              index) is chosen; the pool is scanned, not
                              hammered, so one dead endpoint can't stall a run.

:class:`ProxyPolicy` is the stateful form of the last two. It is deliberately
process-local and cheap; callers own when to ``test_all`` / ``ban`` / reload.
"""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlsplit

from . import specs

_PX = specs.load("proxy-timing")

# Delphi's Hash() is the classic Bob Jenkins one-at-a-time hash, seeded.
_MASK32 = 0xFFFFFFFF


def delphi_hash(s: str, seed: int = 0) -> int:
    """Bob Jenkins one-at-a-time hash, 32-bit — matches Delphi ``Hash``.

    FUN_00593350 calls System.Hash with the seed from FUN_00761744 (0x9747b28c).
    """
    h = seed & _MASK32
    for ch in s.encode("latin1", "ignore"):
        h = (h + ch) & _MASK32
        h = (h + (h << 10)) & _MASK32
        h ^= h >> 6
    h = (h + (h << 3)) & _MASK32
    h ^= h >> 11
    h = (h + (h << 15)) & _MASK32
    return h


def rotation_seed(config_url: str, seed_constant: int | None = None) -> int:
    """FUN_00761744: hash the HOST if the url has one, else the whole string."""
    seed = seed_constant if seed_constant is not None else int(_PX["rotation_seed"]["seed_constant"], 16)
    host = urlsplit(config_url).netloc
    target = host if host else config_url
    return delphi_hash(target, seed)


def timing(config: dict) -> dict:
    """Clamp config values exactly as FUN_00761744 does (max(floor,cfg)*unit)."""
    out = {}
    for row in _PX["timing_loader"]["config_reads"]:
        cfg = int(config.get(row["key"], 0) or 0)
        out[row["key"]] = max(row["min_clamp"], cfg) * row["unit_ms"]
    return out


def classify_proxy_result(url: str, status: int | None, headers: dict | None) -> tuple[bool, str]:
    """FUN_007a02d4 validator: (ok, message). Message strings match the binary."""
    if not url or "://" not in url:
        return False, "Error: No proper URL"
    if status != 200:
        return False, f"Error: HTTP {status}"
    if not headers or "HTTP_HOST" not in headers:
        return False, "Error: Missing HTTP_HOST"
    return True, "Success"


_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def classify_health(url: str, status: int | None, headers: dict | None,
                    body: str = "") -> tuple[bool, str]:
    """Practical health verdict: the binary rule OR a working IP-echo.

    ``classify_proxy_result`` (HTTP_HOST) is exact but the shipped judge
    endpoints have since dropped that header, so a live proxy would be marked
    dead. This accepts a 200 whose body echoes an IP (proving egress through the
    proxy) as Success too, and still rejects non-200. Captive portals, which
    answer 200 with a portal page carrying no IP, stay rejected.
    """
    if not url or "://" not in url:
        return False, "Error: No proper URL"
    if status != 200:
        return False, f"Error: HTTP {status}"
    if headers and "HTTP_HOST" in headers:
        return True, "Success"
    if _IPV4_RE.search(body or ""):
        return True, "Success (IP echo)"
    return False, "Error: Missing HTTP_HOST"


USER_AGENT = _PX["proxy_validator"]["user_agent"]


def _load_proxy_behaviour() -> dict:
    """The captured proxy playbook (judge endpoints, reuse policy). Soft."""
    try:
        import json
        p = specs.SPEC_DIR.parent / "capture" / "proxy-behaviour.json"
        if p.exists():
            return json.loads(p.read_text())
    except Exception:
        pass
    return {}


# Health endpoints the app ships for "Test Proxies" (capture/proxy-behaviour.json);
# a judge GET that returns 200 with an HTTP_HOST header marks a proxy usable.
_PB = _load_proxy_behaviour()
_HEALTH = _PB.get("proxy_health_test", {}) if _PB else {}
JUDGE_URLS: tuple[str, ...] = tuple(
    [u for u in str(_HEALTH.get("judge_url_list", "")).split(";") if u]
    + [u for u in _HEALTH.get("ip_echo", [])]
) or ("http://httpheader.net/azenv.php", "http://api.ipify.org/?format=raw")


def default_ban_timeout_ms(config: dict | None = None) -> int:
    """The ban window the app applies: max(10, cfg) * 60000 ms (FUN_00761744)."""
    return int(timing(config or {}).get("ban timeout", 10 * 60000))


def proxy_host(proxy: str) -> str:
    """The bare host of a proxy URL, for the per-source rotation seed."""
    if "://" not in proxy:
        return proxy
    return urlsplit(proxy).netloc.rsplit("@", 1)[-1].split(":")[0]


class ProxyPolicy:
    """Rotate proxies per request, ban the dead ones, pick the next live one.

    Mirrors the binary's behaviour with ``reuse_policy`` default false: a proxy
    that fails is dropped for ``ban_timeout`` and the caller advances to the
    next available proxy instead of reusing it. Selection is deterministic per
    target URL (Delphi ``rotation_seed``), so retries hit a *different* proxy
    when the first is banned — and the same proxy when it is healthy.

    Thread-safe: every mutation takes ``_lock`` so a pool shared by N worker
    threads cannot double-issue a slot or corrupt the cooldown table.
    """

    def __init__(self, proxies: list[str], *, seeded: bool = True,
                 ban_timeout_ms: int | None = None, source: str | None = None,
                 stop_on_no_proxy: bool = True):
        self._proxies: list[str] = list(proxies)
        self._seeded = seeded
        self._ban_ms = int(ban_timeout_ms if ban_timeout_ms is not None
                           else default_ban_timeout_ms())
        self._stop_on_no_proxy = bool(stop_on_no_proxy)
        # per-source seed proves rotation is independent of thread order
        self._seed = (rotation_seed(source) if (seeded and source) else
                      int(_PX["rotation_seed"]["seed_constant"], 16))
        self._banned: dict[str, float] = {}   # proxy -> unix ts it becomes usable
        self._dead: set[str] = set()          # permanently dropped (pre-flight test)
        self._lock = threading.RLock()
        self._cursor = 0

    # -- pool shape ---------------------------------------------------------
    def __len__(self) -> int:
        return len(self._proxies)

    @property
    def pool(self) -> list[str]:
        return list(self._proxies)

    def set_pool(self, proxies: list[str]) -> None:
        with self._lock:
            self._proxies = list(proxies)
            self._banned = {p: t for p, t in self._banned.items() if p in self._proxies}
            self._dead &= set(self._proxies)

    # -- health -------------------------------------------------------------
    def is_live(self, proxy: str, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        with self._lock:
            if proxy in self._dead:
                return False
            until = self._banned.get(proxy)
            if until is None:
                return True
            if until <= now:
                del self._banned[proxy]
                return True
            return False

    def ban(self, proxy: str, now: float | None = None, *, permanent: bool = False) -> None:
        """Drop a bad proxy for the ban window (or permanently on a hard test fail)."""
        now = now if now is not None else time.time()
        with self._lock:
            if permanent:
                self._dead.add(proxy)
            else:
                self._banned[proxy] = now + self._ban_ms / 1000.0

    def cooldown_remaining(self, proxy: str, now: float | None = None) -> float:
        now = now if now is not None else time.time()
        with self._lock:
            return max(0.0, self._banned.get(proxy, 0.0) - now)

    def live_count(self, now: float | None = None) -> int:
        now = now if now is not None else time.time()
        return sum(1 for p in self._proxies if self.is_live(p, now))

    # -- selection ----------------------------------------------------------
    def choose(self, url: str, attempt: int = 0, now: float | None = None) -> str | None:
        """The proxy for (url, attempt): a *different* one each retry.

        Deterministic base slot from the Delphi hash of the url's host, then
        ``+attempt`` and wrapping, skipping banned/dead slots. Returns None when
        the pool exists but is entirely banned and ``stop_on_no_proxy`` is set;
        callers may then either pause or fall back to the direct IP.
        """
        if not self._proxies:
            return None
        with self._lock:
            n = len(self._proxies)
            start = (delphi_hash(proxy_host(url), self._seed) + attempt) % n
            base = int(self._seed) % n
            for off in range(n):
                p = self._proxies[(start + off) % n]
                if self.is_live(p, now):
                    return p
            # everything banned: if we may not stop, hand back the least-bad
            if self._stop_on_no_proxy:
                return None
            # smallest cooldown remaining
            return min(self._proxies, key=lambda p: self.cooldown_remaining(p, now))

    def choose_turn(self, now: float | None = None) -> str | None:
        """Round-robin live pick (used when a lead has no stable target seed)."""
        if not self._proxies:
            return None
        with self._lock:
            n = len(self._proxies)
            for off in range(n):
                p = self._proxies[(self._cursor + off) % n]
                if self.is_live(p, now):
                    self._cursor = (self._cursor + off + 1) % n
                    return p
            return None if self._stop_on_no_proxy else self._proxies[self._cursor]

    # -- pre-flight health test (FUN_007a02d4 over the judge list) -----------
    def test_all(self, fetch, *, now: float | None = None,
                 concurrency: int = 20) -> dict:
        """Score every proxy with a judge GET; window-ban the failures.

        ``fetch(proxy)`` -> ``(status, headers, body)`` is supplied by the caller
        (so this stays transport-agnostic and offline-testable). A proxy is kept
        only on a "Success" verdict; a failure is banned for ``ban_timeout`` (not
        permanently) so a momentarily-slow proxy self-heals on the next re-test.
        """
        import concurrent.futures as cf
        now = now if now is not None else time.time()
        ok, bad = 0, 0
        if not self._proxies:
            return {"tested": 0, "ok": 0, "dead": 0}

        def _one(p):
            last = ""
            for judge in JUDGE_URLS:
                try:
                    status, headers, body = fetch(p, judge)
                except Exception as exc:
                    last = str(exc)
                    continue
                good, msg = classify_health(judge, status, headers, body)
                if good:
                    return p, True, msg
                last = msg
            return p, False, last or "unreachable"

        with cf.ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
            for p, good, _msg in ex.map(_one, list(self._proxies)):
                if good:
                    ok += 1
                    with self._lock:
                        self._dead.discard(p)
                        self._banned.pop(p, None)
                else:
                    bad += 1
                    self.ban(p, now)     # window ban: recoverable
        return {"tested": len(self._proxies), "ok": ok, "dead": bad}
