"""Small helpers shared by the generators."""

import re

from omniqa_contracts.discovery import ControlInfo, FormInfo
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import (
    Assertion,
    Click,
    Fill,
    HttpRequest,
    Login,
    Navigate,
    ScenarioSpec,
    Select,
    SetChecked,
    Step,
    Target,
    Upload,
)

UNIQUE = "{{unique}}"


def check(kind: str, description: str, oracle: str = "heuristic", severity: S = S.MEDIUM, **kw) -> Assertion:
    return Assertion(kind=kind, description=description, oracle=oracle, severity_if_failed=severity, **kw)


def no_5xx(severity: S = S.HIGH) -> Assertion:
    return check("no_server_error", "The server does not return a 5xx error", "universal", severity)


def no_js_error() -> Assertion:
    return check("no_console_error", "No uncaught JavaScript error", "universal", S.MEDIUM)


def go(url: str, *asserts: Assertion, title: str | None = None) -> Step:
    return Step(title=title or f"Open {url}", do=Navigate(url=url), assertions=list(asserts))


def login(role: str | None) -> Step:
    # Always explicit, so that a scenario states its identity instead of relying on the worker's starting state.
    return Step(title=f"Sign in as {role}" if role else "Start signed out", do=Login(role=role))


def click(target: Target, title: str, *asserts: Assertion, count: int = 1, optional: bool = False) -> Step:
    return Step(title=title, do=Click(target=target, count=count), assertions=list(asserts), optional=optional)


def request(method: str, url: str, title: str, *asserts: Assertion, **kw) -> Step:
    return Step(title=title, do=HttpRequest(method=method, url=url, **kw), assertions=list(asserts))


def spec(key: str, title: str, category: T, steps: list[Step], **kw) -> ScenarioSpec:
    kw.setdefault("adapter", "browser")
    kw.setdefault("expected_results", [a.description for s in steps for a in s.assertions if a.description])
    return ScenarioSpec(key=key[:300], title=title[:300], category=category, steps=steps, **kw)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "x"


# ---------------------------------------------------------------- form values
def hint(c: ControlInfo) -> str:
    return f"{c.field_name or ''} {c.name} {c.attributes.get('placeholder', '')}".lower()


def is_email(c: ControlInfo) -> bool:
    return c.input_type == "email" or "email" in hint(c) or "e-mail" in hint(c)


def is_number(c: ControlInfo) -> bool:
    return c.input_type in ("number", "range")


def is_text(c: ControlInfo) -> bool:
    return (c.kind == "textarea" or (c.kind == "input" and c.input_type in (None, "", "text"))) and not is_email(c)


def is_quantity(c: ControlInfo) -> bool:
    return bool(re.search(r"\b(price|quantity|qty|amount|stock|count|age|cost|total|seats?|units?)\b", re.sub(r"[_-]", " ", hint(c))))


def number_attr(c: ControlInfo, name: str) -> float | None:
    try:
        return float(c.attributes[name])
    except (KeyError, ValueError):
        return None


def fmt(n: float) -> str:
    return str(int(n)) if n == int(n) else str(n)


def valid_value(c: ControlInfo) -> str | None:
    """A value a correct form accepts, or None when the control needs no input."""
    if c.kind == "select":
        real = [o for o in c.options if o.strip() and not re.match(r"(?i)^(--|select|choose|please|all\b|any\b)", o.strip())]
        now = c.attributes.get("selected")  # another choice could change a record that others need
        return now if now in real else real[0] if real else None
    if c.kind not in ("input", "textarea"):
        return None
    kind, text = c.input_type or "text", hint(c)
    if is_email(c):
        return f"omniqa-{UNIQUE}@example.com"
    if kind == "password":
        return f"Omniqa-9!{UNIQUE}"
    if is_number(c):
        lo, hi = number_attr(c, "min"), number_attr(c, "max")
        n = max(lo if lo is not None else 1, 1) if hi is None or hi >= 1 else (lo if lo is not None else hi)
        return fmt(n)
    fixed = {"date": "2027-03-15", "datetime-local": "2027-03-15T10:00", "time": "10:00", "month": "2027-03",
             "week": "2027-W11", "url": "https://example.com/", "color": "#336699", "tel": "+15550100123"}
    if kind in fixed:
        return fixed[kind]
    if re.search(r"phone|mobile", text):
        return "+15550100123"
    if re.search(r"zip|postal|pin ?code", text):
        return "560001"
    if is_quantity(c):
        return "1"
    limit = number_attr(c, "maxlength")
    if re.search(r"\b(sku|code|slug|username|user name|handle|id)\b", text) or (limit and limit < 24):
        return UNIQUE
    return f"Omniqa {UNIQUE}"


