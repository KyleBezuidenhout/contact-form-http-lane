#!/usr/bin/env python3
"""Control-plane micro-benchmark: drain N leads with a zero-latency transport.

Separates the *cost of the lane itself* (claim -> per-lead writes -> log/event)
from real network time, so a store or runner change shows up in seconds instead
of only after a live run. The engine is real (parse -> map -> build POST ->
classify); only the socket is faked.

    python3 bench_lane.py [leads] [threads]

Reports leads/sec and the store-op shape. With 0 ms "network", whatever is left
is the ceiling the machine can reach before a proxy round-trip is even counted.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "gsa_clone"))

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
THREADS = int(sys.argv[2]) if len(sys.argv) > 2 else 64

DATA = tempfile.mkdtemp(prefix="bench-lane-")
os.environ["PANEL_DATA_DIR"] = DATA
os.environ["PANEL_DB_PATH"] = os.path.join(DATA, "panel.db")

from gsa_wrap import store                      # noqa: E402
from gsa_v2 import runner                       # noqa: E402
from gsa_v2.engine import Engine                 # noqa: E402
from gsa_clone import wire                       # noqa: E402

PAGE = (b"<html><head><title>Contact us</title></head><body><h1>Contact</h1>"
        b"<form action='/contact' method='post'>"
        b"<input type='text' name='name'><input type='text' name='company'>"
        b"<input type='email' name='email'><textarea name='message'></textarea>"
        b"<input type='submit' value='Send'></form></body></html>")
ACCEPTED = (b"<html><body><p>Thank you for your message, "
            b"we will get back to you shortly.</p></body></html>")


class FakeClient:
    """200 + a confirmable thanks page, in-process. No sockets, no proxy."""

    def __init__(self) -> None:
        self.gets = 0
        self.posts = 0

    def get(self, url, **kw):
        self.gets += 1
        return wire.Response(url=url, status=200, body=PAGE, bytes_read=len(PAGE))

    def send(self, req, **kw):
        self.posts += 1
        return wire.Response(url=req.url, status=200, body=ACCEPTED,
                             bytes_read=len(ACCEPTED))

    def close(self) -> None:
        pass


def build(n: int) -> int:
    store.migrate()
    camp = store.create_campaign(name="bench")
    cid = int(camp["id"])
    step = store.add_step(cid, name="S1")
    store.add_variation(step["id"], label="a",
                        subject_tpl="Quick question for {{company}}",
                        body_tpl="Hi {{first_name|there}}, saw {{website}} - {hello|hey}, "
                                 "can I send you a quote?")
    store.add_leads(cid, [(f"https://host{i}.example.com/",
                           {"company": f"Co {i}", "first_name": "Sam"})
                          for i in range(n)])
    return cid


def main() -> None:
    cid = build(N)
    client = FakeClient()
    eng = Engine(client=client,
                 identity={"first_name": "Sam", "last_name": "Lee",
                           "email": "sam@bench.example"})
    t0 = time.perf_counter()
    out = runner.process_campaign(cid, engine=eng, batch=N, threads=THREADS,
                                  arm=True, ts=time.time())
    dt = time.perf_counter() - t0
    done = out.sent + out.failed + out.captured + out.skipped
    print(f"leads={N} threads={THREADS} done={done} sent={out.sent} "
          f"failed={out.failed} errors={len(out.errors)}")
    print(f"wall={dt:.2f}s -> {done / dt:,.0f} leads/s "
          f"({dt / max(done, 1) * 1000:.2f} ms/lead)  gets={client.gets} posts={client.posts}")
    if out.errors[:3]:
        print("first errors:", out.errors[:3])


if __name__ == "__main__":
    main()
