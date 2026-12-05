"""IMAP settle: an `unconfirmed` send is confirmed by mail, not a second POST.

The lane writes a lead-keyed reply-to into the form (``local+<lead_id>@domain``,
see ``gsa_wrap.lane_b_identity.plus_address`` / ``http_lane.per_lead_identity``),
so a message that arrives on that plus-address is delivery proof for exactly that
lead. ``poll`` reads the configured folder (read-only connection; the *message*
is flagged Seen so a second poll does not re-fetch it), matches, and settles the
lead with the row + open send_log + audit event.

Matching is deliberate, and the fallback is conservative:

* a plus-address on the delivered-to/to/cc header is a direct hit — one lead, no
  guessing;
* failing that, the sender's domain is matched against the campaign's eligible
  leads; exactly one match settles, several are `ambiguous` and are left alone
  (a wrong "replied" is worse than a missing one).

Environment (all optional; unconfigured -> a typed no-op):
``SETTLE_IMAP_HOST``, ``SETTLE_IMAP_USER``, ``SETTLE_IMAP_PASS``,
``SETTLE_IMAP_PORT`` (default 993), ``SETTLE_IMAP_SSL`` (default on),
``SETTLE_IMAP_FOLDER`` (default INBOX).

The IMAP layer is injectable (``conn``/``conn_factory``) so all of this is
tested without a server.
"""
from __future__ import annotations

import email
import os
import re

from . import store

# A plus-address the lane minted. The local part before ``+`` is captured too so a
# pool of dotted/underscored mailboxes still matches.
_PLUS_RE = re.compile(r"^[^\s<>@+]+\+(?P<lead>\d+)@", re.I)

# One address out of a header: angle-bracketed or bare.
_ADDR_RE = re.compile(r"<([^<>@\s]+@[^<>\s]+)>|([^\s<>,;:\"]+@[^\s<>,;:\"]+)")

# A lead is settleable while its outcome is still open. `failed` is deliberately
# out: a reply to a host that rejected the POST is not delivery proof.
_ELIGIBLE = ("unconfirmed", "sent")

_DEFAULTS = {"host": "", "user": "", "password": "", "ssl": True, "port": 993,
             "folder": "INBOX"}


def plus_lead_id(address: str) -> int | None:
    """The lead id in ``local+<id>@domain``, or None when there is no tag."""
    m = _PLUS_RE.match((address or "").strip())
    if not m:
        return None
    try:
        return int(m.group("lead"))
    except ValueError:
        return None


def config() -> dict:
    """IMAP settings from the environment (defaults filled in; never None)."""
    ssl = (os.environ.get("SETTLE_IMAP_SSL") or "1").strip().lower() not in ("0", "false", "no")
    try:
        port = int(os.environ.get("SETTLE_IMAP_PORT") or (993 if ssl else 143))
    except ValueError:
        port = 993 if ssl else 143
    return {
        **_DEFAULTS,
        "host": (os.environ.get("SETTLE_IMAP_HOST") or "").strip(),
        "user": (os.environ.get("SETTLE_IMAP_USER") or "").strip(),
        "password": os.environ.get("SETTLE_IMAP_PASS") or "",
        "ssl": ssl,
        "port": port,
        "folder": (os.environ.get("SETTLE_IMAP_FOLDER") or "INBOX").strip() or "INBOX",
    }


def _enabled(cfg: dict) -> bool:
    return bool(cfg.get("host") and cfg.get("user") and cfg.get("password"))


def _connect(cfg: dict):
    import imaplib
    if cfg["ssl"]:
        conn = imaplib.IMAP4_SSL(cfg["host"], cfg["port"])
    else:
        conn = imaplib.IMAP4(cfg["host"], cfg["port"])
    conn.login(cfg["user"], cfg["password"])
    return conn


def _addresses(raw: str) -> list[str]:
    return [m.group(1) or m.group(2) for m in _ADDR_RE.finditer(raw or "")]


def _headers(msg) -> str:
    parts: list[str] = []
    for h in ("Delivered-To", "X-Original-To", "Envelope-To", "To", "Cc"):
        for v in msg.get_all(h) or []:
            parts.append(str(v))
    return "\n".join(parts)


