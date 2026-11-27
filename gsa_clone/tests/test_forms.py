"""Tests for the form parser's strict winner rule and its contact fallback."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import forms  # noqa: E402


def _f(html):
    return forms.winner(forms.parse(html))


def test_strict_rule_still_wins_on_named_form():
    html = ('<form action="/c"><input name="your-name">'
            '<input name="your-email"><textarea name="your-message"></textarea>'
            '<input type="submit"></form>')
    w = _f(html)
    assert w is not None and w.fields_found > 0


def test_fallback_picks_opaque_id_contact_form():
    # Gravity-style: numeric ids, no dictionary words, but a textarea + email.
    html = ('<form action="/c"><input name="input_1.3" type="text">'
            '<input name="input_2" type="email"><textarea name="input_3"></textarea>'
            '<input type="submit"></form>')
    w = _f(html)
    assert w is not None and w.has_memo and w.fields_found == 0


def test_fallback_skips_lone_search_box():
    html = '<form action="/s"><input name="s" type="text"></form>'
    assert _f(html) is None
    # two text-like fields (newsletter/custom) now qualify
    html2 = ('<form action="/n"><input name="q" type="text">'
             '<input name="e" type="email"></form>')
    assert _f(html2) is not None


def test_fallback_rejects_checkbox_consent_form():
    html = ('<form><input type="checkbox" name="marketing">'
            '<input type="checkbox" name="analytics">'
            '<input type="checkbox" name="personalization"></form>')
    assert _f(html) is None


def test_fallback_recovers_opaque_id_custom_form():
    # coreworks-style: generic field_N ids, several text inputs, no labels
    html = ('<form action="/service_v3/form/submit" method="post">'
            '<input name="f_2"><input name="field_1-1"><input name="field_1-2">'
            '<input name="field_4"><input type="submit"></form>')
    w = _f(html)
    assert w is not None and w.action.endswith("/submit")


def test_strict_beats_fallback_when_both_present():
    html = ('<form action="/search"><input name="s"></form>'
            '<form action="/c"><input name="in_1"><textarea name="in_2"></textarea>'
            '<input type="submit"></form>')
    w = _f(html)
    # the contact form (textarea) is chosen, not the search box
    assert w is not None and w.has_memo


def test_parser_captures_label_and_placeholder():
    html = ('<form action="/c"><label for="n">Your Name</label>'
            '<input id="n" name="input_1.3" placeholder="Jane Doe">'
            '<input name="input_2" placeholder="you@company.com"></form>')
    w = _f(html)
    by_id = {c.id: c for c in w.controls}
    assert by_id["n"].label == "Your Name"
    assert by_id["n"].placeholder == "Jane Doe"


def test_classify_hint_maps_opaque_fields_by_label():
    html = ('<form action="/c">'
            '<label for="a">First Name</label><input id="a" name="input_1.3">'
            '<label for="b">Last Name</label><input id="b" name="input_1.6">'
            '<input id="c" name="input_2" placeholder="Email Address">'
            '<textarea id="m" name="input_3" placeholder="Your message"></textarea>'
            '</form>')
    w = _f(html)
    slots = {c.id: forms.classify_hint(c) for c in w.controls}
    assert slots["a"] == "first"
    assert slots["b"] == "last"
    assert slots["c"] == "email"
    assert slots["m"] == "message"


def test_classify_hint_bare_first_last_labels():
    # a bare "First"/"Last" label must still map (very common on page builders)
    html = ('<form action="/c"><label for="a">First</label><input id="a" name="field_1">'
            '<label for="b">Last</label><input id="b" name="field_2"></form>')
    w = _f(html)
    slots = {c.id: forms.classify_hint(c) for c in w.controls}
    assert slots["a"] == "first" and slots["b"] == "last"


def test_classify_hint_consent_agree():
    html = '<form action="/c"><label for="g">I agree to the Privacy Policy</label><input id="g" type="checkbox" name="x"></form>'
    f = forms.parse(html)[0]
    assert forms.classify_hint(f.controls[0]) == "consent"


def test_self_closing_inputs_are_parsed():
    # XHTML self-closing inputs (<input ... />) must still be captured
    html = '<form action="/c"><input name="a" type="text"/><input name="b" type="email"/></form>'
    f = forms.parse(html)[0]
    names = [c.name for c in f.controls]
    assert names == ["a", "b"]


def test_select_first_option_value_captured():
    html = ('<form action="/c"><select name="interest">'
            '<option value="">choose</option><option value="seo">SEO</option>'
            '</select></form>')
    f = forms.parse(html)[0]
    assert f.controls[0].value == "seo"
    # an option with no value attribute falls back to its text
    html2 = '<form action="/c"><select name="x"><option>Alpha</option></select></form>'
    assert forms.parse(html2)[0].controls[0].value == "Alpha"





# --- opaque-id label classifier (Gravity/WPForms wrapping <label>) ---

def test_wrapping_label_names_opaque_control():
    html = ('<form action="/c"><label>First name<input name="input_1.3"></label>'
            '<label>Your message<textarea name="input_7"></textarea></label></form>')
    f = forms.parse(html)[0]
    slots = {c.name: forms.classify_hint(c) for c in f.controls}
    assert slots["input_1.3"] == "first"
    assert slots["input_7"] == "message"


def test_wrapping_label_with_trailing_span_still_maps():
    html = ('<form action="/c"><label><input name="email" type="email"><span>Email address</span></label>'
            '<label><textarea name="message"></textarea><span>Your message</span></label></form>')
    f = forms.parse(html)[0]
    slots = {c.name: forms.classify_hint(c) for c in f.controls}
    assert slots["email"] == "email"
    assert slots["message"] == "message"


# --- honeypot detection (must be left empty) ---

def test_visual_honeypot_flagged():
    html = ('<form action="/c"><input class="hp" name="confirm_email" tabindex="-1" '
            'autocomplete="off" aria-hidden="true"><input name="email" type="email"></form>')
    f = forms.parse(html)[0]
    hp = {c.name: c.honeypot for c in f.controls}
    assert hp["confirm_email"] is True
    assert hp["email"] is False


def test_legit_hidden_not_honeypot():
    html = ('<form action="/c"><input type="hidden" name="_token" value="abc">'
            '<input type="hidden" name="form_id" value="7"></form>')
    f = forms.parse(html)[0]
    assert all(not c.honeypot for c in f.controls)


def test_known_honeypot_name_flagged():
    html = '<form action="/c"><input name="wpforms[hp]" value=""></form>'
    assert forms.parse(html)[0].controls[0].honeypot is True
