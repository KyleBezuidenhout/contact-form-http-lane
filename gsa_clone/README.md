# gsa_clone

A 1:1 reimplementation of the **GSA Website Contact** engine, built **only** from the
verified spec artefacts in [`../gsa_extract/spec`](../gsa_extract/spec) (which cite raw
binary VAs/offsets and pass `verify_decompiled.py`). Nothing is invented.

## Modules → spec provenance

| module | mirrors (binary) | spec |
|---|---|---|
| `status.py` | `FUN_007a625c`/`FUN_007ba590`/`FUN_007b63a8`/`FUN_007bc335` | `status-bitmask.json` |
| `discovery.py` | `FUN_007b2834`/`FUN_007a9304`/`FUN_007b25f0`/`FUN_007b257c`/`FUN_0077e46c`/`FUN_007b3194` | `contact-discovery.json` |
| `forms.py` | `FUN_007aaf74`/`FUN_007a9ba0`/`FUN_0072b410`/`FUN_0072b72c` | `form-parse.json` |
| `simulator.py` | `FUN_007ad914` | `simulator-dispatch.json` |
| `proxy.py` | `FUN_00761744`/`FUN_00593350`/`FUN_007a02d4` | `proxy-timing.json` |
| `pipeline.py` | stage machine (§7) | `MASTER-SPEC.md` |

## Run the tests

```bash
cd gsa_clone
python3 -m pytest tests -q
```

The suite asserts observable behaviour only (status strings, winner rule, dispatch,
clamps, seed stability) so it stays honest against the specs.

## Scope note

This is the **pure engine** (the hidden logic). It is deliberately decoupled from the
existing `gsa_wrap` control plane (`contact_form_bypass/gsa_wrap`), which drives the real
`.exe` via the import/export file channel. The end goal is to swap the data plane from
"running WebContact.exe" to "running this engine".
