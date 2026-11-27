# ARCHITECTURE — how the HTTP lane works

This is the logic behind the lane: the per-URL engine stages, the durable queue +
exactly-once model, proxy rotation, captcha routing, the confirmation classifier,
and the typed failure taxonomy. It reflects the code as shipped.

## Layers

```
run_http_lane.py                 headless driver (creates campaigns, imports, arms, drains)
        │
gsa_wrap/  (control plane)        SQLite store + durable queue + settings + proxies + solver router + send gate
        │  http_lane.drain()  ──▶ claims a batch, prescreen-skips dead hosts, calls ↓
gsa_v2/   (runner + façade)       process_campaign(): thread pool, proxy policy, captcha orchestration, writeback
        │  Engine.send(url, …) ─▶ one lead, end to end ↓
gsa_clone/ (pure engine)          discover → parse forms → map fields → build POST → submit → classify
        │
captcha_bypass/                   cheapest-first solver clients (CapMonster/2Captcha/CapSolver/Anti-Captcha)
gsa_extract/                      verified spec tables the engine reads (no behaviour is hard-coded)
```

The engine is a clean-room reimplementation of GSA Website Contact driven **only**
by the JSON/ident spec tables in `gsa_extract/` — status bitmask, contact
discovery, form parse, simulator dispatch, proxy timing, the HTTP wire surface,
and the UA pool. Nothing is invented; the engine reads the spec.

## Per-URL pipeline (`gsa_clone`)

1. **Wire** (`wire.py`) — a `curl_cffi` client that emits a browser-grade TLS/JA3
   fingerprint and Chrome-style headers (from `spec/wire.json` + `spec/ua-pool.json`),
   so a plain HTTP client isn't trivially fingerprinted. Proxy auth via
   `Proxy-Authorization: Basic`.
2. **Prescreen** (`sender.prescreen`) — a cheap HEAD/DNS check. A dead/unreachable
   host is cached (negative cache) and skipped on future runs — no proxy byte spent.
3. **Discovery** (`discovery.py`) — if the landing page has no form, find the best
   contact link/page (keyword/anchor tables) and follow it once.
4. **Form parse + winner** (`forms.py`) — parse every `<form>`, score by matched
   fields and exact name/id hits, pick the real contact form. Maps inputs to slots
   (name/email/phone/subject/message + address block/title/fax) from the ident
   catalogue, and recognises **honeypot** fields (label-phrase traps) to leave blank.
5. **Platform simulator** (`simulator.py`) — recognises WPForms / Contact Form 7 /
   Elementor / Gravity / Fluent / Squarespace / HubSpot / etc. to resolve the real
   AJAX endpoint, method, and encoding (so the POST actually reaches the handler).
6. **Captcha** (if present) — detect widget + sitekey; solve per the routing below.
7. **Submit** (`submit.py` + `sender.send_lead`) — build and POST the request
   (right action/method/content-type, CSRF/nonce carried, captcha token slotted).
8. **Classify** (`sender.classify_submission`) — decide `sent | unconfirmed | failed`
   (see below) and, on failure, stamp a **typed reason**.

## The confirmation classifier (why a 200 isn't "sent")

A bare `2xx` is the classic false positive ("verify you are human" pages return
200). The classifier:

- **Positive confirmation marker** present (thank-you / "message sent" / platform
  success JSON) → **`sent`** (`result_code=success_confirmed`).
- **Explicit reject marker** (CleanTalk "not sent", CF7 `mail_failed` /
  `validation_failed` / `spam`) → **`failed`** (retryable or terminal by class).
- **2xx with neither** → **`unconfirmed`**. Terminal, excluded from the success
  count, and **never auto-retried** — a duplicate POST to a server that silently
  accepted the first looks non-human and risks a double-send. Verify a sample by
  inbox.

## Durable queue + exactly-once (`gsa_wrap/http_lane.py` + `store.py`)

- The `leads` table **is** the due-queue (`ix_leads_due`); `row_hash` dedupes.
- `claim_batch` atomically flips a batch to `in_flight` in one transaction, so two
  workers can never claim the same lead → **no double-send**.
- `reclaim_stale` returns `in_flight` rows orphaned by a crash (older than 15 min)
  back to `retry` — crash-safe resume.
