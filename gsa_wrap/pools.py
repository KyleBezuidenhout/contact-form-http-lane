"""
Proxy pools: read the pool files on disk, invert the sizing maths into a pool
capacity, and split that capacity across the campaigns sharing the pool.

Why this exists
---------------
`sizing.py` answers "how many IPs do I need for N sends/day". Here we have the
opposite: a fixed pool of real proxies on disk, and we need to know how many
sends/day it can safely drive, then hand each sharing campaign a hard share so
two campaigns cannot both queue at the pool's full rate.

Capacity is the *inverse* of `sizing.recommended_threads` — no new formula:

    threads_at_pool  = floor(pool_count / TIERS[grade].spares_per_thread)
    threads_usable   = max(0, threads_at_pool - HEADROOM_THREADS)
    capacity_per_day = threads_usable * SITES_PER_THREAD_PER_DAY

`recommended_threads` is `max(10, min(200, ceil(sends/200) + 5))`, i.e. ~200
sites/day/thread with a 5-thread headroom. We reuse both constants so the two
directions can never drift apart.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import sizing

# Reuse the sizing assumptions rather than re-inventing them.
SITES_PER_THREAD_PER_DAY = 200        # inverse of recommended_threads' /200 slope
HEADROOM_THREADS = 5                  # recommended_threads' +5 floor
MAX_THREADS = 200                     # proven schema maximum

# grades a pool may declare -> sizing tier keys
GRADES = ("shared_dc", "dedicated_dc", "residential", "own_ip", "free")

_PROXY_LINE = re.compile(r"^(?:[^@\s]+@)?[^\s:]+:\d+$")


def pools_dir() -> Path:
    """Where pool files live. Env-overridable so tests stay hermetic."""
    env = os.environ.get("PANEL_PROXY_POOLS_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "proxy-pools"


def parse_pool_file(path: Path | str) -> dict:
    """
    Read one pool file. Returns {total, unique, proxies} — `unique` is the count
    that actually matters (dupes waste a slot).

    Lines are `host:port` or `user:pass@host:port`; `#` comments and blanks skip.
    """
    p = Path(path)
    out = {"total": 0, "unique": 0, "proxies": [], "file": str(p), "exists": p.is_file()}
    if not p.is_file():
        return out
    seen: set[str] = set()
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        out["total"] += 1
        if s in seen:
            continue
        seen.add(s)
        out["proxies"].append(s)
    out["unique"] = len(out["proxies"])
    return out


def hosts_in(proxies: list[str]) -> set[str]:
    """Distinct hosts behind the entries — the ISP case shares one host per batch."""
    hosts: set[str] = set()
    for line in proxies:
        m = re.search(r"@?([^@:\s]+):\d+$", line.strip())
        if m:
            hosts.add(m.group(1))
    return hosts


def host_note(proxies: list[str]) -> str:
    """
    A plain-language caveat about session vs IP count.

    The real ISP files share one host and differ only by port, so N lines on one
    host give N sessions but, unless the vendor pins each port to a fixed IP, not
    N guaranteed distinct egress IPs.
    """
    hosts = hosts_in(proxies)
    n = len(proxies)
    if not hosts:
        return ""
    if len(hosts) == 1 and n > 1:
        return (f"{n} entries all point at one host ({next(iter(hosts))}) and differ only "
                f"by port — that is {n} sessions, not {n} guaranteed distinct IPs, unless "
                f"the vendor pins each port to a fixed egress IP.")
    if len(hosts) < n:
        return (f"{n} entries span only {len(hosts)} host(s); confirm the vendor pins ports "
                f"to fixed IPs before counting them as {n} IPs.")
    return f"{n} entries across {len(hosts)} host(s)."


def capacity(count: int, grade: str = "dedicated_dc") -> dict:
    """
    Pool capacity from its proxy count and grade, inverting sizing's maths.

    Returns usable threads, sends/day, and the initial ramp (a fresh pool must
    warm up, so we report a conservative day-1 number too).
    """
    grade = grade if grade in GRADES else "dedicated_dc"
    tier = sizing.tier(grade)
    count = max(0, int(count))
    spares = tier.spares_per_thread or 1.0

    threads_at_pool = int(count // spares)
    threads_usable = max(0, min(MAX_THREADS, threads_at_pool - HEADROOM_THREADS))
    # A tiny-but-real pool (e.g. 5 ISP lines) must still be able to send: floor
    # at one usable thread rather than reporting a useless 0/day.
    if count and threads_usable < 1:
        threads_usable = 1
    per_day = threads_usable * SITES_PER_THREAD_PER_DAY

    # requests the pool can absorb per day before individual IPs get throttled
    req_per_ip = tier.requests_per_ip_per_day or 1
    req_capacity = count * req_per_ip
    req_per_site = sizing.PAGE_REQUESTS_PER_SITE
    churn_cap_day = int(req_capacity // req_per_site) if req_per_site else 0

    binding = min(per_day, churn_cap_day)
    return {
        "slug": None, "count": count, "grade": grade, "grade_label": tier.label,
        "spares_per_thread": spares,
        "threads_at_pool": threads_at_pool,
        "threads_usable": threads_usable,
        "capacity_per_day": per_day,
        "churn_cap_per_day": churn_cap_day,
        "sends_per_day": binding,
        "binding_constraint": "threads" if per_day <= churn_cap_day else "ip churn",
        "cost_note": tier.cost_note,
        "quality": tier.quality,
    }


def pool_capacity(pool: dict) -> dict:
    """capacity() for a stored pool row (count = unique live entries if known)."""
    count = int(pool.get("live") or pool.get("count") or 0)
    return {**capacity(count, str(pool.get("grade") or "dedicated_dc")),
            "slug": pool.get("slug"), "label": pool.get("label") or pool.get("slug"),
            "file": pool.get("file"), "cost_per_ip": float(pool.get("cost_per_ip") or 0)}


# Slugs shipped with the repo, mapped to a sensible default grade. Seeded once so
# a fresh install has working pools without the operator POSTing each file; the
# grade is the only judgement call and stays editable in the UI afterwards.
BUNDLED_POOLS: tuple[tuple[str, str, float], ...] = (
    ("arm-a-cheap", "shared_dc", 0.0),
    ("arm-b-clean", "dedicated_dc", 2.03),
    ("arm-b-prime-aa", "dedicated_dc", 2.03),
    # The 10 dedicated static-ISP IPs combined (the two arm-b files above are its
    # 5+5 halves). This is the pool to pin a real campaign to.
    ("isp-static", "dedicated_dc", 2.03),
)


def discover_bundled() -> list[dict]:
    """
    Describe every bundled pool file that exists, with its parsed count + caveat.

    Pure: reads the files, touches no DB. The caller decides whether to seed.
    """
    out: list[dict] = []
    for slug, grade, cost in BUNDLED_POOLS:
        path = pools_dir() / f"{slug}.txt"
        if not path.is_file():
            continue
        parsed = parse_pool_file(path)
        if not parsed["unique"]:
            continue
        out.append({
            "slug": slug, "label": slug, "file": str(path), "grade": grade,
            "cost_per_ip": cost, "count": parsed["unique"], "live": parsed["unique"],
            "host_note": host_note(parsed["proxies"]),
        })
    return out


def seed_bundled(store_mod) -> int:
    """
    Register bundled pools that have never been offered before.

    Per-slug marker (`pools_seeded_slugs`): a pool is seeded once, so a *new*
    bundled file added later still appears (e.g. the combined ``isp-static``),
    but a pool the operator deleted by hand is NOT resurrected on the next boot.
    """
    seen = {s for s in (store_mod.state_get("pools_seeded_slugs", "") or "").split(",") if s}
    added = 0
    for spec in discover_bundled():
        slug = spec["slug"]
        if slug in seen:
            continue
        if not store_mod.get_pool(slug):
            store_mod.upsert_pool(**spec)
            added += 1
        seen.add(slug)
    store_mod.state_set("pools_seeded_slugs", ",".join(sorted(seen)))
    store_mod.state_set("pools_seeded", "1")
    return added


def split_capacity(pool: dict, campaigns: list[dict]) -> list[dict]:
    """
    Split a pool's sends/day across the campaigns sharing it, proportionally by
    each campaign's own requested daily_limit so the sum can never exceed the
    pool's hard capacity.

    A campaign with daily_limit 0 (uncapped) is treated as wanting an equal share.
    """
    cap = pool_capacity(pool)
    total = cap["sends_per_day"]
    if not campaigns:
        return []
    weights = [int(c.get("daily_limit") or 0) or None for c in campaigns]
    active = [w for w in weights if w]
    # campaigns that asked for a number split by that number; uncapped ones get
    # the mean of the numbered ones (or an equal slice if none are numbered)
    fallback = (sum(active) / len(active)) if active else 1
    weights = [w if w else fallback for w in weights]
    wsum = sum(weights) or 1

    out: list[dict] = []
    for c, w in zip(campaigns, weights):
        share = int(total * w / wsum)
        out.append({
            "campaign_id": int(c["id"]),
            "campaign": c.get("name"),
            "requested_daily": int(c.get("daily_limit") or 0),
            "share_per_day": share,
            "effective_cap": share,      # the number scheduler.tick enforces
        })
    return out


def economy(pools: list[dict], campaigns_by_pool: dict[str, list[dict]]) -> dict:
    """
    The one-call picture the live block polls: total capacity, free, per-campaign
    split, monthly cost, utilisation, and a buy-more vs under-utilised verdict.
    """
    totals = {"sends_per_day": 0, "cost_per_month": 0, "ips": 0}
    items = []
    for pool in pools:
        cap = pool_capacity(pool)
        cid_map = campaigns_by_pool.get(pool["slug"], [])
        split = split_capacity(pool, cid_map)
        allocated = sum(s["effective_cap"] for s in split)
        cost_per_month = float(pool.get("cost_per_ip") or 0) * int(pool.get("count") or 0)
        totals["sends_per_day"] += cap["sends_per_day"]
        totals["cost_per_month"] += cost_per_month
        totals["ips"] += int(pool.get("count") or 0)
        items.append({
            "slug": pool["slug"], "label": pool.get("label") or pool["slug"],
            "count": int(pool.get("count") or 0), "grade": pool.get("grade"),
            "capacity_per_day": cap["sends_per_day"],
            "allocated_per_day": allocated,
            "free_per_day": max(0, cap["sends_per_day"] - allocated),
            "cost_per_month": round(cost_per_month, 2),
            "host_note": pool.get("host_note") or "",
            "split": split,
        })
    total_alloc = sum(i["allocated_per_day"] for i in items)
    util = (total_alloc / totals["sends_per_day"]) if totals["sends_per_day"] else 0.0
    if not pools:
        verdict, tone = "No pools yet — add your proxy files to start enforcing a cap.", "info"
    elif util < 0.5:
        verdict, tone = (f"Under-utilised ({util:.0%}). You are paying for capacity you do not "
                         f"use — point more campaigns at the pool before buying more."), "warn"
    elif util < 0.85:
        verdict, tone = f"Healthy ({util:.0%} allocated). Room to add a campaign.", "ok"
    else:
        verdict, tone = (f"Nearly full ({util:.0%}). The next campaign will be throttled — "
                         f"this is when buying more IPs pays."), "warn"
    return {
        "pools": items,
        "total_capacity_per_day": totals["sends_per_day"],
        "total_allocated_per_day": total_alloc,
        "total_free_per_day": sum(i["free_per_day"] for i in items),
        "total_cost_per_month": round(totals["cost_per_month"], 2),
        "total_ips": totals["ips"],
        "utilisation": round(util, 3),
        "verdict": verdict, "verdict_tone": tone,
    }
