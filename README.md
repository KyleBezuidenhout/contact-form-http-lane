# contact-form-http-lane

A standalone, scale-grade **HTTP contact-form submitter** — the "HTTP lane" of a
larger system, packaged to run on its own. You feed it a list of `url,message`
rows; it finds each site's contact form over plain HTTP (no browser), maps your
identity to the form fields, submits, and classifies whether the submission was
actually **confirmed** — with a durable queue, exactly-once guarantees, proxy
rotation, captcha routing, and a typed failure taxonomy so every outcome is
actionable.

It is **not** a browser automator. It reproduces a real desktop contact tool's
HTTP engine (GSA Website Contact) from reverse-engineered specs, wrapped in a
modern durable-queue control plane. A separate "browser lane" exists in the
origin system for the sites HTTP can't crack; it is intentionally **not** shipped
here.

> You bring your own resources: **proxies**, **captcha-solver API keys**, and
> **compute**. None are included. See [`docs/SETUP.md`](docs/SETUP.md).

---

## What it does, per URL

```
fetch landing → discover contact page/link → parse forms → pick the real form →
map fields (name/email/phone/message/address/…) → solve captcha if needed →
POST → read the response → classify: sent | unconfirmed | failed(typed reason)
```

- **Finds the form** even when it's on a `/contact` page reached from the homepage.
- **Maps fields** from a shipped keyword/pattern catalogue (name, email, phone,
  company, subject, message, plus a full address block, title, fax, honeypots).
- **Captcha**: reCAPTCHA v2/v3, hCaptcha, Cloudflare Turnstile. v3/Turnstile are
  risk-scores, so it tries the POST *tokenless* first and only pays a solve if
  rejected (cost saver). v2/hCaptcha solve up front.
- **Confirmation classifier**: a bare `200` is **not** success. A positive
  confirmation marker → `sent`; an explicit reject (CleanTalk, CF7 `mail_failed`,
  etc.) → `failed`; a `200` with neither → `unconfirmed` (terminal, never retried,
  so a business is never double-submitted).
- **Typed failure reasons** (`no_form`, `waf_403`, `endpoint_404`,
  `validation_reject`, `transient_5xx`, …) written on every failed lead so you can
  route/retry intelligently.

## Safety model (important)

- A campaign starts **UNARMED** = capture-only: it fetches, finds forms and fills
  them but **does not POST** to real businesses (only the owned test host
  `testform.net` is ever POSTed while unarmed). `arm --on` is a deliberate switch.
- **Exactly-once.** The durable queue claims leads atomically (`in_flight`), so two
  workers can't double-send; `unconfirmed` is terminal and never auto-retried.
- Everything is append-only + crash-recoverable (orphaned claims are reclaimed).

## Quickstart

```bash
pip install -r requirements.txt
cp .env.example .env            # add your captcha keys (optional)

# 1) register YOUR proxies (one per line in a file; see proxy-pools/*.sample)
python3 run_http_lane.py pool   --slug dc --file proxy-pools/my-proxies.txt --grade datacenter
# 2) make an HTTP-lane campaign pinned to that pool
python3 run_http_lane.py create --name demo --pool dc --tz America/Chicago
# 3) who the forms are filled as
python3 run_http_lane.py identity --campaign demo \
        --set name="Jane Doe" --set email=jane@example.com \
        --set phone=5551234567 --set company="Example LLC"
# 4) your leads: a CSV with columns  url,message
python3 run_http_lane.py import --campaign demo --csv leads.csv
# 5) DRY first (unarmed = capture, no real POST)
python3 run_http_lane.py run    --campaign demo --threads 20
# 6) go live
python3 run_http_lane.py arm    --campaign demo --on
python3 run_http_lane.py run    --campaign demo --threads 20
# 7) watch it
python3 run_http_lane.py status --campaign demo
```

Full install + "buy & plug in" guide: **[`docs/SETUP.md`](docs/SETUP.md)**.
How it works inside: **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)**.

## Repo layout

```
run_http_lane.py        headless driver (replaces the origin system's web panel)
gsa_clone/              the pure engine (reverse-engineered from verified specs)
  gsa_clone/            discovery, forms, wire(HTTP), sender(submit+classify),
                        submit, simulator, proxy(rotate/ban), geo_pool, status
  tests/                engine unit tests  (pytest)
gsa_v2/                 engine façade (Engine.send) + concurrent campaign runner
gsa_wrap/               control plane: SQLite store, durable queue (http_lane),
                        settings, proxy pools, captcha solver router, send gate (arm)
captcha_bypass/         captcha solver clients (CapMonster/2Captcha/CapSolver/Anti-Captcha)
gsa_extract/            the verified spec tables the engine reads (specs + ident)
proxy-pools/            put YOUR proxy files here (gitignored; a .sample is tracked)
docs/                   SETUP.md, ARCHITECTURE.md
reference_test/         TYPED-REASONS.md — the frozen failure-reason map
```

## License / provenance

The engine is a clean-room reimplementation built from reverse-engineered spec
tables of GSA Website Contact (in `gsa_extract/`). Use it against sites you are
authorised to contact, and in line with anti-spam law (CAN-SPAM / GDPR / PECR).
You are responsible for how you use it.
