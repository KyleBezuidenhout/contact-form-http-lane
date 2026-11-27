"""Engine coverage for the address block, honorific, fax, honeypots, selects."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gsa_clone import forms, sender


def _one(html):
    return forms.parse(html)[0].controls[0]


def _classify(tag, name, **attrs):
    a = " ".join(f'{k.replace("_","-")}="{v}"' for k, v in attrs.items())
    return forms.classify_hint(_one(f'<form action="/x" method="post"><{tag} name="{name}" {a}></form>'))


def test_address_block_classified():
    assert _classify("input", "addr1", placeholder="Street Address") == "street"
    assert _classify("input", "city", placeholder="City") == "city"
    assert _classify("input", "postal_code", placeholder="ZIP code") == "zip"
    assert _classify("select", "state", aria_label="State") == "state"
    assert _classify("select", "country", aria_label="Country") == "country"
    assert _classify("input", "county", placeholder="County") == "county"


def test_title_and_fax_classified():
    assert _classify("input", "salutation", placeholder="Title") == "title"
    assert _classify("input", "fax_number", placeholder="Fax") == "fax"


def test_word_boundary_false_friends():
    assert _classify("input", "gated_field", placeholder="Enter value") is None
    assert _classify("input", "position", placeholder="Position") is None
    assert _classify("input", "landline", placeholder="Landline") is None


def test_fullname_is_name_not_last():
    for nm in ("fullname", "full_name", "your_name"):
        assert _classify("input", nm, placeholder="Full name") == "name"
    assert _classify("input", "lname", placeholder="Last name") == "last"


def test_honeypot_phrases_caught():
    for ph in ("Please leave this field blank", "Leave this field empty", "do not fill",
               "Only fill in if you are not human", "Dieses Feld nicht ausfüllen"):
        assert _one(f'<form action="/x"><input name="q" placeholder="{ph}"></form>').honeypot


def test_non_honeypot_intact():
    assert not _one('<form action="/x"><input name="email" placeholder="Email"></form>').honeypot


def test_select_options_captured_and_matched():
    c = _one('<form action="/x" method="post"><select name="state">'
             '<option value="">--</option><option value="CA">California</option>'
             '<option value="TX">Texas</option></select></form>')
    assert c.options == ["CA", "TX"]
    assert sender._match_option(c, "California") == "CA"
    assert sender._match_option(c, "TX") == "TX"


def test_slot_values_new():
    ident = {"street": "1 Main", "city": "Austin", "zip": "78701", "state": "Texas",
             "country": "United States", "county": "Travis", "title": "Mr.", "fax": "555"}
    assert sender._slot_value("street", ident, None, None) == "1 Main"
    assert sender._slot_value("zip", ident, None, None) == "78701"
    assert sender._slot_value("state", ident, None, None) == "Texas"
    assert sender._slot_value("country", ident, None, None) == "United States"
    assert sender._slot_value("fax", ident, None, None) == "555"
    # fax falls back to phone when unset
    assert sender._slot_value("fax", {"phone": "999"}, None, None) == "999"
