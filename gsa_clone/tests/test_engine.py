"""Behavioural tests that pin the engine to the verified specs.

Run: ``python3 -m pytest tests -q`` from ``gsa_clone/``.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import proxy, status, discovery, forms, simulator, pipeline  # noqa: E402


# --- status model ---------------------------------------------------------

def test_render_known_bits():
    assert status.render(status.SENT) == "message successfully sent"
    assert status.render(status.FAILED_JS) == "failed (JavaScript protected)"
    assert status.render(status.NO_FORM) == "failed (no Contact-Form found)"
    assert status.render(0) == ""


def test_render_unknown_fallthrough():
    assert status.render(0x200) == "N/A"


def test_assemble_is_single_bit_first_wins():
    # sent predicate (index 0) beats everything
    assert status.assemble([1, 1, 1]) == status.SENT
    assert status.assemble([0, 0, 1]) == status.NO_FORM   # predicate 3 -> 0x08
    assert status.assemble([0, 0, 0, 1]) == status.FAILED_JS  # predicate 4 -> 0x100
    assert status.assemble([0, 0, 0, 0, 0, 0, 0]) == 0x00


def test_pre_send_ready_token():
    assert status.pre_send_ready("~6") == "Ready message successfully sent"
    assert status.pre_send_ready("~a") == "Ready contact form successfully found"
    assert status.pre_send_ready("~z") == "~z"          # out of table
    assert status.pre_send_ready("abc") == "abc"


def test_export_filter_and_format():
    assert status.export_checkbox_value("Status - Successfully Sent") == 0x80
    assert status.export_matches(0x80, 0x80)
    assert not status.export_matches(0x80, 0x10)
    assert status.export_format_for(0)["mode"] == "wcf"
    assert status.export_format_for(1)["ext"] == ".csv"
    assert status.export_format_for(5)["default"] is True


# --- discovery ------------------------------------------------------------

def test_normalise_and_asset_filter():
    assert discovery.normalise("//x.com/a", "http://base.com") == "http://x.com/a"
    assert discovery.normalise("www.x.com", "") == "http://www.x.com"
    assert not discovery.keep_asset("http://x.com/a/logo.png")
    assert not discovery.keep_asset("http://x.com/2009/01/02/post")  # blog permalink
    assert discovery.keep_asset("http://x.com/contact")


def test_discover_scores_contact_links():
    html = '<a href="/about">About</a><a href="/contact-us">Contact Us</a>'
    res = discovery.discover(html, "http://site.com")
    urls = [c.url for c in res.candidates]
    assert any("contact" in u for u in urls)
    assert all(c.score > 0 for c in res.candidates)


def test_blogspot_equal():
    # one core is a substring of the other -> mirrors of one blog count equal
    assert discovery.blogspot_equal("http://blog.blogspot.com/x", "http://blogspot.blogspot.com/y")
    assert discovery.blogspot_equal("http://a.blogspot.com/x", "http://a.blogspot.com/y")
    assert not discovery.blogspot_equal("http://alpha.blogspot.com/x", "http://beta.blogspot.com/y")


# --- forms ----------------------------------------------------------------

CONTACT_HTML = """
<form action="/send" method="post">
  <input type="text" name="your-name" id="name">
  <input type="email" name="your-email">
  <textarea name="your-message"></textarea>
  <input type="submit" value="Go">
</form>
"""


def test_forms_parse_and_winner():
    parsed = forms.parse(CONTACT_HTML)
    assert len(parsed) == 1
    win = forms.winner(parsed)
    assert win is not None and win.fields_found > 0


def test_forms_skips_hidden_and_submit():
    html = '<form><input type="hidden" name="hp"><input name="name"><input type="hidden" name="x"></form>'
    win = forms.winner(forms.parse(html))
    assert win is not None


def test_fill_name_special_case():
    c = forms.FormControl("input", "text", "name", "", "", False, False)
    assert forms.fill_values(c, 0, {"first": "Ada", "last": "Lovelace"}) == "Ada Lovelace"


# --- simulator ------------------------------------------------------------

def test_dispatch_matches_known_platforms():
    assert simulator.dispatch('<div class="frm-fluent-form">', "http://x") .platform == "Fluent Forms"
    assert simulator.dispatch('<form class="wpcf7">_wpcf7', "http://x").platform == "Contact Form 7"
    assert simulator.dispatch("no markers here", "http://x") is None
    assert simulator.dispatch('<div class="wpforms-ajax-form">', "http://x").platform == "WPForms fallback"


# --- proxy ----------------------------------------------------------------

def test_proxy_timing_clamps():
    t = proxy.timing({"wait between search": 0, "ban timeout": 1})
    assert t["wait between search"] == 5000
    assert t["ban timeout"] == 600000


def test_rotation_seed_is_host_stable():
    a = proxy.rotation_seed("http://same-host.com/a")
    b = proxy.rotation_seed("http://same-host.com/b?q=1")
    assert a == b  # host-only hashing -> stable per source


def test_proxy_classifier():
    ok, msg = proxy.classify_proxy_result("bad", None, None)
    assert not ok and msg == "Error: No proper URL"
    ok, msg = proxy.classify_proxy_result("http://p:8080", 200, {"HTTP_HOST": "p"})
    assert ok and msg == "Success"


# --- pipeline -------------------------------------------------------------

def test_pipeline_no_form():
    res = pipeline.classify_page("<html><body>hi</body></html>", "http://x")
    assert res.bit in (status.NO_LINKS, status.NO_FORM)


def test_pipeline_form_found_flags_js_when_unmatched():
    res = pipeline.classify_page(CONTACT_HTML, "http://x")
    assert res.bit == status.FAILED_JS  # no platform marker -> JS protected


def test_pipeline_dispatches_platform():
    html = CONTACT_HTML.replace("<form", '<form class="wpforms-ajax-form"')
    res = pipeline.classify_page(html, "http://x")
    assert res.bit == status.FORM_FOUND


def test_assembler_pipeline():
    bit, text = pipeline.status_from_predicates([1, 0, 0])
    assert bit == status.SENT and text == "message successfully sent"