- Prescreen negative-cache (`lane_cache`, TTL'd) settles known-dead hosts as
  `skipped` without a probe.
- Every outcome is written back (`send_logs` + lead status) with the typed reason;
  metrics are reconstructable from the store (survive a restart).

## The send gate (`arm`)

Default **unarmed = capture-only**: fetch + find form + fill, **no POST** to real
businesses; only the owned test host (`testform.net`) is POSTed. Arming flips the
campaign `arm` flag and re-queues the captured (`filled`/`dryrun`) rows. The gate
is honoured by every path (tick, ad-hoc drain). `requeue_captured` only touches
`filled`/`dryrun` rows, so a re-arm never re-sends something truly sent.

## Concurrency, proxies, rotation (`gsa_v2/runner.py` + `gsa_clone/proxy.py`)

- A thread pool (sized by `--threads`, env, or auto from the live proxy count) runs
  leads in parallel; each worker thread gets its own transport/connection pool.
- `ProxyPolicy` rotates a proxy per request and **bans** one that fails its
  transport (`ban timeout`), landing the retry on the next live IP. A failure is
  recorded to the proxy-health store the picker reads, so a dead IP isn't re-chosen.
- `HealthSelector` ranks proxies by recent health and skips those in cooldown.
- A transport failure is the proxy's fault → `proxy_dead`, retry on another IP;
  never counted as `sent`.

## Captcha routing (`gsa_wrap/solver_router.py` + `captcha_bypass`)

- **Type routing (the cost saver):** reCAPTCHA **v3** and **Turnstile** are risk
  scores, so attempt 0 POSTs **tokenless**; a paid solve happens only if rejected.
  reCAPTCHA **v2** / **hCaptcha** (real puzzles) solve up front.
- **Net-cost ordering:** providers are ranked by price ÷ recent success-rate (from
  `solver_health`), so a provider that fails half the time never wins on price.
- **Circuit breaker:** a provider over a failure threshold is benched for a cooldown.
- **Token cache:** a solved `(kind, sitekey)` token is cached briefly so a run
  doesn't pay to re-solve the same widget per lead.
- With no keys set, `solve` returns nothing and the lead submits tokenless.

## Typed failure taxonomy (so failures are actionable)

Instead of one coarse `failed_unknown`, every failure is classified once, at the
point of failure, into a typed reason written to both `leads.last_result` and the
`send_logs.result_code`. The frozen map is in
[`reference_test/TYPED-REASONS.md`](../reference_test/TYPED-REASONS.md):

| typed reason | meaning | best route |
|---|---|---|
| `no_form` | HTTP can't see a form (JS/iframe/SPA) | hand to a browser (HTTP retry is futile) |
| `fetch_403` | landing GET refused before HTML | higher IP grade → browser |
| `waf_403` | submit 403 / CF / ASN / bot-fight | ISP/residential grade → browser |
| `endpoint_404` | wrong/empty POST action | resolve endpoint → retry HTTP |
| `validation_reject` | server rejected fields/contract | fix fields → retry HTTP |
| `json_reject` | XHR said spam/mail_failed | retry HTTP |
| `http_422` / `contract_401` | contract / session-token reject | retry HTTP |
| `transient_5xx` / `timeout` | transient | another proxy |
| `captcha` | solved token still rejected | v3/Turnstile → browser+residential |
| `unconfirmed` | 2xx, no confirm page | token-gated settle, **never blind-retry** |

### Escalation ladder (cheap → expensive)
The intended routing when you add grades/lanes: **1) datacenter** (one try) →
**2) ISP/static** for `403`/`429`/ASN-block (one try) → **3) browser** (residential/
mobile for v3/Turnstile). Cap: two HTTP attempts per lead (one per grade), then
browser. Classes that skip straight to browser: `no_form`, v3/non-interactive
Turnstile — HTTP is structurally ~0% there. `unconfirmed` is the exception: never
retried, settle by token/inbox. (This standalone ships the HTTP rungs + the
labelling; the browser lane itself is a separate system, not included.)

## Field coverage

Field mapping is driven by the shipped ident catalogue (`gsa_extract/ident/` +
`spec/form-parse.json`): name/first/last, email, phone, company, subject, message,
and a full **address block** (street/city/state/zip/county/country), title, fax —
plus honeypot label-phrases to avoid, and `<select>` option matching. Unset
required fields are filled from one coherent random identity row (city/zip/state
always agree), and a re-queue of the same lead re-draws the same person
(deterministic seed) so re-sends never change the submitted identity.

## What is deliberately NOT here

- The **browser lane** (Playwright) for JS-rendered forms and v3/Turnstile — a
  separate system in the origin.
- The **web panel / login / 2FA** and the desktop-app bridge — replaced by
  `run_http_lane.py`.
- Any **secrets**: proxies, captcha keys, SSH keys, sending identity. You supply
  your own.
