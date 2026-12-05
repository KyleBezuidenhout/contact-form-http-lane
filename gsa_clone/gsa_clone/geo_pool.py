"""Per-lead random identity: one coherent *person* tied to one real address row.

Why
---
The desktop GSA spins an independent random value per field ("Random City",
"Random PostalCode", "Random Street" ...) - so city X can pair with postcode Y
from another region. This module instead draws **one row** from the app's own
address pool (``data/addresses.txt`` - the 99,993 shipped rows of
``country,state,city,postcode,street,phone``) and derives *every* geographic
field from that single row, so city/zip/state/country always form a real
address together.

The pick is **seeded by ``campaign|url``**, so a re-queue / re-arm of the same
lead spins the same person - exactly-once friendly (what would be sent again is
what was already sent).

Operator pins (fixed values or mapped CSV columns) constrain the pool: pin
"United States" (or its ISO/alias spellings "US", "usa", "U.S.A.") and the
row - hence city/zip/street/phone - comes from a real US address; pin a state
and it comes from that state; pin a name or phone and
that pin wins outright while the rest still fits a coherent row. Conflicting
pins degrade gracefully to the broader filter; a pin always wins for *its own*
field.

Data (shipped inside the desktop binary, copied into ``gsa_clone/data``):

* ``addresses.txt``          ``country,state,city,postcode,street,phone`` x215
  (excerpt: the desktop file holds 99,993 rows)
* ``names_alphabetical.txt`` 341 names, flat first/last mix (excerpt of ~20,248)
* ``domains_pool.txt``       real domains for fallback emails (clean subset)
* ``us_zip_county.txt``      ``STATE,ZIP,county`` - true county per pool row
* ``zip_county_fallback.txt`` ``ZIP,county`` - county by ZIP alone, for pool
  rows whose state disagrees with the ZIP
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_DATA = Path(__file__).resolve().parent / "data"
DEFAULT_COUNTRY = "United States"

_COMPANY_SUFFIXES = ("& Sons", "Group", "LLC", "Inc", "and Co", "Trades", "Services")
_TITLES = ("Mr.", "Mrs.", "Ms.")


@dataclass(frozen=True)
class Person:
    """A coherent synthetic person: contact details derived together with one
    real address row, constrained by the operator's pins."""

    name: str
    first: str
    last: str
    email: str
    phone: str
    company: str
    country: str
    state: str
    city: str
    zip: str
    street: str
    county: str
    title: str
    fax: str
    website: str
    subject: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name, "first": self.first, "last": self.last,
            "email": self.email, "phone": self.phone, "company": self.company,
            "country": self.country, "state": self.state, "city": self.city,
            "zip": self.zip, "street": self.street, "county": self.county,
            "title": self.title, "fax": self.fax, "website": self.website,
            "subject": self.subject,
        }


# ---------------------------------------------------------------------------
# Pool loading
# ---------------------------------------------------------------------------

@lru_cache(maxsize=None)
def _addresses() -> tuple[tuple[str, str, str, str, str, str], ...]:
    """All address rows as (country, state, city, postcode, street, phone)."""
    out: list[tuple[str, str, str, str, str, str]] = []
    p = _DATA / "addresses.txt"
    if not p.is_file():
        return tuple(out)
    for raw in p.read_text(errors="ignore").splitlines():
        parts = raw.split(",")
        if len(parts) < 6:
            continue
        country, state, city, zipc, street, phone = (x.strip() for x in parts[:6])
        if not (country or city or zipc):
            continue
        out.append((country, state or country[:2].upper(), city, zipc, street, phone))
    return tuple(out)


@lru_cache(maxsize=None)
def _names() -> tuple[list[str], list[str]]:
    """(first_names, last_names) - firsts are clean single words; lasts may be
    multi-word. The shipped pool is a flat alphabetical mix, so a word only
    counts as a *first* when it stands alone; multi-word names go to last."""
    firsts: list[str] = []
    lasts: list[str] = []
    p = _DATA / "names_alphabetical.txt"
    if not p.is_file():
        return [""], [""]
    for raw in p.read_text(errors="ignore").splitlines():
        n = raw.strip()
        if not n or len(n) < 2:
            continue
        if " " in n:
            if len(n) <= 30:
                lasts.append(n)
            continue
        if not n[0].isalpha():
            continue
        if len(n) <= 18:
            firsts.append(n)
            lasts.append(n)
    if not firsts:
        firsts = list(lasts)
    if not lasts:
        lasts = list(firsts)
    return firsts, lasts


