#!/usr/bin/env python3
"""Per-function op budget of the lane: wraps every store/engine entry point with
a counter+ms timer, drains N leads, prints ops/lead and ms/lead. Tells you
exactly what a lead still costs after the write-back was collapsed into one tx."""
import os, sys, tempfile, time, types, functools, collections
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "gsa_clone"))
N = int(sys.argv[1]) if len(sys.argv) > 1 else 1500
THREADS = int(sys.argv[2]) if len(sys.argv) > 2 else 1
DATA = tempfile.mkdtemp(prefix="ops-lane-")
os.environ["PANEL_DATA_DIR"] = DATA; os.environ["PANEL_DB_PATH"] = os.path.join(DATA, "panel.db")
import bench_lane as B
import gsa_wrap.store as store
import gsa_clone.forms as forms

STATS = collections.defaultdict(lambda: [0, 0.0])
LOCK = __import__("threading").Lock()

def wrap(mod, name):
    fn = getattr(mod, name)
    if not callable(fn) or isinstance(fn, type):
        return
    @functools.wraps(fn)
    def inner(*a, **kw):
        t = time.perf_counter()
        try:
            return fn(*a, **kw)
        finally:
            with LOCK:
                s = STATS[f"{mod.__name__}.{name}"]
            s[0] += 1; s[1] += time.perf_counter() - t
    try:
        mod.__dict__[name] = inner
    except TypeError:            # a class: mappingproxy
        setattr(mod, name, inner)

for n in dir(store):
    if not n.startswith("_"):
        wrap(store, n)
wrap(forms, "parse"); wrap(forms, "winner")
import gsa_v2.engine as engine_mod
import gsa_wrap.scheduler as sched
wrap(engine_mod.Engine, "send")
for n in ("render_one", "ident_for", "has_copy"):
    if hasattr(sched, n):
        wrap(sched, n)

cid = B.build(N)          # build AFTER wrapping would double-count; fine
eng = B.Engine(client=B.FakeClient(), identity={"first_name": "Sam", "last_name": "Lee",
                                               "email": "sam@bench.example"})
STATS.clear()
t0 = time.perf_counter()
out = B.runner.process_campaign(cid, engine=eng, batch=N, threads=THREADS, arm=True, ts=time.time())
dt = time.perf_counter() - t0
done = out.sent + out.failed + out.captured + out.skipped
print(f"leads={N} threads={THREADS} done={done} wall={dt:.3f}s -> {done/dt:,.0f} leads/s")
rows = sorted(STATS.items(), key=lambda kv: -kv[1][0])
tot = sum(v[0] for _, v in rows)
print(f"{'op':<42}{'calls':>8}{'per lead':>10}{'ms total':>10}{'us/call':>9}")
for k, (c, t) in rows:
    print(f"{k:<42}{c:>8}{c/done:>10.2f}{t*1000:>10.1f}{t/c*1e6:>9.1f}")
print(f"{'TOTAL ops':<42}{tot:>8}{tot/done:>10.2f}")
