"""A reclaimed lead must be due on *every* path, not just the one that made it.

Crash recovery (`http_lane.reclaim_stale`) is the only producer of `retry`, and
the plain due-queue read (`store.due_leads`, used by the scheduler and by
`runner.process_campaign` when the caller injects no leads) used to filter on
`status='pending'` alone — so a lead orphaned by a crash was visible to the HTTP
lane's `claim_batch` and invisible to the scheduler, i.e. stranded in `retry`
forever. Both reads share `store.DUE_STATUSES`; these tests pin that.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_wrap import http_lane, store  # noqa: E402


def _lead(campaign) -> dict:
    store.add_leads(int(campaign["id"]), [("https://retry.example/", {})])
    return store.q("SELECT * FROM leads WHERE campaign_id=?", (int(campaign["id"]),))[0]


def test_reclaimed_lead_is_due_on_both_paths(campaign):
    lead = _lead(campaign)
    ts = store.now()
    store.set_lead_status(int(lead["id"]), "in_flight", claimed_at=ts)

    assert http_lane.reclaim_stale(campaign_id=int(campaign["id"]), now_ts=ts + 1000) == 1
    row = store.one("SELECT status FROM leads WHERE id=?", (int(lead["id"]),))
    assert row["status"] == "retry"

    due = ts + 1000
    assert [r["id"] for r in store.due_leads(int(campaign["id"]), limit=10, now_ts=due)] \
        == [int(lead["id"])]
    claimed = http_lane.claim_batch(int(campaign["id"]), 10, now_ts=due)
    assert [c["id"] for c in claimed] == [int(lead["id"])]


def test_claim_never_exceeds_limit_with_cached_dead_hosts(campaign):
    """Cached-dead rows are claimed *and settled* in the same tick; they used to
    slip past the `limit` check while a per-domain cap forced an over-scan."""
    store.add_leads(int(campaign["id"]), [(f"https://d{i}.example/", {}) for i in range(20)])
    ts = store.now()
    for i in range(12):
        store.cache_set(f"d{i}.example", "dead_domain", now_ts=ts)

    claimed = http_lane.claim_batch(int(campaign["id"]), 5, now_ts=ts, skip_cached=False)
    assert len(claimed) == 5

    claimed = http_lane.claim_batch(int(campaign["id"]), 5, now_ts=ts)
    assert len(claimed) == 5
    assert all(c["id"] for c in claimed)