@lru_cache(maxsize=None)
def _domains() -> tuple[str, ...]:
    out: list[str] = []
    p = _DATA / "domains_pool.txt"
    if not p.is_file():
        return tuple(out)
    for raw in p.read_text(errors="ignore").splitlines():
        d = raw.strip().lower()
        if not d or d.startswith("www."): continue
        if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", d):
            out.append(d)
    return tuple(out)


@lru_cache(maxsize=None)
def _zip_county() -> dict[tuple[str, str], str]:
    """(STATE, ZIP) -> real US county name, from data/us_zip_county.txt.

    The shipped desktop pool stores no county, so pairing a city with
    f"{city} County" invents wrong ones (Columbus, OH is *Franklin* County, not
    "Columbus County"). This table carries the true county for every US
    (state, zip) the pool actually contains - sourced from the US Census ZCTA-
    to-county crosswalk + the scpike/USCities town lists, so it is near-total.
    """
    out: dict[tuple[str, str], str] = {}
    p = _DATA / "us_zip_county.txt"
    if not p.is_file():
        return out
    for raw in p.read_text(errors="ignore").splitlines():
        parts = raw.split(",")
        if len(parts) < 3:
            continue
        st, z, county = parts[0].strip().upper(), parts[1].strip().zfill(5), ",".join(parts[2:]).strip()
        if st and z and county:
            out[(st, z)] = county
    return out


@lru_cache(maxsize=None)
def _zip_county_by_zip() -> dict[str, str]:
    """ZIP -> county, ignoring state - data/zip_county_fallback.txt.

    The pool is third-party data where a row's state can disagree with its ZIP
    (e.g. an 'AR' row carrying ZIP 67202, which is really Kansas). When the
    (state, zip) key misses, the ZIP alone still names the true county, so a
    random location stays real instead of blank.
    """
    out: dict[str, str] = {}
    p = _DATA / "zip_county_fallback.txt"
    if not p.is_file():
        return out
    for raw in p.read_text(errors="ignore").splitlines():
        parts = raw.split(",", 1)
        if len(parts) < 2:
            continue
        z, county = parts[0].strip().zfill(5), parts[1].strip()
        if z and county:
            out[z] = county
    return out


def _county_for(state: str, zip_code: str, is_us: bool) -> str:
    """The real county for a (state, zip), or '' when unknown/non-US.

    Keyed on (state, zip) first; if the pool's state disagrees with the ZIP the
    ZIP-alone table still resolves a true county, so a blank only happens for
    the handful of legacy ZCTAs present in no lookup.
    """
    if not is_us:
        return ""
    st = _normalise_state(state).upper()
    z = (zip_code or "").strip().zfill(5)
    return _zip_county().get((st, z), "") or _zip_county_by_zip().get(z, "")


# ---------------------------------------------------------------------------
# Deterministic seeding
# ---------------------------------------------------------------------------

def _seed(campaign_key: str, url: str, *, extra: str = "") -> int:
    h = hashlib.sha256(
        f"{campaign_key}\x00{url or ''}\x00{extra}".encode("utf-8", "ignore")
    ).hexdigest()
    return int(h[:12], 16)


def _slug(s: str) -> str:
    """Lower-case ASCII alphanumerics only (safe email local part)."""
    s = unicodedata.normalize("NFKD", s)
    return re.sub(r"[^a-z0-9]+", "", s.lower())


_US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_NAME_TO_ABBR = {name.lower(): ab for ab, name in _US_STATES.items()}


# Countries are written many ways by operators ("US", "usa", "U.S.A.",
# "United States"); the pool stores ONE canonical spelling, so a country pin has
# to be normalised or it matches no row at all (and silently voids the state /
# city / zip pins with it).
_COUNTRY_ALIASES = {
    "us": "united states", "usa": "united states", "united states": "united states",
    "united states of america": "united states", "america": "united states",
    "uk": "united kingdom", "gb": "united kingdom", "great britain": "united kingdom",
    "united kingdom": "united kingdom", "ca": "canada", "canada": "canada",
    "au": "australia", "australia": "australia", "nz": "new zealand",
    "new zealand": "new zealand", "ie": "ireland", "ireland": "ireland",
}


