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
from urllib.parse import parse_qs, urlsplit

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

# A contact form carrying a company and a subject box: what the copy has to land
# in for the lane to be usable at all (the operator's CSV supplies the company).
FORM_HTML_FULL = b"""<html><body>
  <h1>Contact</h1>
  <form action="/post" method="post">
    <input name="name"><input name="email"><input name="company">
    <input name="subject"><textarea name="message"></textarea>
    <button type="submit">Send</button>
  </form>
</body></html>"""


class FakeClient:
    """Scripted transport: GET routes keyed by path, POST always 'thank you'.

    An unknown path yields ``fallback`` — so a probe swallow can be modelled as a
    dead end without inventing a 404, exactly like a real site whose only contact
    page is the linked one.
    """

    def __init__(self, routes: dict[str, bytes], fallback: bytes = BLANK_HTML,
                 post_body=None, post_raises: bool = False):
        self.routes = routes
        self.fallback = fallback
        self.post_body = post_body
        self.post_raises = post_raises
        self.log: list[tuple[str, str]] = []
        self.posts: list[bytes] = []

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
        self.posts.append(req.body or b"")
        if self.post_raises:
            raise wire.TransportError("post boom")
        body = self.post_body if self.post_body is not None else THANKS
        return self._resp(req.url, body)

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


def test_subject_and_company_column_reach_the_wire(_isolated_db, tmp_path):
    """The operator's flow end to end: a company+website CSV, the copy attached
    by the CLI, one armed tick. The POST carries the company out of the CSV and
    the rendered subject line, and the send log keeps the rendered pair."""
    import run_http_lane

    csv_path = tmp_path / "leads.csv"
    csv_path.write_text("Company Name,Website\nAcme Widgets,https://acme.example/\n",
                        encoding="utf-8")
    run_http_lane.main(["create", "--name", "copy-e2e",
                        "--subject", "Question about %company%",
                        "--body", "{Hi|Hello} %company% - {quick question|just a note}."])
    run_http_lane.main(["import", "--campaign", "copy-e2e", "--csv", str(csv_path)])

    store = _isolated_db
    c = store.get_campaign("copy-e2e")
    leads = [dict(r) for r in store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))]
    assert store.lead_data(int(leads[0]["id"]))["Company Name"] == "Acme Widgets"
    client = FakeClient({"/": FORM_HTML_FULL})

    runner.process_campaign(int(c["id"]), store=store,
                            engine=engine_mod.Engine(client=client),
                            leads=leads, threads=1, arm=True)

    assert client.counts() == {"GET": 1, "POST": 1}, client.log
    fields = parse_qs(client.posts[0].decode("utf-8"))
    assert fields["company"] == ["Acme Widgets"]
    assert fields["subject"] == ["Question about Acme Widgets"]
    body = fields["message"][0]
    assert body.startswith(("Hi", "Hello")) and "Acme Widgets" in body
    assert "%company%" not in body and "{" not in body
    log = store.log_for_lead(int(c["id"]), int(leads[0]["id"]), queued_only=False)
    assert (log["rendered_subject"], log["rendered_body"]) == ("Question about Acme Widgets", body)


def test_a_guessable_message_column_prefers_message_over_email(_isolated_db, tmp_path):
    """When the CSV names no `Message`, the guess walks the header table in a
    fixed order: `Body` wins over `Email`, which some exports mean as the pitch."""
    import run_http_lane

    csv_path = tmp_path / "leads.csv"
    csv_path.write_text(
        "Company Name,Website,Body,Email\n"
        "Acme,https://acme.example/,Do you handle returns?,hi@acme.example\n",
        encoding="utf-8")
    run_http_lane.main(["create", "--name", "cols"])
    run_http_lane.main(["import", "--campaign", "cols", "--csv", str(csv_path)])

    store = _isolated_db
    c = store.get_campaign("cols")
    lead = dict(store.q("SELECT * FROM leads WHERE campaign_id=?", (int(c["id"]),))[0])
    from gsa_wrap import http_lane

    ident = http_lane.per_lead_identity(int(c["id"]), lead)
    assert ident["message"] == "Do you handle returns?"
    # the Email column still feeds the identity's contact field
    assert ident["email"] == "hi@acme.example"
    assert ident["company"] == "Acme"


def _drive_until_settled(store, cid, client, lead, rounds=5):
    """Tick the same lead until it stops being retryable; return the last row."""
    for _ in range(rounds):
        runner.process_campaign(cid, store=store,
                                engine=engine_mod.Engine(client=client),
                                leads=[lead], threads=1, arm=True)
        lead = dict(store.get_lead(lead["id"]))
        if lead["status"] != "pending":
            break
    return lead


def test_form_verdict_retries_once_then_fails(_isolated_db):
    """A form that answers 200 + a verdict against us is POSTed ONE extra time.

    The fields are identical on a re-POST, so the third attempt is how one lead
    ends up as three copies of the same message in the business's inbox.
    """
    store = _isolated_db
    c = store.create_campaign(name="verdict")
    cid = int(c["id"])
    store.add_leads(cid, [("https://verdict.example/", {})])
    lead = dict(store.q("SELECT * FROM leads WHERE campaign_id=?", (cid,))[0])
    client = FakeClient({"/": FORM_HTML}, post_body=b'{"ok":false}')

    lead = _drive_until_settled(store, cid, client, lead)

    assert client.counts().get("POST") == 2, client.log
    assert lead["status"] == "failed"
    assert lead["last_result"] == "validation_reject"


def test_transport_failure_keeps_the_full_ladder(_isolated_db):
    """A POST that never landed the body keeps retrying to max_attempts (3):
    a different proxy genuinely changes a transport failure."""
    store = _isolated_db
    c = store.create_campaign(name="transport")
    cid = int(c["id"])
    store.add_leads(cid, [("https://transport.example/", {})])
    lead = dict(store.q("SELECT * FROM leads WHERE campaign_id=?", (cid,))[0])
    client = FakeClient({"/": FORM_HTML}, post_raises=True)

    lead = _drive_until_settled(store, cid, client, lead)

    assert client.counts().get("POST") == 3, client.log
    assert lead["status"] == "failed"

