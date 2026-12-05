"""geo_pool: deterministic, coherent, constraint-aware random identity."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gsa_clone import geo_pool


def _row_of(p):
    """The one real pool row the person's city/zip/street must come from."""
    return next((r for r in geo_pool._addresses()
                 if r[2] == p.city and r[3] == p.zip and r[4] == p.street), None)


def _coherent(p):
    """The city/zip/street the person reports must be one real pool row."""
    return _row_of(p) is not None


def test_deterministic_same_campaign_url():
    a = geo_pool.person_for("c1", "https://a.com/contact")
    b = geo_pool.person_for("c1", "https://a.com/contact")
    assert a == b


def test_different_url_differs():
    a = geo_pool.person_for("c1", "https://a.com/contact")
    b = geo_pool.person_for("c1", "https://b.com/contact")
    assert a.email != b.email


def test_default_country_is_us_and_coherent():
    p = geo_pool.person_for("c1", "https://a.com")
    assert p.country == "United States"
    assert _coherent(p)
    assert p.first and p.last and p.email and p.phone and p.zip and p.street


def test_iso_country_pin_keeps_geographic_pins():
    # 'US' is the ISO code, the pool stores 'United States'. An un-normalised
    # country pin matched no row, dropped to the last filter stage and shipped an
    # arbitrary row - so the state/city pins were void while p.state still echoed
    # the pin (Las Cruces, NM with state "TX").
    for pin in ("US", "usa", "U.S.A.", "United States"):
        p = geo_pool.person_for("c1", "https://a.com",
                                pins={"country": pin, "state": "OH", "city": "Columbus"})
        assert p.state == "OH" and p.city == "Columbus"
        row = _row_of(p)
        assert row and row[1] == "OH"          # the row really is in Ohio
        assert p.county == "Franklin"          # ...and the US county path ran


def test_country_pin_bounds_row():
    p = geo_pool.person_for("c1", "https://a.com", pins={"country": "United States"})
    assert p.country == "United States"
    assert _coherent(p)


def test_state_name_and_abbrev_pin():
    for pin in ("Texas", "TX", "texas"):
        p = geo_pool.person_for("c1", "https://a.com",
                                pins={"country": "United States", "state": pin})
        assert p.state == pin          # the operator's literal ships
        assert _coherent(p)
        assert p.zip and p.city


def test_city_pin_coherent():
    p = geo_pool.person_for("c1", "https://a.com",
                            pins={"country": "United States",
                                  "state": "California", "city": "Los Angeles"})
    assert p.city == "Los Angeles" and p.state == "California"
    assert _coherent(p)


def test_contact_pins_win_address_still_coherent():
    p = geo_pool.person_for("c1", "https://a.com",
                            pins={"name": "Kyle Bez", "email": "kyle@mybiz.com"})
    assert p.name == "Kyle Bez" and p.email == "kyle@mybiz.com"
    assert _coherent(p)


def test_impossible_pin_degrades_to_pin():
    # Anchorage is in Alaska, not Texas - the pin still ships, pool row drops
    p = geo_pool.person_for("c1", "https://a.com",
                            pins={"country": "United States", "state": "Texas",
                                  "city": "Anchorage"})
    assert p.city == "Anchorage" and p.state == "Texas"


def test_subject_personalised_and_stable():
    p = geo_pool.person_for("c1", "https://acme-electric.com/contact")
    assert "acme-electric.com" in p.subject
    assert geo_pool.person_for("c1", "https://acme-electric.com/contact").subject == p.subject


def test_many_people_coherent_and_distinct():
    people = [geo_pool.person_for("c1", f"https://s{i}.com") for i in range(120)]
    assert all(p.country == "United States" and _coherent(p) for p in people)
    assert len({p.email for p in people}) > 110


def test_county_is_real_not_city_derived():
    # The bug: county was invented as f"{city} County". Columbus, OH is Franklin
    # County, and no US city's real county is "<city> County" for Columbus; the
    # table must answer with a real county, never the fabricated guess.
    assert geo_pool._county_for("OH", "43215", True) == "Franklin"
    assert geo_pool._county_for("OH", "44115", True) == "Cuyahoga"   # Cleveland
    for camp, url in [("c1", "https://a.com"), ("c1", "https://b.net")]:
        p = geo_pool.person_for(camp, url, pins={"country": "United States"})
        if p.county:
            assert p.county != f"{p.city} County" or p.county == geo_pool._county_for(p.state, p.zip, True)


def test_county_matches_row_state_zip():
    # A county, when present, must match the row's own (state, zip) - never a
    # different region's.
    for i in range(60):
        p = geo_pool.person_for("c2", f"https://x{i}.com", pins={"country": "United States"})
        if p.county:
            assert p.county == geo_pool._county_for(p.state, p.zip, True)