def _country_key(c: str) -> str:
    """"US" / "usa" / "U.S.A." / "United States" -> "united states" (pool form)."""
    v = " ".join((c or "").replace(".", "").lower().split())
    return _COUNTRY_ALIASES.get(v, v)


def _normalise_state(s: str) -> str:
    "\"'texas' / 'Texas' / 'TX' / 'tx' -> 'tx' (pool abbreviation form).\""
    sl = (s or "").strip().lower()
    if sl in _STATE_NAME_TO_ABBR:
        return _STATE_NAME_TO_ABBR[sl].lower()
    return sl


def _state_matches(row_state: str, pin: str) -> bool:
    rs = (row_state or "").strip().lower()
    p = _normalise_state(pin)
    if not rs or not p:
        return False
    return rs == p


# ---------------------------------------------------------------------------
# Constraint-aware row selection
# ---------------------------------------------------------------------------

@lru_cache(maxsize=512)
def _candidate_rows(c: str, s: str, ci: str, z: str, st: str) -> tuple[tuple[str, ...], ...]:
    """The address rows satisfying the pin set, narrowed by staged filtering.

    Keyed on the pins alone - never on the lead - so the scan is paid once per
    (campaign, pin set) instead of once per lead (it used to run four full passes
    on every lead). All pins are applied together first; when the combination is
    empty the narrowest pin is dropped (zip, then city, then state, then country)
    until something matches. A dropped pin still wins for *its own* field at
    assembly time - the operator's text ships even when the pool has no such row.
    """
    pool = _addresses()
    if not pool:
        return ()

    def filt(rows, use_c, use_s, use_ci, use_z):
        out = []
        for r in rows:
            if use_c and _country_key(r[0]) != c:
                continue
            if use_s and not _state_matches(r[1], s):
                continue
            if use_ci and ci not in r[2].strip().lower():
                continue
            if use_z and z not in r[3].strip().lower():
                continue
            out.append(r)
        return out

    def with_street(rows):
        if not st:
            return rows
        srows = [r for r in rows if st in r[4].strip().lower()]
        return srows or rows  # a street pin never empties the pool

    # (country, state, city, zip) filter stages - narrowing -> broad. An unset pin
    # is switched off rather than filtered on: matching an empty string matches
    # nothing, which used to void the first three stages and burn three extra scans.
    for use_c, use_s, use_ci, use_z in (
        (True, True, True, True),
        (True, True, True, False),
        (True, True, False, False),
        (True, False, False, False),
        (False, False, False, False),
    ):
        rows = with_street(filt(pool, use_c and bool(c), use_s and bool(s),
                                use_ci and bool(ci), use_z and bool(z)))
        if rows:
            return tuple(rows)
    return tuple(pool)


def _row_pick(campaign_key: str, url: str, *,
              country: str | None = None, state: str | None = None,
              city: str | None = None, zip_code: str | None = None,
              street: str | None = None) -> tuple[str, str, str, str, str, str]:
    """One address row satisfying every satisfiable geographic pin."""
    c = _country_key(country or DEFAULT_COUNTRY) or _country_key(DEFAULT_COUNTRY)
    s = (state or "").strip().lower()
    ci = (city or "").strip().lower()
    z = (zip_code or "").strip().lower()
    st = (street or "").strip().lower()

    rows = _candidate_rows(c, s, ci, z, st)
    if not rows:
        return ("", "", "", "", "", "")
    seed = _seed(campaign_key, url, extra=f"{c}|{s}|{ci}|{z}")
    return rows[seed % len(rows)]


# ---------------------------------------------------------------------------
# Person assembly
# ---------------------------------------------------------------------------

def _make_email(first: str, last: str, *, domains: tuple[str, ...],
                key: str) -> str:
    f, l = _slug(first) or "contact", _slug(last) or "contact"
    n = _seed(key, "", extra="email")
    domain = domains[n % len(domains)] if domains else "example.com"
    return f"{f[0]}.{l}@{domain}" if l else f"{f}@{domain}"