def poll(campaign: int | None = None, *, limit: int = 500, conn=None,
         conn_factory=None, cfg: dict | None = None) -> dict:
    """One scan of the settle mailbox; never raises.

    ``cfg=None`` reads the environment; an explicit (even empty) ``cfg`` is used
    as-is with defaults merged, which is how the tests pin the behaviour.
    """
    out: dict = {"enabled": True, "scanned": 0, "settled": 0, "matched": 0,
                 "ambiguous": 0, "by_status": {}, "errors": []}
    if cfg is None:
        cfg = config()
    cfg = {**_DEFAULTS, **cfg}
    if conn is None and not _enabled(cfg):
        out["enabled"] = False
        out["errors"].append("imap unconfigured (SETTLE_IMAP_HOST/USER/PASS)")
        return out

    opened = conn is None
    try:
        conn = conn or (conn_factory or _connect)(cfg)
    except Exception as exc:                       # login/dns failure, not fatal
        out["errors"].append(f"connect: {type(exc).__name__}: {exc}")
        return out
    try:
        select = getattr(conn, "select", None)
        if select is not None:
            select(cfg["folder"], readonly=True)
        typ, data = conn.search(None, "UNSEEN")
        if typ != "OK":
            out["errors"].append(f"search failed: {typ}")
            return out
        nums = (data[0] or b"").split()
        if limit and len(nums) > limit:
            nums = nums[-limit:]
        for num in nums:
            out["scanned"] += 1
            try:
                typ, body = conn.fetch(num, "(BODY.PEEK[HEADER.FIELDS (TO FROM SUBJECT)])")
            except Exception as exc:
                out["errors"].append(f"fetch {num!r}: {exc}")
                continue
            if typ != "OK" or not body or not isinstance(body[0], tuple):
                continue
            msg = email.message_from_bytes(body[0][1])
            if _consume(msg, campaign, out):
                _mark_seen(conn, num, out)
    except Exception as exc:                       # socket/mailbox error, not fatal
        out["errors"].append(f"{type(exc).__name__}: {exc}")
    finally:
        if opened:
            try:
                conn.logout()
            except Exception:
                pass
    return out


def _consume(msg, campaign: int | None, out: dict) -> bool:
    """Match one message to a lead and settle it. True when it was ours."""
    addrs = _addresses(_headers(msg))
    hits = 0
    for addr in addrs:
        lid = plus_lead_id(addr)
        if lid is None:
            continue
        hits += 1
        if _settle_one(lid, campaign, msg, addr, out):
            out["settled"] += 1
    if hits:
        out["matched"] += 1
        return True

    # No tag: fall back to the sender's domain — a reply comes back from the
    # business you wrote to, so it is matched against the campaign's targets.
    frm = _addresses(str(msg.get("From") or ""))
    if not frm:
        return False
    dom = store.domain_key(frm[0])
    if not dom:
        return False
    rows = [dict(r) for r in store.q(
        "SELECT * FROM leads WHERE domain=? AND status IN (?,?)", (dom, *_ELIGIBLE))]
    if campaign is not None:
        rows = [r for r in rows if int(r["campaign_id"]) == int(campaign)]
    if not rows:
        return False
    if len(rows) > 1:
        out["matched"] += 1
        out["ambiguous"] += 1
        return True
    if _settle_one(int(rows[0]["id"]), campaign, msg, frm[0], out):
        out["settled"] += 1
    out["matched"] += 1
    return True


def _settle_one(lead_id: int, campaign: int | None, msg, addr: str, out: dict) -> bool:
    """Settle one lead iff it is settleable; return True when the row moved."""
    lead = store.one("SELECT * FROM leads WHERE id=?", (int(lead_id),))
    if not lead:
        return False
    lead = dict(lead)
    if campaign is not None and int(lead["campaign_id"]) != int(campaign):
        return False
    prior = str(lead.get("status") or "")
    if prior not in _ELIGIBLE:
        return False

    subject = str(msg.get("Subject") or "")[:200]
    sender = str(msg.get("From") or "")[:200]
    # An unconfirmed 2xx is now *confirmed* by the reply-to it was sent with; a
    # reply to an already-sent lead is the same proof, tagged by its status.
    store.set_lead_status(int(lead_id), "replied",
                          reason="imap_confirm" if prior == "unconfirmed" else "imap_reply",
                          last_result="success_confirmed")
    log = store.log_for_lead(int(lead["campaign_id"]), int(lead_id), queued_only=False)
    if log and str(log.get("result_code")) in ("queued", "unconfirmed"):
        store.confirm_log(int(log["id"]), "success_confirmed",
                          confirm_detail=f"imap to {addr}")
    store.event("settle", f"lead {lead_id} replied (was {prior})",
                campaign_id=int(lead["campaign_id"]),
                data={"lead_id": int(lead_id), "address": addr, "was": prior,
                      "subject": subject, "from": sender})
    out["by_status"][prior] = out["by_status"].get(prior, 0) + 1
    return True


def _mark_seen(conn, num, out: dict) -> None:
    try:
        conn.store(num, "+FLAGS", "(\\Seen)")
    except Exception as exc:
        out["errors"].append(f"flag {num!r}: {exc}")
