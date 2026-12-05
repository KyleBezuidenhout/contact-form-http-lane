# SETUP — stand up your own HTTP contact-form lane

This guide takes you from an empty machine to a live, at-scale system using
**only your own resources**. Three things are yours to supply:

1. **Proxies** (to send from many IPs without getting blocked)
2. **Captcha-solver API keys** (optional, but needed for captcha-gated forms)
3. **Compute** (a laptop, a server, or a cheap cloud VM)

The data store is a local **SQLite** file created automatically — no database
server to run, no hosting bill. You pay only your proxy + captcha providers.

---

## 0. Prerequisites

- **Python 3.10+** recommended (works on 3.9). Check: `python3 --version`.
- **pip**. Then install the runtime deps:
  ```bash
  pip install -r requirements.txt
  ```
  That pulls `curl_cffi` (the browser-grade TLS HTTP client the engine uses),
  `requests`, `pydantic`, `psutil`, `python-dotenv`. The optional
  `seleniumbase` line is commented out — you don't need it for the HTTP lane.
- **A mailbox you control** for the "from" identity, so you can verify real
  replies/confirmations land. Using a from-address on a domain you own (with SPF
  set) keeps submissions out of spam.

### Works anywhere
Linux, macOS, or Windows. Nothing here needs Windows. (The origin system ran the
control plane on Windows next to a desktop app; this standalone has no such tie.)
Run it on your laptop, a VPS, or a VM — see **§6 Compute**.

---

## 1. Buy & plug in: proxies

- **What to get:** a pool of **datacenter** proxies is the cheapest effective
  grade and what the origin system used. The reference pool was ~100 shared
  datacenter IPs from **Webshare** (<https://www.webshare.io>). Any provider works
  (Webshare, IPRoyal, Proxy-Cheap, Oxylabs, etc.).
- **How many:** roughly **a few × your thread count**. The lane bans a proxy that
  fails its transport and rotates to the next live one, so more IPs = more headroom.
  Start with 25–100 for real volume.
- **Grades:** datacenter is cheap and clears most forms. Sites behind Cloudflare /
  strict WAFs may need **ISP/static-residential** IPs — register those as a second
  pool and use them for the hosts datacenter can't clear (the lane *labels* `waf_403`
  so you know which ones).
- **Plug in:** paste the proxies, one per line, into a file under `proxy-pools/`
  (formats in `proxy-pools/example-proxies.txt.sample`), then:
  ```bash
  python3 run_http_lane.py pool --slug dc --file proxy-pools/my-proxies.txt --grade datacenter
  ```
  Your real proxy files are **gitignored** — they never get committed.

> No proxies? You can run with `create` **without** `--pool` and it sends direct
> from your own IP. Fine for a quick test; it will get you rate-limited at scale.

---

## 2. Buy & plug in: captcha solver keys (optional)

Many contact forms have no captcha — you can run with none set (the lane submits
"tokenless"). For captcha-gated forms, set one or more keys. The lane auto-routes
to the **cheapest healthy** provider and falls back to the others.

Supported (the origin system used the first two):

| Provider | Sign up | Env var |
|---|---|---|
| CapMonster Cloud | <https://capmonster.cloud> | `CAPMONSTER_KEY` |
| 2Captcha | <https://2captcha.com> | `TWOCAPTCHA_KEY` |
| CapSolver | <https://capsolver.com> | `CAPSOLVER_KEY` |
| Anti-Captcha | <https://anti-captcha.com> | `ANTICAPTCHA_KEY` |

Plug in: `cp .env.example .env`, paste your keys. Keep a few dollars of balance;
the lane logs a low-balance alert. **Keys live only in `.env`/your environment and
are never committed.**

Cost tip built in: reCAPTCHA **v3** and **Turnstile** are risk-scores, not
puzzles, so the lane tries the POST with **no** solve first and only pays if
rejected. reCAPTCHA v2 / hCaptcha are solved up front.

Optional free rung: if you run **XEvil** or **CapMonster-2 desktop** (a
CapMonster-compatible local API), set `CAPMONSTER_LOCAL_URL` and it's tried first
at $0 before any paid provider.

---

## 3. Create a campaign & set your identity

```bash
python3 run_http_lane.py create --name outreach --pool dc --tz America/Chicago
python3 run_http_lane.py identity --campaign outreach \
    --set name="Jane Doe" \
    --set email=jane@yourdomain.com \
    --set phone=5551234567 \
    --set company="Your Co" \
    --set subject="Quick question"
```

Settable identity fields (filled only if the form asks for them — extra ones are
harmless): `name`, `first name`, `last name`, `email`, `phone`, `company`,
`Title`, `Website`, `street`, `city`, `state`, `zip`, `country`, `county`, `fax`,
`subject`, `message`. Anything you leave unset that a form *requires* is filled
from a coherent random identity (a single consistent address row) so the submit
still goes through.

**Reply-to per lead.** When the campaign has a sender-mailbox pool, each domain
is pinned to one mailbox and the form is filled with a plus-address keyed on the
lead — `you+<lead_id>@yourdomain` — so a reply is attributable to its exact lead
and survives a retry. Point the mailbox at an inbox you can read (see §5.1).

---

## 4. Load your leads

A CSV with (at least) a `url` column and a `message` column:

