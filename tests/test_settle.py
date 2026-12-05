"""IMAP settle: an `unconfirmed` send is confirmed by mail, not a second POST.

The lane writes `local+<lead_id>@domain` into the form (REPLY_KEY). These tests
drive `settle.poll` with a fake IMAP connection and assert the row, its open
send_log and the audit trail — plus that an ambiguous or unconfigured poll is a
no-op rather than an error.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_wrap import settle, store  # noqa: E402


class FakeIMAP:
    def __init__(self, headers: list[bytes]):
        self._headers = headers
        self.seen: list[int] = []
        self.searches: list[str] = []

    def search(self, charset, criterion):
        self.searches.append(criterion)
        nums = b" ".join(str(i + 1).encode() for i in range(len(self._headers)))
        return ("OK", [nums])

    def fetch(self, num, spec):
        raw = self._headers[int(num) - 1]
        return ("OK", [(b"1 (BODY[HEADER.FIELDS (TO FROM SUBJECT)] {0}", raw)])

    def store(self, num, flag, value):
        self.seen.append(int(num))
        return ("OK", [])


def _lead(campaign, url, status, with_log=False):
    store.add_leads(int(campaign["id"]), [(url, {})])
    lead = store.one("SELECT * FROM leads WHERE url=?", (url,))
    lead = dict(lead)
    store.set_lead_status(lead["id"], status)
    if with_log:
        log_id = store.log_queue(int(campaign["id"]), lead["id"], step_id=None,
                                 variation_id=None, subject="s", body="b", raw_line=url)
        store.confirm_log(log_id, status)
    return {**lead, "status": status}


def _msg(to: str, frm: str, subject: str = "Re: hi") -> bytes:
    return (f"Delivered-To: {to}\r\nTo: {to}\r\nFrom: {frm}\r\n"
            f"Subject: {subject}\r\n\r\n").encode()


def test_plus_lead_id():
    assert settle.plus_lead_id("box+42@send.example") == 42
    assert settle.plus_lead_id("box@send.example") is None
    assert settle.plus_lead_id("") is None


def test_plus_address_confirms_unconfirmed(campaign):
    lead = _lead(campaign, "https://a.com/", "unconfirmed", with_log=True)
    conn = FakeIMAP([_msg("box+%d@send.example" % lead["id"], "hi@a.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]))

    assert (out["scanned"], out["settled"], out["matched"]) == (1, 1, 1)
    row = store.get_lead(lead["id"])
    assert row["status"] == "replied"
    assert row["reason"] == "imap_confirm"
    assert row["last_result"] == "success_confirmed"
    # the open send_log is closed with the proof, not left reading `unconfirmed`
    entry = store.log_for_lead(int(campaign["id"]), lead["id"], queued_only=False)
    assert entry["result_code"] == "success_confirmed"
    assert "box+%d@send.example" % lead["id"] in (entry["confirm_detail"] or "")
    kinds = [r["kind"] for r in store.q("SELECT kind FROM events")]
    assert "settle" in kinds
    assert conn.seen == [1]  # marked seen -> not re-scanned next poll


def test_reply_to_a_sent_lead(campaign):
    lead = _lead(campaign, "https://b.com/", "sent")
    conn = FakeIMAP([_msg("box+%d@send.example" % lead["id"], "human@b.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]))

    assert out["settled"] == 1
    assert out["by_status"] == {"sent": 1}
    row = store.get_lead(lead["id"])
    assert (row["status"], row["reason"]) == ("replied", "imap_reply")


def test_domain_fallback_when_no_plus(campaign):
    lead = _lead(campaign, "https://c.com/", "unconfirmed")
    conn = FakeIMAP([_msg("box@send.example", "person@c.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]))

    assert out["settled"] == 1
    assert store.get_lead(lead["id"])["status"] == "replied"


def test_ambiguous_domain_is_not_settled(campaign):
    _lead(campaign, "https://d.com/one", "unconfirmed")
    _lead(campaign, "https://d.com/two", "unconfirmed")
    conn = FakeIMAP([_msg("box@send.example", "person@d.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]))

    assert (out["settled"], out["ambiguous"]) == (0, 1)


def test_unrelated_mail_and_terminal_leads_untouched(campaign):
    _lead(campaign, "https://e.com/", "failed")
    conn = FakeIMAP([_msg("box@send.example", "person@e.com"), _msg("x@y.com", "z@q.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]))

    assert out["settled"] == 0
    assert out["scanned"] == 2


def test_limit_bounds_the_scan(campaign):
    lead = _lead(campaign, "https://f.com/", "unconfirmed")
    conn = FakeIMAP([_msg("box+%d@send.example" % lead["id"], "a@f.com"),
                     _msg("box+%d@send.example" % lead["id"], "a@f.com")])

    out = settle.poll(conn=conn, cfg={}, campaign=int(campaign["id"]), limit=1)

    assert out["scanned"] == 1


def test_unconfigured_is_a_noop(monkeypatch):
    for k in ("SETTLE_IMAP_HOST", "SETTLE_IMAP_USER", "SETTLE_IMAP_PASS",
              "SETTLE_IMAP_PORT", "SETTLE_IMAP_SSL", "SETTLE_IMAP_FOLDER"):
        monkeypatch.delenv(k, raising=False)
    out = settle.poll()
    assert out["enabled"] is False
    assert out["settled"] == 0
    assert out["errors"]


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("SETTLE_IMAP_HOST", "imap.example")
    monkeypatch.setenv("SETTLE_IMAP_USER", "u")
    monkeypatch.setenv("SETTLE_IMAP_PASS", "p")
    monkeypatch.delenv("SETTLE_IMAP_PORT", raising=False)
    cfg = settle.config()
    assert cfg["ssl"] is True and cfg["port"] == 993 and cfg["folder"] == "INBOX"
