"""Lane B identity engine — per-lead identity, sticky mailbox pool, plus-address reply-to.

Reuses the existing identity model: `store.campaign_identity` is the per-field
config (mode `map` -> a `lead_data` column, or `fixed` -> a literal) and
`store.lead_data` holds each lead's values. This module turns those into a
per-lead `pw_engine.Identity` (NOT one global identity for the whole run).

Two additions on top:

  * **Identity pool + sticky assignment.** A campaign may carry a pool of sender
    mailboxes. One is chosen per target by `hash(domain_key(url)) % N` and
    **persisted on the lead** (`lead_data["_sender_mailbox"]`), so a later
    bump/reply reuses the same mailbox for continuity.

  * **Plus-address reply-to.** `reply_to = local+<submission_id>@domain` from the
    assigned mailbox, where `submission_id` is the `send_logs` row id. It is
    written into the form's email field and stored on the send_log for later
    reply attribution.

Pure helpers where possible (assignment, plus-address) so they unit-test without
a browser or DB.
"""

from __future__ import annotations

import hashlib
import json

# NOTE (http-lane standalone): the browser engine (`pw_engine`) is imported
# lazily inside `identity_for_lead` only. The HTTP lane uses only the pure
# helpers below (get_pool / pick_mailbox / plus_address / base_identity), so this
# module imports cleanly without Playwright installed.
from . import store

POOL_KEY = "_sender_mailbox"
REPLY_KEY = "_reply_to"
POOL_STATE_PREFIX = "lane_b.identity_pool."

# Lead-data / config keys that feed a per-lead identity (mirrors Identity.from_dict).
_IDENT_KEYS = ("name", "first", "last", "first name", "last name", "email",
               "message", "subject", "phone", "company")
# A CSV header rarely matches an identity key verbatim ("Company Name", "Website").
# These bind those headers to the slot the form's own field classifier expects, so
# a plain spreadsheet drives the form without a per-campaign mapping row.
_IDENT_ALIASES: dict[str, str] = {
    "company name": "company", "business name": "company", "organisation": "company",
    "organization": "company", "business": "company", "firm": "company",
    "firstname": "first", "given name": "first", "first": "first",
    "lastname": "last", "surname": "last", "family name": "last",
    "e-mail": "email", "email address": "email", "mail": "email",
    "telephone": "phone", "phone number": "phone", "tel": "phone", "mobile": "phone",
    "website url": "website", "web site": "website", "url": "website", "domain": "website",
    "job title": "title", "position": "title",
    "postcode": "zip", "zip code": "zip", "postal code": "zip",
    "full name": "name", "contact name": "name", "your name": "name",
    "city/town": "city", "town": "city",
}


# ---------------------------------------------------------------------------
# Pool storage (per campaign, in scheduler_state as JSON)
# ---------------------------------------------------------------------------

def get_pool(campaign_id: int) -> list[str]:
    raw = store.state_get(f"{POOL_STATE_PREFIX}{campaign_id}", "")
    if not raw:
        return []
    try:
        vals = json.loads(raw)
    except Exception:
        return []
    return [str(v).strip() for v in vals if str(v).strip()]


def set_pool(campaign_id: int, mailboxes: list[str]) -> list[str]:
    clean: list[str] = []
    for m in mailboxes or []:
        m = str(m).strip()
        if m and m not in clean:
            clean.append(m)
    store.state_set(f"{POOL_STATE_PREFIX}{campaign_id}", json.dumps(clean))
    return clean


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def plus_address(mailbox: str, submission_id) -> str:
    """`local+<submission_id>@domain` from a mailbox. A mailbox without `@`
    (or an empty one) is returned unchanged."""
    if not mailbox or "@" not in mailbox:
        return mailbox
    local, _, domain = mailbox.partition("@")
    return f"{local}+{submission_id}@{domain}" if submission_id not in (None, "") else mailbox


def pick_mailbox(pool: list[str], domain: str, *, sticky: str | None = None) -> str:
    """Stickily choose a mailbox for a host key. If `sticky` is already a member
    of the pool it wins (continuity); else deterministic by host hash."""
    if not pool:
        return ""
    if sticky and sticky in pool:
        return sticky
    h = int(hashlib.sha1((domain or "").encode()).hexdigest(), 16)
    return pool[h % len(pool)]


