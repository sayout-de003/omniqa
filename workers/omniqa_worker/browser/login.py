"""Signs in through the user interface, with the account's recipe or by recognising the form."""

import re
import time

from omniqa_contracts.protocol import Account
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator

from ..common import absolute
from ..errors import EnvironmentFailure
from ..http_client import LOGIN_PATHS
from .session import BrowserSession, is_crash

_SIGN_IN = re.compile(r"^\s*(log\s?-?in|sign\s?-?in|my account|einloggen|anmelden|connexion|iniciar sesi[oó]n)\s*$", re.I)
_NEXT = re.compile(r"^\s*(next|continue|log\s?-?in|sign\s?-?in|submit)\b", re.I)
PASSWORD = "input[type=password]"  # noqa: S105 - a selector
USER = ("input[autocomplete=username], input[type=email], input[name*='user' i], input[name*='email' i], "
        "input[name*='login' i], input[id*='email' i], input[id*='user' i], input[type=text], input[type=tel], input:not([type])")


def _shown(s: BrowserSession, css: str) -> Locator | None:
    found = s.page.locator(css).locator("visible=true")
    return found.first if found.count() else None


def dismiss_consent(s: BrowserSession) -> None:
    box = s.page.locator("[id*='cookie' i], [class*='cookie' i], [id*='consent' i], [class*='consent' i]")
    button = box.get_by_role("button", name=re.compile(r"accept|agree|allow|got it|^ok$", re.I)).locator("visible=true")
    try:
        if button.count():
            button.first.click(timeout=2000)
    except PlaywrightError as e:
        if is_crash(e):
            raise


def _open_form(s: BrowserSession, a: Account) -> None:
    if a.login_url:
        s.goto(a.login_url)
        dismiss_consent(s)
        return
    s.goto(s.base_url)
    dismiss_consent(s)
    if _shown(s, PASSWORD):
        return
    for role in ("link", "button"):
        entry = s.page.get_by_role(role, name=_SIGN_IN).locator("visible=true")
        if entry.count():
            entry.first.click()
            s.settle()
            if _shown(s, PASSWORD) or _shown(s, "input[type=email]"):
                return
    for path in LOGIN_PATHS:
        s.goto(absolute(s.base_url, path))
        if (s.document is None or s.document.status < 400) and _shown(s, PASSWORD):
            return
    raise EnvironmentFailure(f"No login form was found for {a.role}. Set the login URL of this account")


def _submit(s: BrowserSession, a: Account, field: Locator) -> None:
    if a.submit_selector:
        s.page.locator(a.submit_selector).first.click()
        return
    form = field.locator("xpath=ancestor::form[1]")
    scope = form if form.count() else s.page
    for button in (scope.locator("button[type=submit], input[type=submit]"), scope.get_by_role("button", name=_NEXT),
                   scope.locator("button:not([type])")):
        shown = button.locator("visible=true")
        if shown.count():
            shown.first.click()
            return
    field.press("Enter")


def login(s: BrowserSession, a: Account) -> None:
    """Raises EnvironmentFailure when the role cannot sign in: without a session nothing can be said about the app."""
    s.ctx.event("login.started", f"Signing in as {a.role}")
    try:
        with s.writes_allowed():
            _open_form(s, a)
            user = s.page.locator(a.username_selector).first if a.username_selector else None
            password_css = a.password_selector or PASSWORD
            password = _shown(s, password_css)
            if user is None:
                form = password.locator("xpath=ancestor::form[1]") if password else None
                scope = form if form is not None and form.count() else s.page
                fields = scope.locator(USER).locator("visible=true")
                user = fields.first if fields.count() else None
            if user is None:
                raise EnvironmentFailure(f"The login form for {a.role} has no user name field")
            user.fill(a.username)
            if password is None:  # the password is asked for on a second screen
                _submit(s, a, user)
                s.page.locator(password_css).locator("visible=true").first.wait_for(timeout=8000)
                password = _shown(s, password_css)
            password.fill(a.password)
            _submit(s, a, password)
            _await_result(s, a, password_css)
    except PlaywrightError as e:
        if is_crash(e):
            raise
        raise EnvironmentFailure(f"Signing in as {a.role} did not work: {str(e).splitlines()[0][:200]}") from None
    s.ctx.event("login.finished", f"Signed in as {a.role}")


def _await_result(s: BrowserSession, a: Account, password_css: str) -> None:
    end = time.monotonic() + 15
    while time.monotonic() < end:
        s.settle(3)
        if s.document is not None and s.document.status >= 500:
            raise EnvironmentFailure(f"The login of {a.role} ended in status {s.document.status}")
        if not _shown(s, password_css):
            return
        alert = s.page.locator("[role=alert], [class*='error' i], [class*='alert' i]").locator("visible=true")
        if alert.count() and alert.first.inner_text().strip():
            break
        s.page.wait_for_timeout(300)
    raise EnvironmentFailure(f"Signing in as {a.role} did not work: the login form is still shown")


def storage_tokens(s: BrowserSession) -> dict[str, str]:
    """Bearer token that a single-page app keeps in web storage, so that API steps act as the same user."""
    token = s.page.evaluate(r"""() => { for (const s of [localStorage, sessionStorage]) for (let i = 0; i < s.length; i++) {
      const k = s.key(i); let v = s.getItem(k) || '';
      if (!/token|jwt|auth/i.test(k)) continue;
      try { const j = JSON.parse(v); v = typeof j === 'string' ? j : j.access_token || j.accessToken || j.token || ''; } catch {}
      if (/^[\w.~+\/=-]{16,}$/.test(v)) return v; } return null; }""")
    if not token:
        return {}
    s.ctx.redactor.add_secret(token)
    return {"Authorization": f"Bearer {token}"}
