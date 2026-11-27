"""HTML form parser, field-precedence winner rule and value filling.

Proven from ``spec/form-parse.json`` (FUN_007aaf74 parser, FUN_007a9ba0 fill,
FUN_0072b410 input-type enum, FUN_0072b72c geo-source enum). Winner rule:
highest matched-field count, tie-break on exact name/id token hits, first form
wins, require score > 0; honeypot + hidden inputs skipped.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from . import specs

_FP = specs.load("form-parse")
_NAME_WORDS = set(w.lower() for w in _FP["name_label_dictionary"]["literal"].split("|"))
_CAPTCHA_NAMES = [n.strip() for n in _FP["captcha_field_names"]["names"]]

_INPUT_TYPES = _FP["input_type_enum"]["map"]
_GEO = _FP["geo_source_enum"]["map"]

# hidden trap fields (spec/plugins.json): a bot that fills these gets silently
# binned. Detection is by name OR by the visual-hide tells real plugins use
# (class "hp", tabindex=-1, aria-hidden) — distinct from legit hidden inputs
# (_token/form_id) which MUST be carried.
_PLUG = specs.load("plugins")
_HP_NAMES = {h["name"].lower().rstrip("*") for h in _PLUG.get("honeypot_fields", [])}

# label-phrase honeypots (spec/ident fields.json "Empty"): a bot that fills a
# field labelled "leave this field blank" gets silently binned. Matched as a
# case-insensitive substring of the control hint (label/placeholder/name).
_HP_PHRASES = (
    "leave this field empty", "leave this field blank", "do not fill",
    "don't fill", "only fill in if you are not human", "do not fill this out",
    "dieses feld nicht ausfüllen", "this field empty",
    "click-through url", "click through url",
)


def _looks_honeypot_phrase(hint: str) -> bool:
    h = (hint or "").lower()
    return any(p in h for p in _HP_PHRASES)


def _looks_honeypot(name: str, cid: str, cls: str, attrs: dict) -> bool:
    nm = (name or cid or "").lower()
    for hp in _HP_NAMES:
        if hp and (nm == hp or (nm.startswith(hp) and hp.endswith(("_", "["))) 
                   or nm.startswith(hp + "_")):
            return True
    if any(w == "hp" or "honeypot" in w for w in cls.lower().split()):
        return True
    if str(attrs.get("aria-hidden", "")).lower() == "true":
        return True
    if attrs.get("tabindex") == "-1" and str(attrs.get("autocomplete", "")).lower() == "off":
        return True
    style = (attrs.get("style") or "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    return False

# control types that disqualify / are skipped as submittable fields
_SKIP_TYPES = {"hidden", "submit", "button", "image", "reset", "file"}


@dataclass(eq=False)
class FormControl:
    tag: str
    type: str
    name: str
    id: str
    value: str
    hidden: bool
    is_submit: bool
    label: str = ""          # nearest <label> text (for opaque-id forms)
    placeholder: str = ""    # placeholder / aria-label / title fallback
    maxlength: int = 0       # declared max chars (0 = unspecified) — message-gate
    honeypot: bool = False   # hidden trap field — must stay empty
    options: list = field(default_factory=list)  # <select> option values

    def hint(self) -> str:
        """Combined text to classify by (label + placeholder + name/id), lower."""
        return " ".join(p for p in (self.label, self.placeholder, self.name, self.id) if p).lower()


@dataclass
class Form:
    action: str
    method: str
    controls: list[FormControl] = field(default_factory=list)
    fields_found: int = 0
    has_memo: bool = False
    has_submit: bool = False
    type_mask: int = 0
    enctype: str = ""


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._cur: Form | None = None
        self._depth = 0
        self._textarea: FormControl | None = None
        self._label_for: str | None = None   # id a <label for=..> points at
        self._label_text: list[str] = []
        self._wrapping_label = False         # inside a wrapping <label> (no for=)
        self._label_controls: list[FormControl] = []   # controls that started inside it
        self._by_id: dict[str, FormControl] = {}
        self._pending_labels: dict[str, str] = {}   # for=id -> text (label seen before input)
        self._select: FormControl | None = None     # current <select>
        self._select_got = False                     # first non-empty option captured
        self._opt: dict | None = None                # current <option>
        self._opt_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "form":
            self._cur = Form(action=d.get("action", ""),
                             method=(d.get("method") or "get").lower(),
                             enctype=(d.get("enctype") or "").lower())
            self._depth = 1
            return
        if self._cur is None:
            return
        if tag == "label":
            self._label_for = d.get("for")
            self._label_text = []
            self._wrapping_label = not self._label_for
            self._label_controls = []
            return
        if "contenteditable" in d:
            # a contenteditable element is a fillable field (aria-label names it);
            # React/non-semantic builders use these instead of <input>/<textarea>.
            if str(d.get("contenteditable", "")).lower() in ("", "true", "plaintext-only"):
                ce = FormControl(
                    tag=tag,
                    type="text",
                    name=(d.get("name") or d.get("data-k") or ""),
                    id=d.get("id", ""),
                    value="",
                    hidden=False,
                    is_submit=False,
                    placeholder=(d.get("aria-label") or d.get("placeholder") or d.get("title") or ""),
                )
                self._cur.controls.append(ce)
                if ce.id:
                    self._by_id[ce.id] = ce
                    pend = self._pending_labels.get(ce.id)
                    if pend and not ce.label:
                        ce.label = pend
                if not (ce.name or ce.placeholder):
                    self._cur.controls.remove(ce)  # decorative editable, no identity
                return
        if tag in ("input", "textarea", "select"):
            default_type = "textarea" if tag == "textarea" else ("select" if tag == "select" else "text")
            c = FormControl(
                tag=tag,
                type=(d.get("type") or default_type).lower(),
                name=(d.get("name") or d.get("data-k") or ""),
                id=d.get("id", ""),
                value=d.get("value", ""),
                hidden=("type" in d and d.get("type", "").lower() == "hidden")
                or "hidden" in (d.get("class", "") or "").lower(),
                is_submit=(d.get("type", "").lower() == "submit"),
                placeholder=(d.get("placeholder") or d.get("aria-label") or d.get("title") or ""),
                maxlength=int(d.get("maxlength") or 0) if str(d.get("maxlength") or "0").isdigit() else 0,
                honeypot=_looks_honeypot(d.get("name", "") or d.get("data-k", ""), d.get("id", ""),
                                         d.get("class", ""), d),
            )
            self._cur.controls.append(c)
            if self._wrapping_label:
                self._label_controls.append(c)
            if c.id:
                self._by_id[c.id] = c
                pend = self._pending_labels.get(c.id)
                if pend and not c.label:
                    c.label = pend
            if c.is_submit:
                self._cur.has_submit = True
            if c.hidden:
                self._cur.type_mask |= 0x01
            if c.tag == "textarea":
                self._cur.has_memo = True
            if c.type in ("select", "combobox", "radio"):
                self._cur.type_mask |= 0x20
            if c.type == "select":
                self._select = c
                self._select_got = False
        elif tag == "option" and self._select is not None:
            self._opt = dict(attrs)
            self._opt_text = []

    def handle_startendtag(self, tag, attrs):
        if tag == "option" and self._select is not None:
            self._opt = dict(attrs)
            self._opt_text = []
            self._commit_option()
            return
        # XHTML self-closing <input/> etc.: route through the normal handlers
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def _commit_option(self):
        c = self._select
        if c is None:
            self._opt = None
            return
        d = self._opt or {}
        val = d.get("value")
        if val is None:
            val = "".join(self._opt_text).strip()
        if val:
            if val not in c.options:
                c.options.append(val)          # remember every option
        if val and not self._select_got:
            c.value = val
            self._select_got = True
        self._opt = None

    def handle_data(self, data):
        if self._opt is not None and data and data.strip():
            self._opt_text.append(data.strip())
        if data and data.strip() and (self._label_for is not None or self._wrapping_label):
            self._label_text.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "option" and self._opt is not None:
            self._commit_option()
        if tag == "select":
            self._select = None
            self._select_got = False
        if tag == "label" and self._cur is not None:
            text = " ".join(self._label_text)[:80]
            if self._label_for is not None:
                c = self._by_id.get(self._label_for)
                if c is not None:
                    if not c.label:
                        c.label = text
                elif text:
                    self._pending_labels[self._label_for] = text
            elif self._wrapping_label and text:
                # a wrapping <label>Text<input></label> names its control(s)
                for c in self._label_controls:
                    if not c.label:
                        c.label = text
            self._label_for = None
            self._label_text = []
            self._wrapping_label = False
            self._label_controls = []
            return
        if tag == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None
            self._depth = 0


def parse(html: str) -> list[Form]:
    p = _FormParser()
    try:
        p.feed(html)
    except Exception:
        pass
    if p._cur is not None:
        p.forms.append(p._cur)
    # phrase honeypots need the label, which lands only after the whole parse
    for f in p.forms:
        for c in f.controls:
            if not c.honeypot and _looks_honeypot_phrase(c.hint()):
                c.honeypot = True
    return p.forms


def _match_input_tokens(control: FormControl) -> tuple[int, int]:
    """FUN_007aaf74 local counters: (matched_fields, exact_name_hits)."""
    matched = 0
    exact = 0
    tokens = [t for t in re.split(r"[\s_\-\[\]\.]+", (control.name + " " + control.id).lower()) if t]
    for t in tokens:
        if t in _NAME_WORDS:
            matched += 1
            if t == control.name.lower() or t == control.id.lower():
                exact += 1
            else:
                matched += 0  # name-word hit
    # any captcha marker counts as a matched field
    for marker in _CAPTCHA_NAMES:
        if marker and marker.lower().rstrip() in (control.name + control.id).lower():
            matched += 1
    return matched, exact


def winner(forms: list[Form]) -> Form | None:
    """FUN_007aaf74 winner selection: max (matched, exact); first wins on tie.

    The proven rule scores by dictionary name-words, so platform forms whose
    fields are opaque ids (``input_1.3``, ``ff_12``) score 0 and were dropped.
    As a fallback — only when the strict pass finds nothing — pick the most
    contact-like form (a message box and/or an email field), which recovers
    Gravity/CF7-style and custom contact forms without weakening the proven
    rule. Search/newsletter forms (single field, no message) still lose.
    """
    best: Form | None = None
    best_key = (0, 0)
    for form in forms:
        matched = exact = 0
        for c in form.controls:
            if c.hidden or c.is_submit:
                continue
            m, e = _match_input_tokens(c)
            matched += m
            exact += e
        form.fields_found = matched
        key = (matched, exact)
        if matched > 0 and key > best_key:
            best_key = key
            best = form
    if best is not None:
        return best
    return _winner_lenient(forms)


# heuristic hints for the fallback (substring match on name+id, lowercased)
_EMAIL_HINTS = ("email", "e-mail", "mail", "correo")
_MSG_HINTS = ("message", "comment", "enquir", "inquir", "question", "detail",
              "note", "body", "how can we help", "your text")
_TEXT_TYPES = ("", "text", "email", "tel", "phone", "url", "search", "name")


def _contact_score(form: Form) -> tuple[int, int, int, int, int]:
    """Rank a form for the fallback: (has_message, has_email, has_textarea,
    text_like_count, field_count) — higher is better."""
    has_msg = has_email = has_text = text_like = n = 0
    for c in form.controls:
        if c.hidden or c.is_submit:
            continue
        n += 1
        nm = (c.name + " " + c.id).lower()
        if c.type == "email" or any(h in nm for h in _EMAIL_HINTS):
            has_email = 1
        if c.tag == "textarea" or any(h in nm for h in _MSG_HINTS):
            has_msg = 1
        if c.tag == "textarea":
            has_text = 1
        if c.tag == "textarea" or c.type in _TEXT_TYPES:
            text_like += 1
    return has_msg, has_email, has_text, text_like, n


def _winner_lenient(forms: list[Form]) -> Form | None:
    """Fallback pick: the contact-likeliest form.

    Accepts a form when it carries real fillable text — a message box, an email
    field, or at least two text-like inputs — which recovers opaque-id forms
    (``field_1``) and custom contact forms. Rejects cookie-consent forms (all
    checkboxes) and lone search boxes, so we don't "submit" the wrong widget.
    """
    scored = []
    for f in forms:
        s = _contact_score(f)
        if s[0] or s[1] or s[3] >= 2:
            scored.append((s, f))
    if not scored:
        return None
    scored.sort(key=lambda t: t[0], reverse=True)
    return scored[0][1]


# --- value filling (FUN_007a9ba0 / FUN_007aaa30 / FUN_007a9364) ---


def fill_values(control: FormControl, geo_source: int, identity: dict | None = None) -> str:
    """Resolve a value for one control.

    Mirrors the special 'name' -> '%first name% %last name%' case and the
    type/geo dispatch. ``identity`` supplies first/last name etc.
    """
    identity = identity or {}
    label = (control.name or control.id).lower()
    if "name" in re.split(r"[\s_\-\[\]]+", label) and "first" not in label and "last" not in label:
        fn, ln = identity.get("first", ""), identity.get("last", "")
        if fn or ln:
            return f"{fn} {ln}".strip()
    geo_key = {v: k for k, v in _GEO.items()}.get(geo_source)
    if geo_key == "Random Name":
        return identity.get("company") or identity.get("last") or "Company"
    if geo_key and geo_key.startswith("Random "):
        field_name = geo_key.split(" ", 1)[1].lower().replace(" ", "")
        return identity.get(field_name) or identity.get(field_name.rstrip("e")) or ""
    # date/number/{a|b} choice, else echo identity value
    val = control.value or ""
    if val.startswith("{") and val.endswith("}"):
        choices = val[1:-1].split("|")
        return random.choice(choices) if choices else val
    return val


# label/placeholder classifier for opaque-id forms (Gravity ``input_1`` etc.).
# Substring match on the *hint* (label > placeholder > name/id), lowercased.
_HINT_FIELD = (
    ("email", ("e-mail", "email", "correo", "courriel", "mail")),
    ("phone", ("phone", "telephone", "teléfono", "tel", "mobile", "cell", "whatsapp")),
    ("first", ("first name", "firstname", "first-name", "given", "fname", "vorname", "first")),
    ("last", ("last name", "lastname", "last-name", "surname", "family", "lname", "nachname", "last")),
    ("company", ("company", "organisation", "organization", "business", "empresa", "firm")),
    ("name", ("full name", "your name", "name", "nombre", "contact")),
    # address block + honorific + fax (spec/ident fields.json; global token sets)
    ("street", ("address", "adresse", "street", "straße", "strasse", "rue", "calle",
                "rua", "strada", "ulica", "iela", "street address")),
    ("city", ("city", "town", "ciudad", "ville", "stadt", "stad", "cidade", "città",
              "kota", "miasto", "mesto", "gorod", "pilsēta")),
    ("zip", ("zip", "zip code", "postcode", "postal code", "post code", "postalcode",
             "plz", "postal", "postnummer", "postleitzahl", "pos")),
    ("state", ("state", "bundesland", "province", "provincia", "región", "region")),
    ("country", ("country", "pays", "país", "land", "nation", "negara", "paese")),
    ("county", ("county", "comté", "comtat", "condado", "contea", "concelho",
                "županija", "bezirk", "fylke", "hrabstwo")),
    ("title", ("title", "salutation", "anrede", "titre", "mr", "mrs", "ms", "dr")),
    ("fax", ("fax", "telefax", "facsimile")),
    ("website", ("website", "web site", "url", "domain", "http")),
    ("subject", ("subject", "regarding", "betreff", "asunto", "interest", "project type")),
    ("consent", ("agree", "consent", "privacy", "terms", "accept", "gdpr", "authorize")),
    ("message", ("message", "comment", "enquir", "inquir", "question", "detail",
                 "note", "how can we help", "how may we help", "your text", "nachricht",
                 "mensaje", "tell us", "help you", "remarks", "info")),
)

# slots whose needles must match on a word boundary (so "gate" never fires
# inside "gated", "postal" never inside "position", "land" never in "landline")
_BOUNDARY_SLOTS = {"street", "city", "zip", "state", "country", "county", "title", "fax"}


def classify_hint(control: "FormControl") -> str | None:
    """Map a control to an identity slot by its label/placeholder/name text.

    Input type wins for the unambiguous cases (email/tel/url), which stops a
    placeholder like ``john@company.com`` or a ``tel`` name from misfiling.
    """
    if control.type == "email":
        return "email"
    if control.type in ("tel", "phone"):
        return "phone"
    if control.type == "url":
        return "website"
    nm = (control.name + " " + control.id).lower()
    # A captcha response carrier is not the message: CF7 ships
    # `g-recaptcha-response` as a <textarea>, WPForms `wpforms[recaptcha]`.
    # Left as "message" it swallows the pitch and the token field stays empty.
    if "recaptcha" in nm or "captcha" in nm or "turnstile" in nm or "h-captcha" in nm:
        return None
    if control.tag == "textarea":
        return "message"
    h = control.hint()
    if not h:
        return None
    # "full name" / "fullname" / "first and last name" -> one name field
    if "name" in h and ("full" in h or ("first" in h and "last" in h)):
        return "name"
    for slot, needles in _HINT_FIELD:
        if slot in _BOUNDARY_SLOTS:
            for n in needles:
                if re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", h):
                    return slot
        elif any(n in h for n in needles):
            return slot
    return None
