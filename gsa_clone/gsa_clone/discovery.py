"""Contact-link discovery, scoring, asset filtering and URL normalisation.

Proven from ``spec/contact-discovery.json`` (FUN_007b2834, FUN_007a9304,
FUN_007b25f0, FUN_007b257c, FUN_0077e46c, FUN_007b3194). The tables are the
shipped ident contact url/anchor dictionaries (url=112, anchor=240).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import specs

_DISC = specs.load("contact-discovery")
_BLOCKED_EXT = set(a.lower() for a in _DISC["asset_filter"]["blocked_extensions"])
_BLOG_RX = re.compile(_DISC["asset_filter"]["blog_permalink_regex"].replace("*", ".*"))


@dataclass
class Candidate:
    url: str
    score: int = 0
    depth: int = 0


@dataclass
class DiscoveryResult:
    candidates: list[Candidate] = field(default_factory=list)


def _glob_match(pattern: str, text: str) -> bool:
    """Case-insensitive match; '*' is a wildcard (mirrors FUN_0058aa68 usage)."""
    if "*" in pattern:
        rx = re.escape(pattern).replace(r"\*", ".*")
        return re.search(rx, text, re.IGNORECASE) is not None
    return pattern.lower() in text.lower()


def normalise(url: str, base: str = "") -> str:
    """Reproduce FUN_0077e46c: absolutise + clean a candidate link."""
    if not url:
        return url
    u = url.strip()
    if u.startswith("data:") or u.startswith("mailto:"):
        return u
    u = u.replace("\\\"", '"').replace("\\'", "'")
    u = u.replace("&amp;", "&")
    # protocol-relative -> use the page scheme (or http)
    if u.startswith("//"):
        scheme = urlsplit(base).scheme or "http"
        u = f"{scheme}:{u}"
    elif u.lower().startswith("www."):
        u = "http://" + u
    elif base:
        u = urljoin(base, u)
    parts = urlsplit(u)
    path = parts.path
    # resolve trailing '/../' joins
    while "/../" in path:
        path = path.replace("/../", "/")
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def keep_asset(url: str) -> bool:
    """FUN_007b25f0: True = keep; drop on blocked extension or too-short token.

    NOTE: the spec lists both an ends-with-'/' drop and a trailing-slash score
    bonus; here the drop applies to the path-less token check and the bonus is
    applied in :func:`score` (matches the observed two-phase behaviour).
    """
    low = url.lower()
    if len(low) < 2:
        return False
    if _BLOG_RX.search(low):
        return False
    tail = low.rsplit("/", 1)[-1]
    ext = tail.rsplit(".", 1)[-1] if "." in tail else ""
    if ext and ext in _BLOCKED_EXT:
        return False
    return True


def score(url: str, url_pats: list[str] | None = None, anchor_pats: list[str] | None = None) -> int:
    """FUN_007a9304: count ident url+anchor pattern hits; +1 if url ends '/'.

    The candidate's own trailing slash also counts against the merged sentinel
    list in the binary; we model the documented trailing-slash bonus only.
    """
    url_pats = url_pats if url_pats is not None else specs.load_ident_table("url")
    anchor_pats = anchor_pats if anchor_pats is not None else specs.load_ident_table("anchor")
    hits = 0
    for p in url_pats:
        if _glob_match(p, url):
            hits += 1
    for p in anchor_pats:
        if _glob_match(p, url):
            hits += 1
    if url.endswith("/"):
        hits += 1
    return hits


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []  # (href, anchor_text)
        self._cur: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            d = dict(attrs)
            self._cur = d.get("href")
            self._text = []

    def handle_data(self, data):
        if self._cur is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._cur is not None:
            self.links.append((self._cur, " ".join(self._text).strip()))
            self._cur = None


def extract_links(html: str, base: str) -> list[tuple[str, str]]:
    p = _LinkExtractor()
    try:
        p.feed(html)
    except Exception:
        pass
    out = []
    for href, text in p.links:
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        out.append((normalise(href, base), text))
    return out


def discover(html: str, base: str, *, max_candidates: int = 0,
             url_pats: list[str] | None = None, anchor_pats: list[str] | None = None) -> DiscoveryResult:
    """One-pass discovery: score every candidate, keep score>0.

    Recursive sub-crawl is the caller's job (feed a fetched sub-page back in),
    matching FUN_007b2834's depth-first driver.
    """
    scored: dict[str, Candidate] = {}
    for href, text in extract_links(html, base):
        if not keep_asset(href):
            continue
        s = score(href, url_pats, anchor_pats)
        # anchor text also scores against the anchor table
        if text:
            for p in (anchor_pats if anchor_pats is not None else specs.load_ident_table("anchor")):
                if _glob_match(p, text):
                    s += 1
        if s <= 0:
            continue
        c = scored.get(href)
        if c is None:
            scored[href] = Candidate(href, s, 0)
        else:
            c.score = max(c.score, s)  # FUN_007b257c max()s on duplicate
    cands = sorted(scored.values(), key=lambda c: c.score, reverse=True)
    if max_candidates:
        cands = cands[:max_candidates]
    return DiscoveryResult(cands)


def blogspot_equal(a: str, b: str) -> bool:
    """FUN_007b3194: blogspot mirrors of one blog count as equal."""
    if a == b:
        return True
    ha, hb = urlsplit(a).netloc.lower(), urlsplit(b).netloc.lower()
    if ".blogspot." in ha and ".blogspot." in hb:
        core_a = ha.split(".blogspot.", 1)[0]
        core_b = hb.split(".blogspot.", 1)[0]
        return core_b in core_a or core_a in core_b
    return False
