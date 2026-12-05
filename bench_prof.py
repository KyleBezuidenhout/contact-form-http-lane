#!/usr/bin/env python3
"""Per-thread profiler over the lane: every pool worker gets its own Profile."""
import os, sys, tempfile, time, threading, pstats, profile
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "gsa_clone"))
N = int(sys.argv[1]) if len(sys.argv) > 1 else 800
THREADS = int(sys.argv[2]) if len(sys.argv) > 2 else 4
DATA = tempfile.mkdtemp(prefix="prof-lane-")
os.environ["PANEL_DATA_DIR"] = DATA; os.environ["PANEL_DB_PATH"] = os.path.join(DATA, "panel.db")
import bench_lane as B

_tls = threading.local(); _all = []
def _hook(frame, event, arg):
    p = _tls.__dict__.get("p")
    if p is None:
        p = profile.Profile(); _tls.p = p; _all.append(p)
    p(frame, event, arg)
threading.setprofile(_hook)

cid = B.build(N)
eng = B.Engine(client=B.FakeClient(), identity={"first_name": "Sam", "last_name": "Lee",
                                                "email": "sam@bench.example"})
t0 = time.perf_counter()
out = B.runner.process_campaign(cid, engine=eng, batch=N, threads=THREADS, arm=True, ts=time.time())
dt = time.perf_counter() - t0
threading.setprofile(None)
done = out.sent + out.failed + out.captured + out.skipped
print(f"leads={N} threads={THREADS} done={done} wall={dt:.2f}s")
st = pstats.Stats(*_all)
st.sort_stats("tottime"); st.print_stats(26)