def changes_access(form: FormInfo) -> bool:
    """Only sets what an existing account may do. Using it could take the rights of a test account away."""
    fields = [c for c in form.fields if c.input_type != "hidden"]
    return bool(fields) and all(c.kind in ("select", "checkbox", "radio") for c in fields) and any(
        re.search(r"\b(roles?|permissions?|privileges?|access)\b", re.sub(r"[_-]", " ", hint(c))) for c in fields)


def fill_step(c: ControlInfo, value: str) -> Step:
    label = c.name or c.field_name or "field"
    if c.kind == "select":
        return Step(title=f"Choose {value} in {label}", do=Select(target=c.target, value=value))
    return Step(title=f"Fill {label}", do=Fill(target=c.target, value=value))


def fill_form(form: FormInfo, overrides: dict[int, str] | None = None, skip: set[int] = frozenset()) -> list[Step]:
    """Steps that complete every field with a valid value, except the given overrides."""
    steps = []
    for i, c in enumerate(form.fields):
        if i in skip or c.disabled or c.input_type == "hidden":
            continue
        if overrides and i in overrides:
            steps.append(fill_step(c, overrides[i]))
        elif c.kind == "checkbox" and (c.required or re.search(r"terms|agree|consent", hint(c))):
            steps.append(Step(title=f"Tick {c.name}", do=SetChecked(target=c.target)))
        elif c.kind == "file":
            steps.append(upload_step(c, "omniqa-sample"))
        elif (v := valid_value(c)) is not None:
            steps.append(fill_step(c, v))
    return steps


_FILES = {".csv": ("text/csv", "name,value\nomniqa,1\n"), ".json": ("application/json", '{"name": "omniqa"}'),
          ".txt": ("text/plain", "OmniQA sample file\n"), ".md": ("text/markdown", "# OmniQA sample\n"),
          ".svg": ("image/svg+xml", '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"/>')}


def sample_file(c: ControlInfo) -> tuple[str, str, str] | None:
    """(extension, mime type, content) that satisfies `accept`. None when it only takes binary formats."""
    accept = [a.strip().lower() for a in c.attributes.get("accept", "").split(",") if a.strip()]
    if not accept:
        return (".txt", *_FILES[".txt"])
    for ext, (mime, content) in _FILES.items():
        if ext in accept or mime in accept or f"{mime.split('/')[0]}/*" in accept:
            return ext, mime, content
    return None


def upload_step(c: ControlInfo, stem: str, *, content: str | None = None) -> Step:
    ext, mime, body = sample_file(c) or (".txt", *_FILES[".txt"])
    return Step(title=f"Choose a file for {c.name or 'upload'}", do=Upload(
        target=c.target, filename=stem + ext, content=body if content is None else content, mime_type=mime))


def accepted(form: FormInfo, severity: S = S.MEDIUM) -> Assertion:
    """What the scenario typed is valid as far as the form tells, but the application may have rules it does not show."""
    return check("submit_accepted", "The form is accepted", severity=severity, target=form.submit.target if form.submit else None)


def submit(form: FormInfo, *asserts: Assertion, count: int = 1) -> Step:
    if form.submit is None:
        raise ValueError("form has no submit control")
    return click(form.submit.target, f"Submit the {form.name or form.purpose} form", *asserts, count=count)

