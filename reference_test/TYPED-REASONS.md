# TYPED-REASONS.md — frozen sub-reason map (task B)

> **Committed with the code that implements it.** One page, frozen. The classifier
> lives in `gsa_clone/gsa_clone/sender.py::typed_reason_for` (+ `TYPED_REASON_RULES`).
> If the code and this table ever disagree, **the table is the spec and the code is
> the bug.** Changing any row is a deliberate, reviewed edit here first.

## Why

`failed_unknown` (3,970 rows) and `field_not_found` (2,633 rows) are coarse: every
sub-cause lives only in the free-text `detail`, so the escalation router (task A)
and the dashboard can't act. This map classifies `(result_code, detail)` **once, at
the point of failure**, into one typed reason. It is written to
`leads.last_result` **and** carried as the `send_logs.result_code` for a failure, so
both the router and the UI bucket at the actionable class.

## Rules (binding)

1. **Map at the origin, for BOTH codes** — `failed_unknown` *and* `field_not_found`.
2. **`unconfirmed` stays token-gated** — never folded into a failure/retry class.
3. Extraction is **most-specific-literal-first**; first match wins. Unmatched → `other`.
4. A typed reason is only stamped on a **failure**; success keeps `success_confirmed`,
   `unconfirmed` keeps `unconfirmed`.
5. **Per-lead, not per-row** — a lead retries 3×; consumers count distinct leads.

## The frozen map

| typed reason | matched `detail` substring(s) | class / route |
|---|---|---|
| `fetch_403` | `fetch http 403` | egress block before HTML → ISP grade → browser |
| `waf_403` | `submit http 403`, `http 429`, `cloudflare`, `cf-mitigated`, `bot fight`, `asn`, `access denied` | WAF/ASN block → ISP grade → browser |
| `dead_domain` | `prescreen dead_domain` | DNS fails → settle in one probe (+negative cache) |
| `endpoint_404` | `submit http 404`, `http 405`, `prescreen unreachable` | wrong/empty action → resolve → retry HTTP |
| `validation_reject` | `submit http 400`, `json ok=false`, `validation_failed`, `status=error`, `reject marker` | contract reject → field fix → retry HTTP |
| `json_reject` | `status=spam`, `mail_failed`, `json status=invalid`, `json status=rejected` | XHR reject → retry HTTP |
| `http_422` | `http 422` | contract reject → retry HTTP |
| `contract_401` | `http 401`, `http 419`, `http 423` | session/nonce/token → retry HTTP |
| `timeout` | `timeout`, `timed out` | transient → another proxy |
| `transient_5xx` | `http 500/502/503/504`, `submit failed`, `fetch failed` | transient → another proxy |
| `captcha` | `captcha`, `recaptcha`, `turnstile` | solved-but-rejected token |
| `no_form` | `no matching form`, `un-modelled js`, `no form` | HTTP can't see the form → **straight to browser** |
| `other` | (fallback) | unclassified |

Extraction is literally most-specific-first over `TYPED_REASON_RULES`, so `timeout`
sits **above** the `transient_5xx` catch-all — `fetch failed: connection timed out`
must type as `timeout`, not `transient_5xx`. When no literal matches, the
`http_status` the caller actually saw is the last resort (403/429 → `waf_403`,
404/405/410 → `endpoint_404`, 400 → `validation_reject`, 401/419/423 →
`contract_401`, 422 → `http_422`, ≥500 → `transient_5xx`); a fail whose `detail`
carries no `http NNN` substring and no status still lands in `other`.

## Live per-lead impact (campaign 6, distinct leads — verified)

| class | distinct leads | right route |
|---|---|---|
| `no_form` (both codes) | **1,825** | straight to browser |
| `waf_403` (+`fetch_403`) | 747 | higher-grade IP, then browser |
| `endpoint_404` | 481 | endpoint resolve → retry HTTP |
| `json_reject` | 445 | retry HTTP after fix |
| `validation_reject` | 412 | field/contract fix → retry HTTP |
| `transient_5xx` (+timeout) | 99 | another proxy |
| `unconfirmed` (untouched) | 659 | token-gated settle |

Counting rows (not leads) over-provisions proxies/browser ~1.5×.
