"""Tests for the rotate/ban/health policy and submission self-verification.

These pin the scale-grade behaviour the binary proves: a banned proxy is
skipped for the ban window, the retry advances to the next live proxy, a pool
that cannot supply a live proxy stops (when stop-on-no-proxy is on), and a send
is only SENT when the response reads as a confirmation.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gsa_clone import proxy, sender  # noqa: E402


# --- ban / cooldown -------------------------------------------------------

def test_ban_timeout_clamp_matches_binary():
    # FUN_00761744: max(10, cfg) minutes -> ms
    assert proxy.default_ban_timeout_ms({"ban timeout": 1}) == 10 * 60000
    assert proxy.default_ban_timeout_ms({"ban timeout": 30}) == 30 * 60000
    assert proxy.default_ban_timeout_ms({}) == 10 * 60000


def test_banned_proxy_is_skipped_and_retry_advances():
    pool = ["p%d:1" % i for i in range(8)]
    pol = proxy.ProxyPolicy(pool, source="arm-a")
    first = pol.choose("https://site.com/", 0)
    assert first in pool
    # deterministic: same url+attempt -> same proxy
    assert pol.choose("https://site.com/", 0) == first
    # a retry (attempt+1) already advances even before any ban
    assert pol.choose("https://site.com/", 1) != first

    pol.ban(first, permanent=True)
    assert not pol.is_live(first)
    # the retry now skips the banned slot and lands elsewhere, never reusing it
    assert pol.choose("https://site.com/", 0) != first
    assert pol.choose("https://site.com/", 1) != first
    assert pol.live_count() == len(pool) - 1


def test_cooldown_expires():
    pol = proxy.ProxyPolicy(["a:1", "b:2"], ban_timeout_ms=60000)
    pol.ban("a:1")
    assert not pol.is_live("a:1")
    # still banned 30s later, live again 61s later
    assert not pol.is_live("a:1", now=__import__("time").time() + 30)
    assert pol.is_live("a:1", now=__import__("time").time() + 61)


def test_stop_on_no_proxy_returns_none():
    pol = proxy.ProxyPolicy(["a:1", "b:2"], stop_on_no_proxy=True)
    pol.ban("a:1", permanent=True)
    pol.ban("b:2", permanent=True)
    assert pol.choose("https://x/", 0) is None
    assert pol.choose_turn() is None


def test_without_stop_returns_least_bad():
    pol = proxy.ProxyPolicy(["a:1", "b:2"], stop_on_no_proxy=False)
    pol.ban("a:1", permanent=True)
    pol.ban("b:2", permanent=True)
    assert pol.choose("https://x/", 0) in ("a:1", "b:2")


def test_rotation_seed_is_stable_across_instances():
    # same source => same order, regardless of construction time/order
    a = proxy.ProxyPolicy(["p%d:1" % i for i in range(16)], source="poolX")
    b = proxy.ProxyPolicy(["p%d:1" % i for i in range(16)], source="poolX")
    assert a.choose("https://site.com/", 0) == b.choose("https://site.com/", 0)


def test_cooldown_remaining_and_set_pool():
    pol = proxy.ProxyPolicy(["a:1", "b:2"])
    pol.ban("a:1")
    assert pol.cooldown_remaining("a:1") > 0
    pol.set_pool(["b:2", "c:3"])
    assert "a:1" not in pol.pool
    assert len(pol) == 2


# --- health test (offline fetch) ------------------------------------------

def test_health_test_drops_dead_keeps_live():
    pol = proxy.ProxyPolicy(["good:1", "bad:2"])

    def fetch(p, judge):
        if p == "bad:2":
            raise RuntimeError("connect refused")
        return 200, {"HTTP_HOST": "httpheader.net"}, ""

    res = pol.test_all(fetch, concurrency=2)
    assert res["ok"] == 1 and res["dead"] == 1
    assert pol.is_live("good:1")
    assert not pol.is_live("bad:2")
    assert pol.choose("https://x/", 0) == "good:1"


def test_health_accepts_ip_echo_when_no_http_host():
    # judge endpoints have dropped HTTP_HOST; a 200 whose body echoes the egress
    # IP still proves the proxy works.
    pol = proxy.ProxyPolicy(["echo:1"])
    res = pol.test_all(lambda p, j: (200, {"Server": "x"}, "12.34.56.78"), concurrency=1)
    assert res["ok"] == 1 and pol.is_live("echo:1")


def test_health_rejects_captive_portal():
    pol = proxy.ProxyPolicy(["portal:1"])
    res = pol.test_all(lambda p, j: (200, {"Content-Type": "text/html"}, "<html>login</html>"))
    assert res["dead"] == 1 and not pol.is_live("portal:1")


def test_classify_proxy_result_matches_binary():
    ok, msg = proxy.classify_proxy_result("http://j/", 200, {"HTTP_HOST": "j"})
    assert ok and msg == "Success"
    assert not proxy.classify_proxy_result("http://j/", 403, {"HTTP_HOST": "j"})[0]
    assert not proxy.classify_proxy_result("http://j/", 200, {})[0]
    assert not proxy.classify_proxy_result("nonsense", 200, {})[0]


# --- submission self-verification -----------------------------------------

def test_verify_accepts_confirmation_page():
    ok, why = sender.verify_submission("<h1>Thank you for your message</h1>", 200)
    assert ok
    ok2, w2 = sender.verify_submission("body", 200, success_url="https://x/thanks")
    assert ok2


def test_verify_rejects_captcha_and_error_pages():
    assert not sender.verify_submission("Please verify you are human", 200)[0]
    assert not sender.verify_submission("Invalid captcha, try again", 200)[0]
    assert not sender.verify_submission("Something went wrong", 200)[0]


def test_verify_strict_no_marker_is_unsent():
    # strict: a bare 2xx with no confirmation text is NOT proof of delivery
    ok, why = sender.verify_submission("", 200)
    assert not ok
    assert not sender.verify_submission("", 500)[0]