# ---------------------------------------------------------------------------
# Per-lead base identity (campaign config overlaid with the lead's values)
# ---------------------------------------------------------------------------

def _as_dict(x) -> dict:
    try:
        return dict(x)
    except Exception:
        return x if isinstance(x, dict) else {}


def base_identity(campaign_id: int, lead) -> dict:
    """Build a raw identity dict for one lead from the campaign identity config
    overlaid with the lead's own `lead_data`. `map` pulls the lead column,
    `fixed` uses the literal; an unset field falls through to the lead's value."""
    lead = _as_dict(lead)
    fields = dict(lead.get("fields") or {})
    # A raw lead row (not from claim_batch) has no `fields`; load its lead_data.
    if not fields and lead.get("id") is not None:
        try:
            fields = store.lead_data(int(lead["id"]))
        except Exception:
            fields = {}
    out: dict[str, str] = {k: str(fields[k]) for k in _IDENT_KEYS if fields.get(k)}
    # A spreadsheet header ("Company Name", "Website", "E-Mail") rarely matches an
    # identity key verbatim. Bind those to the slot the form's own field
    # classifier fills, without ever overriding an exact-key match.
    low = {str(k).strip().lower(): v for k, v in fields.items()}
    for k in _IDENT_KEYS:
        if not out.get(k) and low.get(k) not in (None, ""):
            out[k] = str(low[k])
    for src, dst in _IDENT_ALIASES.items():
        if not out.get(dst) and low.get(src) not in (None, ""):
            out[dst] = str(low[src])
    try:
        rows = store.list_identity(campaign_id)
    except Exception:
        rows = []
    for r in rows:
        field = str(r.get("field") or "").strip()
        if not field or int(r.get("manual") or 0):
            continue
        mode = str(r.get("mode") or "")
        if mode == "fixed" and str(r.get("value") or "") != "":
            out[field] = str(r["value"])
        elif mode == "map":
            col = str(r.get("column_name") or "").strip()
            if col and col in fields:
                out[field] = str(fields[col])
    # also overlay any identity-named lead_data directly (so a per-lead name/email
    # on the lead is honoured even without a campaign config row)
    for k in _IDENT_KEYS:
        if fields.get(k):
            out.setdefault(k, str(fields[k]))
    return out


def identity_for_lead(campaign_id: int, lead, *,
                      submission_id=None, pool: list[str] | None = None,
                      persist: bool = True) -> pw_engine.Identity:
    """Build a per-lead Identity, applying sticky mailbox + plus-address reply-to.

    With no pool configured this is just the per-lead base identity (still per-lead,
    never a global). With a pool, the assigned mailbox's plus-address becomes the
    submitted email (so the reply routes to a token-specific alias) and the choice
    is persisted on the lead for continuity.
    """
    from . import pw_engine  # browser-lane only; imported lazily (see module note)
    lead = _as_dict(lead)
    base = base_identity(campaign_id, lead)
    dom = store.domain_key(lead.get("url", ""))
    pool = pool if pool is not None else get_pool(campaign_id)

    if pool:
        sticky = (lead.get("fields") or {}).get(POOL_KEY)
        mailbox = pick_mailbox(pool, dom, sticky=sticky)
        if mailbox:
            base["email"] = plus_address(mailbox, submission_id)
            if persist and lead.get("id") is not None:
                store.set_lead_data(int(lead["id"]), POOL_KEY, mailbox)
                store.set_lead_data(int(lead["id"]), REPLY_KEY, base["email"])
    return pw_engine.Identity.from_dict(base)


# ---------------------------------------------------------------------------
# Wire into the queue: pre-log each lead so the plus-address has a submission id
# ---------------------------------------------------------------------------

def prelog(campaign_id: int, lead) -> int:
    """Create the `queued` send_logs row that IS this submission's id, so the
    plus-address can embed it. writeback confirms the same row."""
    lead = _as_dict(lead)
    return store.log_queue(
        campaign_id, int(lead["id"]), step_id=None, variation_id=None,
        subject="", body=str((lead.get("fields") or {}).get("message") or ""),
        raw_line=str(lead.get("url") or ""),
    )
