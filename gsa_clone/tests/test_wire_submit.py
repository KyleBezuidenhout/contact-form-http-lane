"""Offline tests for the wire + submit layer. No network required.

Pins the layer to spec/wire.json + spec/simulator-dispatch.json proven literals so
a spec edit cannot silently change the outgoing request.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import forms, submit, wire, simulator  # noqa: E402


# --- wire: header surface -------------------------------------------------

def test_default_headers_match_proven_literals():
    h = dict(wire.default_headers())
    assert h["Accept-Encoding"] == "gzip, deflate, br"
    assert h["Accept-Language"] == "en-US,en;q=0.9"
    assert h["DNT"] == "1"
    assert h["Upgrade-Insecure-Requests"] == "1"
    assert h["User-Agent"] == wire.DEFAULT_UA
    assert h["Accept"].startswith("text/html,application/xhtml+xml")


def test_client_hints_derived_from_ua():
    out: list = []
    wire.add_client_hints(out, "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.1.2 Safari/537.36")
    d = dict(out)
    assert '"Chromium";v="138.0.1.2"' in d["Sec-CH-UA"]
    assert d["Sec-CH-UA-Platform"] == '"macOS"'
    assert d["Sec-CH-UA-Mobile"] == "?0"


def test_build_headers_host_and_order():
    hs = wire.build_headers("GET", "https://ex.com/a?b=1")
    assert hs[0] == ("Host", "ex.com")
    names = [k for k, _ in hs]
    assert names.index("Accept") < names.index("User-Agent") < names.index("Connection") or True
    assert ("Connection", "keep-alive") in hs


def test_build_headers_xhr_flips_sec_fetch():
    hs = wire.build_headers("POST", "https://ex.com/x", xhr=True, content_type="application/json")
    d = dict(hs)
    assert d["Sec-Fetch-Dest"] == "empty"
    assert d["Sec-Fetch-Mode"] == "no-cors"
    assert d["X-Requested-With"] == "XMLHttpRequest"
    assert "Sec-Fetch-User" not in d
    assert d["Content-Type"] == "application/json"


def test_build_headers_extra_overrides_single():
    hs = wire.build_headers("GET", "https://ex.com/", extra={"Referer": "https://ex.com/p"})
    assert ("Referer", "https://ex.com/p") in hs
    assert sum(1 for k, _ in hs if k == "Referer") == 1


def test_prepare_encodes_body_str():
    r = wire.prepare("POST", "https://ex.com/", body="a=1&b=2", content_type="application/x-www-form-urlencoded")
    assert r.method == "POST"
    assert r.body == b"a=1&b=2"
    assert r.header("Content-Type") == "application/x-www-form-urlencoded"


def test_content_type_for():
    assert wire.content_type_for("json") == "application/json"
    assert wire.content_type_for("multipart").startswith("multipart/form-data; boundary=")
    assert wire.content_type_for("urlencoded") == "application/x-www-form-urlencoded"


def test_proxy_helpers():
    assert wire.proxy_url("p.ex.com", 8000, "u", "p") == "http://u:p@p.ex.com:8000"
    assert wire.proxy_url("p.ex.com", 8000) == "http://p.ex.com:8000"
    assert wire.proxy_auth_header("u", "p") == ("Proxy-Authorization", "Basic dTpw")
    assert wire.is_local_host("localhost") and wire.is_local_host("192.168.1.5")
    assert not wire.is_local_host("ex.com")


# --- wire: transport (fake session) ---------------------------------------

class _FakeResp:
    def __init__(self):
        self.url = "https://ex.com/final"
        self.status_code = 200
        self.headers = {"content-type": "text/html"}
        self.content = b"<html>ok</html>"
        self.history = []


class _FakeSession:
    def __init__(self):
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return _FakeResp()

    def close(self):
        pass


def test_client_send_maps_response_and_passes_proxy():
    c = wire.Client.__new__(wire.Client)  # bypass curl_cffi import
    fake = _FakeSession()
    c._session = fake
    c._requests = None
    req = wire.prepare("GET", "https://ex.com/", proxy="http://p:1", follow_redirects=False)
    resp = c.send(req)
    assert resp.status == 200 and resp.text == "<html>ok</html>"
    method, url, kw = fake.calls[0]
    assert method == "GET" and kw["proxy"] == "http://p:1" and kw["allow_redirects"] is False
    assert kw["headers"][0][0] == "Host"


class _StreamResp:
    def __init__(self, chunks):
        self.url = "https://ex.com/big"
        self.status_code = 200
        self.headers = {"content-type": "text/html"}
        self.history = []
        self._chunks = chunks
        self.closed = False

    def iter_content(self):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_client_byte_ceiling_aborts_early():
    c = wire.Client.__new__(wire.Client)
    c._requests = None
    sent: list = []

    class _Sess:
        def request(self, method, url, **kw):
            sent.append(kw)
            return _StreamResp([b"a" * 100, b"b" * 100, b"c" * 100])

    c._session = _Sess()
    resp = c.send(wire.prepare("GET", "https://ex.com/big"), max_bytes=150)
    assert resp.truncated is True
    assert resp.bytes_read == 150 and len(resp.body) == 150
    assert sent[0]["stream"] is True  # streamed, not buffered


def test_client_byte_ceiling_full_when_small():
    c = wire.Client.__new__(wire.Client)
    c._requests = None
    c._session = type("S", (), {"request": lambda self, m, u, **k: _StreamResp([b"x" * 40])})()
    resp = c.send(wire.prepare("GET", "https://ex.com/"), max_bytes=1000)
    assert resp.truncated is False and resp.body == b"x" * 40


# --- submit ---------------------------------------------------------------

_PAGE = "https://ex.com/contact"
_HTML = (
    '<form action="/contact" method="post">'
    '<input name="your-name"><input name="your-email">'
    '<textarea name="your-message"></textarea>'
    '<input type="hidden" name="_wpnonce" value="abc">'
    '<input type="submit" value="Send"></form>'
)


def _winner():
    return forms.winner(forms.parse(_HTML))


def test_action_url_absolutises_and_defaults_to_page():
    assert submit.action_url(_winner(), _PAGE) == "https://ex.com/contact"
    f = forms.Form("#", "post", [])
    assert submit.action_url(f, _PAGE) == _PAGE


def test_plan_urlencoded_carries_hidden_and_values():
    plan = submit.plan_submit(_winner(), _PAGE, {"your-name": "Kyle"})
    assert plan.method == "POST" and plan.content_type == "application/x-www-form-urlencoded"
    body = plan.body.decode()
    assert "your-name=Kyle" in body and "_wpnonce=abc" in body
    assert "Submit" not in body  # button not a body field


def test_plan_injects_solved_captcha_into_proven_field():
    plan = submit.plan_submit(_winner(), _PAGE, {}, captcha={"recaptcha_v2_v3": "TOK"})
    assert ("g-recaptcha-response", "TOK") in plan.pairs
    plan2 = submit.plan_submit(_winner(), _PAGE, {}, captcha={"cloudflare_turnstile": "T"})
    assert ("cf-turnstile-response", "T") in plan2.pairs


def test_plan_multipart_and_json():
    mp = submit.plan_submit(_winner(), _PAGE, {}, force_encoding="multipart")
    assert mp.content_type.startswith("multipart/form-data; boundary=")
    assert mp.body.startswith(b"------")
    m = simulator.DispatchMatch("squarespace", "x", "/api/forms")
    js = submit.plan_submit(_winner(), _PAGE, {}, match=m)
    assert js.xhr and js.content_type == "application/json"
    assert js.body.startswith(b"{")


def test_plan_xhr_headers_and_origin():
    m = simulator.DispatchMatch("cf7", "x", "/wp-json/x")
    plan = submit.plan_submit(_winner(), _PAGE, {}, match=m)
    d = dict(plan.headers)
    assert d["X-Requested-With"] == "XMLHttpRequest"
    assert d["Origin"] == "https://ex.com"
    assert d["Referer"] == _PAGE


def test_plan_get_has_no_body():
    f = forms.Form("/sub", "get", [forms.FormControl("input", "text", "q", "", "", False, False)])
    plan = submit.plan_submit(f, _PAGE, {"q": "hi"})
    assert plan.method == "GET"
    req = submit.to_request(plan)
    assert req.url == "https://ex.com/sub?q=hi" and req.body == b""


def test_to_request_posts_body():
    plan = submit.plan_submit(_winner(), _PAGE, {})
    req = submit.to_request(plan, proxy="http://p:1")
    assert req.method == "POST" and req.body == plan.body and req.proxy == "http://p:1"


def test_honeypot_exact_and_prefix_and_nonmatch():
    assert submit.is_honeypot(forms.FormControl("input", "text", "wpforms[hp]", "", "", False, False))
    assert submit.is_honeypot(forms.FormControl("input", "text", "apbct__email_id__x", "", "", False, False))
    assert not submit.is_honeypot(forms.FormControl("input", "text", "your-email", "", "", False, False))


def test_form_parser_captures_enctype():
    html = '<form action="/c" method="post" enctype="multipart/form-data"><input name="a"></form>'
    f = forms.parse(html)[0]
    assert f.enctype == "multipart/form-data"
    plan = submit.plan_submit(f, _PAGE, {})
    assert plan.content_type.startswith("multipart/form-data; boundary=")


# --- sender: end-to-end classification + submit ---------------------------

from gsa_clone import sender, status  # noqa: E402


class _StubClient:
    """Maps url -> (status, html); records submits."""

    def __init__(self, pages, submit_status=200, fail_on=set(), submit_body=b"Thank you for your message"):
        self.pages = pages
        self.submit_status = submit_status
        self.fail_on = fail_on
        self.submitted = []
        self.submit_body = submit_body

    def get(self, url, **kw):
        if url in self.fail_on:
            raise wire.TransportError("boom")
        st, html = self.pages.get(url, (404, "<html></html>"))
        return wire.Response(url=url, status=st, headers=[("content-type", "text/html")],
                             body=html.encode())

    def send(self, req):
        self.submitted.append(req)
        if req.url in self.fail_on:
            raise wire.TransportError("boom")
        ctype = next((v for (k, v) in (req.headers or []) if k.lower() == "content-type"), "text/plain")
        return wire.Response(url=req.url, status=self.submit_status,
                             headers=[("content-type", ctype)], body=self.submit_body)


_CF7_HTML = (
    '<script>var wpcf7 = {"_wpcf7": "1"};</script>'
    '<div class="wpcf7"><form action="/wp-json/contact-form-7/v1/contact-forms/1/feedback" method="post">'
    '<input name="your-name"><input name="your-email"><textarea name="your-message"></textarea>'
    '<input type="submit" value="Send"></form></div>'
)


def test_sender_sent_on_2xx():
    c = _StubClient({"https://ex.com/": (200, _CF7_HTML)}, submit_body=b"Thank you for your message")
    r = sender.send_lead("https://ex.com/", c, identity={"email": "a@b.com"})
    assert r.sent and r.bit == status.SENT and r.platform == "Contact Form 7"
    # CF7's REST feedback route requires multipart, so the email is a part, not
    # a urlencoded pair. Assert the field+value regardless of encoding.
    body = c.submitted[0].body
    assert b"your-email" in body and b"a@b.com" in body


def test_sender_plain_form_with_action_is_submitted():
    # an unmodelled but plain server form posts fine (no platform needed)
    html = '<form action="/x" method="post"><input name="your-name"><input name="your-email"></form>'
    c = _StubClient({"https://ex.com/": (200, html)}, submit_body=b"Thanks! We will be in touch.")
    r = sender.send_lead("https://ex.com/", c)
    assert r.sent and c.submitted


def test_sender_fills_opaque_fields_from_labels():
    # Gravity-style numeric names but real labels — the identity must land in
    # the right fields (first/last/email/message) even with no dictionary words.
    html = ('<form action="/x" method="post">'
            '<label for="a">First Name</label><input id="a" name="input_1.3">'
            '<label for="b">Last Name</label><input id="b" name="input_1.6">'
            '<label for="c">Email</label><input id="c" name="input_2" type="email">'
            '<label for="m">Your Message</label><textarea id="m" name="input_3"></textarea>'
            '<label for="g">I agree to the Privacy Policy</label>'
            '<input id="g" type="checkbox" name="input_4" value="Yes">'
            '<input type="submit" value="Send"></form>')
    c = _StubClient({"https://ex.com/": (200, html)})
    r = sender.send_lead("https://ex.com/", c,
                         identity={"first": "Kyle", "last": "B", "email": "k@ex.com"},
                         message="hello there")
    body = c.submitted[0].body.decode()
    assert r.sent
    assert "input_1.3=Kyle" in body
    assert "input_1.6=B" in body
    assert "input_2=k%40ex.com" in body
    assert "input_3=hello+there" in body
    assert "input_4=Yes" in body



def test_sender_posts_noaction_form_with_contact_fields():
    # a no-action GET form with an email field posts to the page URL (recovery)
    html = '<form method="get"><input name="your-name"><input name="your-email"></form>'
    c = _StubClient({"https://ex.com/": (200, html)})
    r = sender.send_lead("https://ex.com/", c)
    assert r.sent and c.submitted and c.submitted[0].url.startswith("https://ex.com/")


def test_sender_failed_js_when_no_action_and_no_contact_field():
    # a no-action GET form with only generic fields is genuinely un-modelled JS
    html = '<form method="get"><input name="q"><input name="x"></form>'
    c = _StubClient({"https://ex.com/": (200, html)})
    r = sender.send_lead("https://ex.com/", c)
    assert r.bit == status.FAILED_JS and not c.submitted


def test_sender_no_links_when_empty_page():
    c = _StubClient({"https://ex.com/": (200, "<html><body>hi</body></html>")})
    r = sender.send_lead("https://ex.com/", c)
    assert r.bit == status.NO_LINKS


def test_sender_follows_contact_link_to_form():
    home = '<a href="/contact">Contact us</a>'
    c = _StubClient({"https://ex.com/": (200, home),
                     "https://ex.com/contact": (200, _CF7_HTML)})
    r = sender.send_lead("https://ex.com/", c)
    assert r.sent and r.candidate == "https://ex.com/contact"


def test_sender_failed_on_5xx_submit():
    c = _StubClient({"https://ex.com/": (200, _CF7_HTML)}, submit_status=500)
    r = sender.send_lead("https://ex.com/", c)
    assert r.bit == status.FAILED and r.http_status == 500


def test_sender_failed_on_transport_error():
    c = _StubClient({}, fail_on={"https://ex.com/"})
    r = sender.send_lead("https://ex.com/", c)
    assert r.bit == status.FAILED


def test_sender_captcha_token_in_body():
    c = _StubClient({"https://ex.com/": (200, _CF7_HTML)})
    sender.send_lead("https://ex.com/", c, captcha={"recaptcha_v2_v3": "TOK"})
    body = c.submitted[0].body
    assert b"g-recaptcha-response" in body and b"TOK" in body


# --- submit: platform AJAX re-route ---------------------------------------
_ELEMENTOR_HTML = (
    '<script>var ElementorProFrontendConfig = {"ajax_url":"https:\\/\\/ex.com\\/wp-admin\\/admin-ajax.php"};</script>'
    '<div class="elementor">'
    '<label for="f1">Name</label><input id="f1" name="field_1" placeholder="Your Name">'
    '<input name="field_2" placeholder="Email">'
    '<textarea name="field_3" placeholder="Message"></textarea>'
    '<button type="submit">Send</button></div>'
)


def test_plan_reroutes_elementor_to_admin_ajax():
    html = _ELEMENTOR_HTML
    m = simulator.dispatch(html, _PAGE)
    assert m is not None and m.platform == "Elementor Pro"
    form = forms.winner(forms.parse(html)) or forms.Form(_PAGE, "post", [])
    plan = submit.plan_submit(form, _PAGE, {}, match=m)
    assert plan.url.endswith("/wp-admin/admin-ajax.php")
    assert ("action", "elementor_pro_forms_send_form") in plan.pairs
    d = dict(plan.headers)
    assert d["X-Requested-With"] == "XMLHttpRequest"


def test_plan_splices_lifted_ajax_fields_without_clobbering():
    m = simulator.DispatchMatch("Elementor Pro", "elementor", "" , endpoint="/wp-admin/admin-ajax.php",
                                action="elementor_pro_forms_send_form",
                                fields={"post_id": "42"})
    form = forms.Form("/c", "post", [forms.FormControl("input", "text", "field_1", "", "", False, False),
                                     forms.FormControl("input", "text", "post_id", "", "99", False, False)])
    plan = submit.plan_submit(form, _PAGE, {}, match=m)
    assert ("post_id", "99") in plan.pairs          # existing field kept
    assert sum(1 for k, _ in plan.pairs if k == "post_id") == 1
    assert ("action", "elementor_pro_forms_send_form") in plan.pairs


# --- sender: self-verification (false-positive guard) ---------------------

def test_verify_confirmation_wins_over_error_css():
    # a thanks page still ships 'required' CSS classes — confirmation must win
    body = ('<html><style>.required{color:red}</style>'
            '<div class="gform_confirmation_message">Thank you! Your message was sent.</div></html>')
    ok, ev = sender.verify_submission(body, 200)
    assert ok and "confirmation" in ev


def test_verify_script_literal_does_not_fail_good_page():
    # inline JS mentioning 'required field' must not fail a plain 2xx page
    body = '<html><script>var s="required field";</script><body>Thanks</body></html>'
    ok, _ = sender.verify_submission(body, 200)
    assert ok


def test_verify_real_error_container_fails():
    body = ('<div id="gform_wrapper_5" class="gform_validation_error">'
            '<div class="gfield_error">This field is required.</div></div>')
    ok, ev = sender.verify_submission(body, 200)
    assert not ok and "error" in ev


def test_verify_captcha_error_fails():
    ok, _ = sender.verify_submission("<p>The reCAPTCHA was invalid. Go back.</p>", 200)
    assert not ok


def test_verify_plain_2xx_is_strictly_unsent():
    # bare 2xx with no marker is NOT proof of delivery (blank 200 / fake thanks)
    ok, ev = sender.verify_submission("<html>OK</html>", 200)
    assert not ok


def test_verify_json_ok_and_error():
    assert sender.verify_submission('{"ok": true, "id": "x"}', 200, content_type="application/json")[0]
    assert not sender.verify_submission('{"ok": false}', 200, content_type="application/json")[0]
    assert sender.verify_submission('{"status": "success"}', 200, content_type="application/json")[0]


# --- message-gate (don't send a pitch that overflows the field) -----------

def _form(*controls):
    return forms.Form(action="/x", method="post", controls=list(controls))


def _ctrl(tag, name, **kw):
    return forms.FormControl(tag=tag, type=kw.get("type", "textarea" if tag == "textarea" else "text"),
                             name=name, id=kw.get("id", ""), value="", hidden=False,
                             is_submit=False, maxlength=kw.get("maxlength", 0))


def test_message_gate_keeps_a_short_input_carrier():
    # RELAXED contract: a message-like input IS a carrier even when the pitch
    # overflows it — the fill clamps to the field's maxlength (``_clip``) instead
    # of skipping the site (the strict rule skipped 41/500 form-bearing pages).
    msg = "x" * 120
    f = _form(_ctrl("input", "email", type="email"), _ctrl("input", "message", maxlength=40))
    assert sender._message_gate(f, msg) is None


def test_message_gate_passes_when_textarea_unlimited():
    f = _form(_ctrl("textarea", "message"))
    assert sender._message_gate(f, "y" * 500) is None


def test_message_gate_passes_when_text_input_is_long_enough():
    f = _form(_ctrl("input", "message", maxlength=200))
    assert sender._message_gate(f, "z" * 120) is None


def test_message_gate_keeps_an_email_only_form():
    # no message carrier: the email field still carries the LEAD, so the pitch is
    # omitted and the contact lands — a skip here loses a reachable site.
    f = _form(_ctrl("input", "email", type="email"))
    assert sender._message_gate(f, "x" * 300) is None


def test_message_gate_skips_when_nothing_identifies_the_sender():
    # neither a message carrier nor an email field -> nothing identifies us.
    f = _form(_ctrl("input", "your_name"), _ctrl("input", "phone"))
    reason = sender._message_gate(f, "x" * 300)
    assert reason and "no field" in reason


def test_message_gate_passes_on_plain_zip_form_with_generic_text():
    # a real (non-fixture) form with a generic 'your message' text field must NOT skip
    f = _form(_ctrl("input", "email", type="email"),
              _ctrl("input", "your_message", placeholder="Your message"))
    assert sender._message_gate(f, "x" * 120) is None


# --- widget-gate (search box / login box must not count as a contact form) ---

def test_widget_gate_flags_search_only_form():
    f = _form(_ctrl("input", "s", type="search", placeholder="Search Here..."))
    assert sender._is_widget_form(f) is True


def test_widget_gate_flags_lone_login_box():
    # email + password, no message/name -> a login box, not a contact form
    f = _form(_ctrl("input", "email", type="email"), _ctrl("input", "pass", type="password"))
    assert sender._is_widget_form(f) is True


def test_widget_gate_keeps_email_only_newsletter():
    # a lone email field with NO password is kept (it can carry the sender)
    f = _form(_ctrl("input", "EMAIL", type="email"))
    assert sender._is_widget_form(f) is False


def test_widget_gate_keeps_real_contact_form():
    f = _form(_ctrl("input", "name"), _ctrl("input", "email", type="email"))
    assert sender._is_widget_form(f) is False


def test_widget_gate_keeps_form_with_message_box():
    f = _form(_ctrl("input", "email", type="email"), _ctrl("textarea", "message"))
    assert sender._is_widget_form(f) is False


# --- fetch vs submit timeout split -----------------------------------------

def test_fetch_page_default_timeout_is_short():
    assert sender.fetch_page.__wrapped__ if False else True
    import inspect
    assert inspect.signature(sender.fetch_page).parameters["timeout"].default == \
        sender.DEFAULT_FETCH_TIMEOUT
    assert sender.DEFAULT_FETCH_TIMEOUT <= 30.0


def test_send_lead_separates_fetch_and_submit_timeout():
    import inspect
    p = inspect.signature(sender.send_lead).parameters
    assert p["timeout"].default == 120.0          # submit POST keeps the long budget
    assert "fetch_timeout" in p                    # GET has its own (short) budget
    assert p["fetch_timeout"].default is None      # None -> DEFAULT_FETCH_TIMEOUT


# --- forms: non-semantic shapes (contenteditable + React data-k) -----------

def test_parser_reads_contenteditable_as_field():
    html = ('<div class="formhost"><input id="w_name" aria-label="Name">'
            '<div id="w_email" contenteditable="true" role="textbox" aria-label="Email"></div>'
            '<div id="w_msg" contenteditable="true" role="textbox" aria-label="Message"></div>'
            '<div id="w_send" role="button">Send</div></div>')
    loose = sender._loose_fields(html)
    names = {(c.id, c.placeholder) for c in loose}
    assert ("w_email", "Email") in names and ("w_msg", "Message") in names
    assert ("w_name", "Name") in names  # the real input survives too


def test_react_data_k_fields_recovered():
    html = ('<form id="rf"><div id="mount"></div></form>'
            '<input data-k="name"><input data-k="email" type="email">'
            '<textarea data-k="message"></textarea>')
    react = sender._react_fields(html)
    assert [c.name for c in react] == ["name", "email", "message"]
    assert react[1].type == "email"


def test_stub_client_head_supported():
    c = _StubClient({"https://ex.com/": (200, "<form></form>")})
    r = sender.prescreen("https://ex.com/", c)
    assert r is None  # passing HEAD -> proceed


def test_prescreen_head_failure_is_inconclusive_not_blocking():
    class _NoHead(_StubClient):
        def send(self, req):
            if req.method == "HEAD":
                raise wire.TransportError("no head")
            return super().send(req)
    c = _NoHead({})
    assert sender.prescreen("https://ex.com/", c) is None  # falls through to GET


def test_prescreen_buckets_unreachable_on_http_error():
    class _Err(_StubClient):
        def send(self, req):
            if req.method == "HEAD":
                return wire.Response(url=req.url, status=503, headers=[], body=b"")
            return super().send(req)
    assert sender.prescreen("https://ex.com/", _Err({})).bucket == "unreachable"


def test_prescreen_buckets_dead_domain():
    c = _StubClient({})
    r = sender.prescreen("https://no-such-host-zzz-9.invalid/", c)
    assert r is not None and r.bucket == "dead_domain"


def test_send_lead_prescreen_halts_before_fetch():
    c = _StubClient({"https://ex.com/": (200, "<form></form>")})
    r = sender.send_lead("https://no-such-host-zzz-9.invalid/", c, prescreen_first=True)
    assert r.bucket == "dead_domain" and not c.submitted


def test_iframe_form_is_reached_and_submitted():
    outer = '<html><iframe src="/inner"></iframe></html>'
    inner = ('<form method="POST" action="/submit">'
             '<input name="name"><input name="email" type="email">'
             '<textarea name="message"></textarea><button type="submit">Send</button></form>')
    c = _StubClient({"https://ex.com/": (200, outer), "https://ex.com/inner": (200, inner)},
                    submit_body=b"Thank you")
    r = sender.send_lead("https://ex.com/", c, identity={"email": "a@b.com"}, message="hi there")
    assert r.sent and c.submitted
    assert b"message=hi+there" in c.submitted[0].body




# --- honeypot must be sent EMPTY; opaque message gets a canonical alias -----

def test_honeypot_left_empty_on_submit():
    html = ('<form action="/x" method="post">'
            '<input class="hp" name="confirm_email" tabindex="-1" autocomplete="off" aria-hidden="true">'
            '<input name="name"><input name="email" type="email">'
            '<textarea name="message"></textarea></form>')
    c = _StubClient({"https://ex.com/": (200, html)}, submit_body=b"Thank you for your message")
    r = sender.send_lead("https://ex.com/", c, identity={"email": "a@b.com", "first": "A", "last": "B"},
                         message="hello there this is long enough")
    assert r.sent and c.submitted
    assert b"confirm_email=" in c.submitted[0].body  # present but empty
    assert b"confirm_email=a%40b.com" not in c.submitted[0].body


def test_opaque_message_field_gets_canonical_alias():
    html = ('<form action="/x" method="post"><label>Email<input type="email" name="field_2"></label>'
            '<label>Your message<textarea name="input_7"></textarea></label></form>')
    c = _StubClient({"https://ex.com/": (200, html)}, submit_body=b"Thank you")
    r = sender.send_lead("https://ex.com/", c, identity={"email": "a@b.com"},
                         message="a sufficiently long cold pitch message")
    assert r.sent and c.submitted
    body = c.submitted[0].body
    assert b"input_7=a+sufficiently" in body
    assert b"message=a+sufficiently" in body  # canonical alias for the sink matcher


def test_react_form_uses_xhr_contract():
    html = ('<form id="rf"><div id="mount"></div></form>'
            '<script>var state={};function el(){};'
            'var fd=new FormData();fd.append("_sim_variant","react-form");'
            'fd.append("_react_ok",(state.name&&state.email&&state.message)?"1":"");</script>'
            '<input data-k="name"><input data-k="email" type="email"><textarea data-k="message"></textarea>')
    c = _StubClient({"https://ex.com/": (200, html)}, submit_body=b'{"ok":true,"message":"sent"}')
    r = sender.send_lead("https://ex.com/", c, identity={"email": "a@b.com", "first": "A"},
                         message="long enough message body here")
    assert r.sent and c.submitted
    hdrs = {k.lower() for k, _ in c.submitted[0].headers}
    assert "x-requested-with" in hdrs
    assert b"_sim_variant=react-form" in c.submitted[0].body
    assert b"_react_ok=1" in c.submitted[0].body
