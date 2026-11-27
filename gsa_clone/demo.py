"""Offline demo of the clone engine — no network required.

    python3 demo.py

Shows the spec-faithful status model, discovery, and the JS/AJAX simulator
deciding the same bit the binary would.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gsa_clone import status, pipeline, proxy, simulator

print("== status model (FUN_007a625c / FUN_007ba590) ==")
for bit in (status.SENT, status.FORM_FOUND, status.FAILED_JS, status.NO_FORM, status.NO_LINKS):
    print(f"  0x{bit:03x} -> {status.render(bit)!r}")
print("  assemble([sent=1,...]) ->", status.render(status.assemble([1, 1, 1])))
print("  pre_send_ready('~6')   ->", status.pre_send_ready("~6"))

print("\n== simulator dispatch (FUN_007ad914) ==")
for html, name in [('<div class="frm-fluent-form">', "Fluent Forms"),
                   ('<form class="wpcf7">_wpcf7', "Contact Form 7"),
                   ('<div class="elementor">elementor', "Elementor Pro"),
                   ('<plain>', "no match -> 0x100")]:
    m = simulator.dispatch(html, "http://x")
    print(f"  {name:28} -> {m.platform if m else 'FAILED_JS'}")

print("\n== pipeline decisions ==")
page = """<form action="/send" class="wpforms-ajax-form">
  <input name="your-name"><input name="your-email"><textarea name="your-message"></textarea></form>"""
res = pipeline.classify_page(page, "http://site.com/contact")
print(f"  contact page -> 0x{res.bit:03x} {res.status_text!r} ({res.matched_platform})")

print("\n== proxy ==")
print("  timing:", proxy.timing({"wait between search": 0, "ban timeout": 1}))
print("  seed stable per host:", proxy.rotation_seed("http://h/a") == proxy.rotation_seed("http://h/b"))