```csv
url,message
https://acme.co/contact,"Hi — loved your work, can we talk about X?"
https://example.org,"Hello, I'd like to discuss a partnership."
```

```bash
python3 run_http_lane.py import --campaign outreach --csv leads.csv
# custom column names? --url-col website --message-col note
```

Re-importing the same file is idempotent (deduped by normalised URL).

---

## 5. Run it — dry first, then live

```bash
# DRY (unarmed): fetch + find form + fill, NO real POST. Proves detection.
python3 run_http_lane.py run  --campaign outreach --threads 20
python3 run_http_lane.py status --campaign outreach      # see what it found

# LIVE: flip the gate, then run. Real submits now happen.
python3 run_http_lane.py arm  --campaign outreach --on
python3 run_http_lane.py run  --campaign outreach --threads 20
```

`run` loops until the queue drains (claim → send → writeback), printing a line
per tick. Re-running is always safe (exactly-once). Useful flags:

- `--threads N`   workers per tick (scale to your proxy count; start ~20).
- `--per-domain N` cap same-host submits per tick (politeness / avoid hammering).
- `--limit N`     leads claimed per tick (default 200).
- `--once`        a single tick (good for cron).
- `--no-captcha`  never spend a solve.

Check progress anytime: `python3 run_http_lane.py status --campaign outreach`
and proxy/solver health: `python3 run_http_lane.py health`.

### 5.1 Confirming sends the site never acknowledged

A 2xx with no thanks/error marker is **`unconfirmed`** — accepted, but you have
no proof the form reached a human. Do **not** re-POST it (the second POST may be
read as a duplicate). Instead read the mailbox: set `SETTLE_IMAP_*` (see
`.env.example`), then

```bash
python3 run_http_lane.py settle --campaign outreach          # one scan
python3 run_http_lane.py run --campaign outreach --settle 300  # scan every 5 min
```

A message addressed to `you+<lead_id>@yourdomain` is delivery proof: the lead
flips to `replied` with no second submit. Read-only IMAP; a folder-scoped app
password is enough.

---

## 6. Compute — local or a VM

The lane is CPU-light and network-bound; threads buy throughput. Options:

- **Local:** just run `run_http_lane.py`. Fine for tens of thousands of leads.
- **Cloud VM (recommended for always-on / large lists):** a small Ubuntu box
  (e.g. 2 vCPU / 4 GB — DigitalOcean/Hetzner/Vultr/EC2) is plenty. Steps:
  ```bash
  sudo apt update && sudo apt install -y python3-pip git
  git clone <this repo>; cd contact-form-http-lane
  pip install -r requirements.txt
  cp .env.example .env            # add keys
  # ... pool / create / identity / import as above ...
  ```
  Keep it running after you log out with a detached process:
  ```bash
  nohup python3 run_http_lane.py run --campaign outreach --threads 40 > run.log 2>&1 &
  ```
  or run one tick a minute from `cron` with `--once`.
- **Scaling knobs:** more threads + more proxies = more throughput. Watch
  `health`; if you see a wave of `transient_5xx`/`timeout`, you're pushing the
  proxies too hard — lower `--threads`.

---

## 7. The SQLite store (your data) — automatic

- A single file at `./data/panel.db` (override with `--db` or `PANEL_DB_PATH`).
  WAL mode, created and migrated automatically on first run. No setup.
- It holds campaigns, leads, per-lead outcomes, send logs, proxy/solver health,
  and the prescreen cache. Everything survives a crash/restart.
- **Backup** = copy the file: `cp data/panel.db backup-$(date +%F).db`.
- **Fresh start** = delete `data/` (or point `--db` somewhere new).

---

## 8. Go-live checklist

1. `pip install -r requirements.txt` succeeds (esp. `curl_cffi`).
2. `python3 -m pytest gsa_clone/tests -q` — engine tests pass (a few DNS-dependent
   stub tests may fail offline; that's expected).
3. Proxies registered (`pool`) and `health` shows them.
4. Identity set; `email` is a mailbox you control (check SPF so replies/confirms
   don't go to spam).
5. A small **dry** run (unarmed) looks right in `status` (forms found, fields mapped).
6. Arm **one small slice** first (a few dozen URLs across platforms) before the
   whole list.
7. Only then arm and run the full list. Watch `status`; `unconfirmed` are real
   acceptances with no thank-you page (left terminal on purpose).

---

## 9. Common gotchas

- **`ModuleNotFoundError: curl_cffi`** — run `pip install -r requirements.txt`.
  This is the engine's HTTP client; nothing sends without it.
- **Everything is `failed_unknown` / nothing sends** — almost always a missing
  `curl_cffi`, or a dead proxy pool. Check `health`.
- **Lots of `no_form`** — those sites render the form in JavaScript/an iframe;
  HTTP can't see them. In the origin system these are handed to a browser lane
  (not shipped here). Treat `no_form` as "HTTP can't do this one."
- **Lots of `waf_403`** — datacenter IPs are blocked; retry those on an
  ISP/residential pool (register a second pool, re-run that slice).
- **`unconfirmed` count is high** — the server returned 200 but no confirmation
  page. These are left terminal (not retried) so you never double-submit; verify a
  sample in your inbox.
- **Windows** — works, but if you later add proxies via a file, use plain
  `host:port` or `user:pass@host:port` lines; CRLF is fine.