def _make_company(lasts: list[str], *, s: int) -> str:
    if not lasts:
        return "Main Street Co"
    i = (s >> 13) % len(lasts)
    suffix = _COMPANY_SUFFIXES[(s >> 19) % len(_COMPANY_SUFFIXES)]
    return f"{lasts[i]} {suffix}"


def _domain_of(url: str) -> str:
    d = re.sub(r"^[a-z]+://", "", (url or "").strip().lower())
    d = d.split("/", 1)[0].split("?", 1)[0]
    return d[4:] if d.startswith("www.") else d


def make_subject(url: str, *, key: str) -> str:
    """The shipped subject macro: {Hello|Hi|Dear|To the} %domain% {Owner|...}{.|!}

    Personalised per lead's domain, seeded so it is stable on re-send.
    """
    s = _seed(key, url, extra="subject")
    greet = ("Hello", "Hi", "Dear", "To the")[s % 4]
    role = ("Owner", "Webmaster", "Admin", "Administrator")[(s >> 5) % 4]
    punct = (".", "!")[(s >> 9) % 2]
    dom = _domain_of(url) or "your site"
    return f"{greet} {dom} {role}{punct}"


def person_for(campaign_key: str, url: str, *, pins: dict | None = None) -> Person:
    """Build the synthetic person for one lead.

    ``pins`` - identity fields the operator set (fixed or mapped) - constrain
    the pick: geographic pins filter the address pool, contact/name pins win
    outright, and every unpinned field is derived from the chosen row plus a
    seeded draw so the whole person stays coherent (real address, real domain,
    matching phone). Deterministic for a given (campaign, url, pins).
    """
    clean: dict[str, str] = {}
    for k, v in (pins or {}).items():
        v = str(v or "").strip()
        if v:
            clean[str(k).strip().lower()] = v

    row = _row_pick(
        campaign_key, url,
        country=clean.get("country"), state=clean.get("state"),
        city=clean.get("city"), zip_code=clean.get("zip"),
        street=clean.get("street"),
    )
    r_country, r_state, r_city, r_zip, r_street, r_phone = row

    firsts, lasts = _names()
    s = _seed(campaign_key, url, extra="person")

    # names - pins win; else split the full name; else seeded draw
    first = clean.get("first", "") or clean.get("first name", "")
    last = clean.get("last", "") or clean.get("last name", "")
    name = clean.get("name", "")
    if name and not (first or last):
        parts = name.split()
        first = parts[0] if parts else ""
        last = " ".join(parts[1:]) if len(parts) > 1 else last
    if not first and firsts:
        first = firsts[s % len(firsts)]
    if not last and lasts:
        last = lasts[(s >> 7) % len(lasts)]
    if not name:
        name = f"{first} {last}".strip()

    # contact - pin, else the row's own phone, else a seeded draw
    phone = clean.get("phone") or clean.get("tel") or r_phone
    email = clean.get("email") or clean.get("e-mail") or _make_email(
        first, last, domains=_domains(), key=f"{campaign_key}|{url}")
    company = clean.get("company") or _make_company(lasts, s=s)
    title = clean.get("title") or _TITLES[s % len(_TITLES)]

    # geo - a pin wins for its own field; the row fills the rest
    country = clean.get("country") or r_country
    state = clean.get("state") or r_state
    city = clean.get("city") or r_city
    zipc = clean.get("zip") or clean.get("zip code") or r_zip
    street = clean.get("street") or clean.get("address") or r_street
    is_us = _country_key(country) == _country_key(DEFAULT_COUNTRY)
    # county: a pin wins; else the REAL county for (state, zip); else blank - a
    # fabricated f"{city} County" is wrong for most cities (Columbus, OH is
    # Franklin; La Mesa, CA is San Diego), so never guess.
    county = clean.get("county") or _county_for(state, zipc, is_us)
    fax = clean.get("fax") or phone
    website = clean.get("website", "")

    return Person(
        name=name, first=first, last=last,
        email=email, phone=phone, company=company,
        country=country, state=state, city=city, zip=zipc, street=street,
        county=county, title=title, fax=fax, website=website,
        subject=clean.get("subject") or make_subject(url, key=f"{campaign_key}|{url}"),
    )
