"""End-to-end lane harness: one tick against a scripted transport.

This is the request-count contract, not a mock of the engine. A fake ``wire``
client records every method+URL, so the tests assert *egress*: a form-bearing
lead costs exactly one GET (the page is fetched once and reused for the POST),
an unarmed tick costs zero POSTs, a dead host behind the prescreen costs no GET,
and the domain-sticky form memory turns a second lead on the same host into one
GET instead of a fresh discovery walk.
"""

import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import wire  # noqa: E402
from gsa_v2 import engine as engine_mod, runner  # noqa: E402

FORM_HTML = b"""<html><body>
  <h1>Contact</h1>
  <form action="/post" method="post">
    <input name="name"><input name="email">
    <textarea name="message"></textarea>
    <button type="submit">Send</button>
  </form>
</body></html>"""

NO_FORM_HTML = b"""<html><body><h1>Home</h1>
  <a href="/contact">Contact us</a></body></html>"""

THANKS = b"<html><body><h2>Thank you</h2><p>Your message was sent.</p></body></html>"


BLANK_HTML = b"<html><body><h1>Nothing here</h1></body></html>"


class FakeClient:
    """Scripted transport: GET routes keyed by path, POST always 'thank you'.

    An unknown path yields ``fallback`` — so a probe swallow can be modelled as a
    dead end without inventing a 404, exactly like a real site whose only contact
    page is the linked one.
    """

    def __init__(self, routes: dict[str, bytes], fallback: bytes = BLANK_HTML):
        self.routes = routes
        self.fallback = fallback
        self.log: list[tuple[str, str]] = []

    def _resp(self, url: str, body: bytes, status: int = 200) -> wire.Response:
        return wire.Response(url=url, status=status,
                             headers=[("content-type", "text/html; charset=utf-8")],
                             body=body, bytes_read=len(body))

    def get(self, url: str, **kw) -> wire.Response:
        self.log.append(("GET", url))
        return self._resp(url, self.routes.get(urlsplit(url).path, self.fallback))

    def send(self, req) -> wire.Response:
        self.log.append((req.method, req.url))
        if req.method == "HEAD":
            return self._resp(req.url, b"")
        return self._resp(req.url, THANKS)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for method, _url in self.log:
            out[method] = out.get(method, 0) + 1
        return out

    def gets(self, needle: str) -> list[str]:
        return [u for m, u in self.log if m == "GET" and needle in u]


def test_form_lead_costs_one_get_plus_one_post(_isolated_db):
    store = _isolated_db
    c = store.create_campaign(name="one")
    store.add_leads(int(c["id"]), [("https://one.example/", {})])
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]
    client = FakeClient({"/": FORM_HTML})

    out = runner.process_campaign(int(c["id"]), store=store,
                                  engine=engine_mod.Engine(client=client),
                                  leads=leads, threads=1, arm=True)

    assert client.counts() == {"GET": 1, "POST": 1}, client.log
    assert client.log[0][0] == "GET"
    assert out.sent == 1
    row = store.get_lead(leads[0]["id"])
    assert row["status"] in ("contacted", "sent")
    # the host's form URL was learned for the next lead
    assert store.form_memory_get("one.example") == "https://one.example/"


def test_unarmed_tick_does_not_post(_isolated_db):
    store = _isolated_db
    c = store.create_campaign(name="dry")
    store.add_leads(int(c["id"]), [("https://dry.example/", {})])
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]
    client = FakeClient({"/": FORM_HTML})

    out = runner.process_campaign(int(c["id"]), store=store,
                                  engine=engine_mod.Engine(client=client),
                                  leads=leads, threads=1, arm=False)

    assert client.counts() == {"GET": 1}
    assert out.captured == 1


def test_dead_host_behind_prescreen_costs_no_get(_isolated_db):
    store = _isolated_db
    c = store.create_campaign(name="dead")
    store.add_leads(int(c["id"]), [("https://no-such-host.invalid/", {})])
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]

    class DeadClient(FakeClient):
        def get(self, url, **kw):
            self.log.append(("GET", url))
            raise wire.TransportError("no such host")

        def send(self, req):
            self.log.append((req.method, req.url))
            raise wire.TransportError("no such host")

    client = DeadClient({})
    runner.process_campaign(int(c["id"]), store=store,
                            engine=engine_mod.Engine(client=client),
                            leads=leads, threads=1, arm=True, prescreen=True)

    # DNS fails in prescreen: no GET, no POST, no HEAD even — the lead is settled
    assert client.counts() == {}, client.log
    row = store.get_lead(leads[0]["id"])
    assert (row["status"], row["last_result"], row["reason"]) == ("skipped", "dead_domain", "dns_fail")
    assert store.cache_get("no-such-host.invalid")["verdict"] == "dead_domain"


def test_landing_without_a_form_follows_one_contact_hop(_isolated_db):
    store = _isolated_db
    c = store.create_campaign(name="hop")
    store.add_leads(int(c["id"]), [("https://hop.example/", {})])
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]
    client = FakeClient({"/": NO_FORM_HTML, "/contact": FORM_HTML})

    runner.process_campaign(int(c["id"]), store=store,
                            engine=engine_mod.Engine(client=client),
                            leads=leads, threads=1, arm=True)

    assert client.counts() == {"GET": 2, "POST": 1}, client.log
    assert client.log[1] == ("GET", "https://hop.example/contact")
    assert store.form_memory_get("hop.example") == "https://hop.example/contact"


def test_second_lead_on_a_host_uses_the_memory_hint(_isolated_db):
    store = _isolated_db
    c = store.create_campaign(name="hint")
    store.add_leads(int(c["id"]), [("https://hint.example/", {})])
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]
    client = FakeClient({"/": NO_FORM_HTML, "/contact": FORM_HTML})
    runner.process_campaign(int(c["id"]), store=store,
                            engine=engine_mod.Engine(client=client),
                            leads=leads, threads=1, arm=True)
    first_walk = client.gets("hint.example")

    # a second lead on the same host starts at the remembered form URL
    client.log.clear()
    store.add_leads(int(c["id"]), [("https://hint.example/about", {})])
    more = [dict(r) for r in store.q(
        "SELECT * FROM leads WHERE campaign_id=? AND url LIKE '%about'", (int(c["id"]),))]
    runner.process_campaign(int(c["id"]), store=store,
                            engine=engine_mod.Engine(client=client),
                            leads=more, threads=1, arm=True)

    assert first_walk == ["https://hint.example/", "https://hint.example/contact"]
    # second tick: the lead's own page, then straight to the remembered form —
    # no fresh probe walk through the landing page and the guess list.
    walked = [u for u in client.gets("hint.example") if u != "https://hint.example/about"]
    assert walked == ["https://hint.example/contact"], client.log
    assert "https://hint.example/" not in walked
    assert client.counts().get("POST") == 1
