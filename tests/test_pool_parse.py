"""Pool-file parsing: the shapes providers actually paste must load.

Regression: Webshare's dashboard download is `host:port:login:password`, a form
the module advertised as tolerated but `_LINE_RE` rejected outright. A real
150-line pool therefore registered as 0 proxies / 150 invalid, and `create --pool`
happily accepted it - so the lane sent the whole campaign from one IP while the
operator believed it was rotating.

Run: ``python3 -m pytest tests gsa_clone/tests -q`` from the repo root.
"""

import pytest

from gsa_wrap import proxies
from gsa_wrap.config_io import ConfigError

# A real line from the Webshare pool this was found on, and its canonical form.
WEBSHARE = "207.152.74.28:9261:teprosix:f2ixkm39elzi"
WEBSHARE_CANON = "teprosix:f2ixkm39elzi@207.152.74.28:9261"


def test_dashboard_colon_form_parses_as_host_port_creds():
    p = proxies.parse_line(WEBSHARE)
    assert (p.host, p.port, p.username, p.password) == (
        "207.152.74.28", 9261, "teprosix", "f2ixkm39elzi")
    assert p.authenticated
    assert p.to_gsa() == WEBSHARE_CANON


def test_dashboard_form_mirror_when_second_field_is_not_a_port():
    p = proxies.parse_line("teprosix:f2ixkm39elzi:1.2.3.4:8080")
    assert (p.host, p.port, p.username, p.password) == (
        "1.2.3.4", 8080, "teprosix", "f2ixkm39elzi")


def test_dashboard_form_scheme_and_colon_in_password():
    p = proxies.parse_line("http://1.2.3.4:8080:bob:pa:ss")
    assert (p.host, p.port, p.username, p.password) == ("1.2.3.4", 8080, "bob", "pa:ss")


def test_at_form_and_bare_host_port_still_win():
    p = proxies.parse_line("bob:s3cret@1.2.3.4:8080")
    assert (p.host, p.port, p.username, p.password) == ("1.2.3.4", 8080, "bob", "s3cret")
    bare = proxies.parse_line("1.2.3.4:8080")
    assert (bare.host, bare.port, bare.username) == ("1.2.3.4", 8080, None)
    assert not bare.authenticated


@pytest.mark.parametrize("line", [
    "not-a-proxy",           # no colon at all
    "1.2.3.4:99999",         # port out of range
    "1.2.3.4:8080:user",     # three fields, no @
    "1.2.3.4:0:user:pass",   # port 0 is not a port, so neither shape fits
])
def test_unparseable_lines_say_what_they_wanted(line):
    with pytest.raises(ConfigError) as e:
        proxies.parse_line(line)
    msg = str(e.value)
    assert "host:port" in msg or "port out of range" in msg


def test_whole_pool_file_keeps_every_real_proxy():
    """CRLF, a leading blank, a comment, one dup and one junk line: the real
    150 must survive, and the two bad lines must be reported, not dropped."""
    body = ("\r\n# vendor pool\r\n" + WEBSHARE + "\r\n"
            "72.46.138.145:6371:teprosix:f2ixkm39elzi\r\n"
            + WEBSHARE + "\r\n"       # exact duplicate -> collapsed
            "junk-line\r\n\r\n")
    res = proxies.parse_pool(body, source="pool.txt")
    assert res.count == 2
    assert res.authenticated_count == 2
    assert res.duplicates == [WEBSHARE_CANON]
    assert [i["text"] for i in res.invalid] == ["junk-line"]
    # Canonical re-render is the paste format GSA itself documents.
    assert proxies.format_pool(res.entries).split()[0] == WEBSHARE_CANON


def test_cli_registers_a_dashboard_file(tmp_path):
    """End to end through the real command: a pasted dashboard download becomes
    a pool with 150 usable, authenticated proxies."""
    f = tmp_path / "pool.txt"
    f.write_text(WEBSHARE + "\r\n72.46.138.145:6371:teprosix:f2ixkm39elzi\r\n",
                 encoding="utf-8")
    import run_http_lane
    from gsa_wrap import store

    run_http_lane.main(["pool", "--slug", "wb", "--file", str(f)])
    row = store.get_pool("wb")
    assert row["count"] == 2


def test_cli_refuses_a_pool_that_parsed_nothing(tmp_path, capsys):
    """A pool of 0 proxies used to register silently, so the campaign sent
    exactly as if no pool had been pinned."""
    f = tmp_path / "junk.txt"
    f.write_text("webshare list 2026\nnot-a-proxy\n", encoding="utf-8")
    import pytest

    import run_http_lane

    with pytest.raises(SystemExit) as e:
        run_http_lane.main(["pool", "--slug", "junk", "--file", str(f)])
    assert "no proxies parsed" in str(e.value)
    assert "2 line(s) rejected" in str(e.value)
    assert "webshare list 2026" in str(e.value)   # shows the first rejected line
    # The error must name the form that was missing.
    assert "host:port:login:password" in str(e.value)
