"""The send gate — "never touch a real business until you say so".

The operator's rule (2026-11-23):

    Testing will NOT submit to real businesses until it is explicitly armed.
    While unarmed it only POSTs to the owned *test* hosts (testform.net) and
    merely CAPTURES the real ones (fetch + find form + fill, no submit).

Why this exists: the outbound lead lists were already contacted by hand through
the legacy GSA app. A stray "Start" that quietly re-fires at every real domain
looks like spam and costs reputation. So the default is **capture**, and a real
send needs a deliberate, per-campaign **arm**.

Model
-----
* ``armed`` (per campaign, column ``campaigns.arm``, default **0**): when true,
  every lead may be submitted. When false, only test hosts are submitted; all
  other leads are captured and parked as ``filled`` / reason ``dryrun`` (so they
  are neither lost nor marked sent) and are re-queued the moment you arm.
* ``test_hosts`` (global, ``state`` key, default ``testform.net``): the owned
  sink. Safe to POST to any time — that is how you get an end-to-end proof
  without touching a customer.

Everything is derived from durable state so the gate is honoured by the tick,
the detached workers, and any ad-hoc drain alike. ``PANEL_ARM=0|1`` overrides
the per-campaign flag (used by tests/CI).
"""

from __future__ import annotations

import os
from typing import Callable

from . import store

# The owned sink. Matched as an exact host or a subdomain of it.
DEFAULT_TEST_HOSTS: tuple[str, ...] = ("testform.net",)


def _parse_hosts(raw: str) -> tuple[str, ...]:
    hosts = tuple(h.strip().lower() for h in (raw or "").split(",") if h.strip())
    return hosts or DEFAULT_TEST_HOSTS


def test_hosts() -> tuple[str, ...]:
    """The hosts we are always allowed to POST to (never a real business)."""
    return _parse_hosts(store.state_get("test_hosts", ""))


def set_test_hosts(hosts: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    raw = ",".join(hosts) if not isinstance(hosts, str) else hosts
    store.state_set("test_hosts", raw.strip())
    return test_hosts()


def is_test_host(url_or_host: str) -> bool:
    """True when a URL/host belongs to the owned test sink (or a subdomain)."""
    dom = store.domain_key(url_or_host) or (url_or_host or "").strip().lower()
    if not dom:
        return False
    return any(dom == h or dom.endswith("." + h) for h in test_hosts())


def campaign_armed(campaign: dict | None) -> bool:
    """Is this campaign cleared to submit to real businesses?

    ``PANEL_ARM`` (0/1) wins so tests never depend on DB state.
    """
    env = (os.environ.get("PANEL_ARM") or "").strip()
    if env in ("0", "1"):
        return env == "1"
    return bool(int((campaign or {}).get("arm") or 0))


def may_post(campaign: dict | None, url: str) -> bool:
    """The per-lead decision: POST this lead, or only capture it?"""
    return campaign_armed(campaign) or is_test_host(url)


def gate_for(campaign: dict | None) -> Callable[[str], bool]:
    """A callable the send runner calls per lead to decide POST vs capture."""
    return lambda url: may_post(campaign, url)


def describe(campaign: dict | None) -> dict:
    """A tiny, UI-friendly state blob for the campaign header / status routes."""
    armed = campaign_armed(campaign)
    return {
        "armed": armed,
        "mode": "live" if armed else "capture",
        "test_hosts": list(test_hosts()),
        "note": ("armed — submits to every lead"
                 if armed else
                 "capture only — submits to test hosts, captures real ones"),
    }


def requeue_captured(campaign_id: int) -> int:
    """On arming, flip this campaign's captured rows back to `pending` so the
    next tick actually submits them. Idempotent; only touches `filled`/`dryrun`
    rows (never a real outcome), so nothing that was truly sent is re-sent."""
    with store.tx() as c:
        n = int(c.execute(
            "UPDATE leads SET status='pending', next_due_at=NULL, reason='' "
            "WHERE campaign_id=? AND status='filled' AND reason='dryrun'",
            (int(campaign_id),),
        ).rowcount)
    if n:
        store.event("arm_requeue", f"{n} captured lead(s) re-queued for sending",
                    campaign_id=int(campaign_id))
    return n
