"""Scenario schema: structured, executable and adapter-neutral.

Values may contain placeholders the worker resolves at execution time:
  {{unique}}            random token, stable within one execution
  {{account.username}} {{account.password}}   the scenario role's credentials (never logged)
  {{vars.NAME}}         a value captured by an earlier extract step
  {{data.NAME.FIELD}}   a value of the project's test data, from its first row; {{data.NAME.2.FIELD}} from row 2.
                        {{data.persona.FIELD}} is the persona of the scenario's role
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import EvidenceType, Severity, TestCategory

SCENARIO_SCHEMA_VERSION = "1.0"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(Strict):
    """Locator candidates. The worker tries them in PRD priority order:
    role+name, test_id, label, css, text, then coordinates."""

    role: str | None = None
    name: str | None = None
    test_id: str | None = None
    label: str | None = None
    css: str | None = None
    text: str | None = None
    x: float | None = None
    y: float | None = None
    description: str = ""

    @model_validator(mode="after")
    def _some_locator(self):
        if not (self.role or self.test_id or self.label or self.css or self.text or self.x is not None):
            raise ValueError("target needs at least one locator")
        return self


# ---- browser steps ----
class Navigate(Strict):
    action: Literal["navigate"] = "navigate"
    url: str = Field(description="Absolute, or a path resolved against the environment base URL")


class Click(Strict):
    action: Literal["click"] = "click"
    target: Target
    count: int = Field(1, ge=1, le=10, description="Rapid repeated clicks, for duplicate-submission tests")
    button: Literal["left", "right"] = "left"
    double: bool = Field(False, description="One double-click instead of `count` separate clicks")


class Drag(Strict):
    action: Literal["drag"] = "drag"
    target: Target
    to: Target


class Download(Strict):
    """Activates the target and keeps the file it offers. Blocked when no download starts."""

    action: Literal["download"] = "download"
    target: Target


class Fill(Strict):
    action: Literal["fill"] = "fill"
    target: Target
    value: str


class Select(Strict):
    action: Literal["select"] = "select"
    target: Target
    value: str


class SetChecked(Strict):
    action: Literal["set_checked"] = "set_checked"
    target: Target
    checked: bool = True


class Press(Strict):
    action: Literal["press"] = "press"
    key: str
    target: Target | None = None


class Upload(Strict):
    action: Literal["upload"] = "upload"
    target: Target
    filename: str
    content: str = ""
    mime_type: str = "text/plain"


class Hover(Strict):
    action: Literal["hover"] = "hover"
    target: Target


class GoBack(Strict):
    action: Literal["go_back"] = "go_back"


class Reload(Strict):
    action: Literal["reload"] = "reload"


class WaitFor(Strict):
    action: Literal["wait_for"] = "wait_for"
    target: Target | None = None
    milliseconds: int | None = Field(None, ge=0, le=30000)


class Login(Strict):
    """Authenticate as a role using its stored test account. role=None logs out / uses a clean context."""

    action: Literal["login"] = "login"
    role: str | None = None


class HttpRequest(Strict):
    """Usable by both adapters. In the browser adapter it shares the session cookies."""

    action: Literal["http_request"] = "http_request"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    url: str
    headers: dict[str, str] = {}
    query: dict[str, str] = {}
    json_body: Any | None = None
    otherwise: Any | None = Field(None, description="API scenarios only, for a record that a test merely needs: the JSON body to send when "
                                  "the first one is refused or crashes the server. That crash is still recorded")
    form_body: dict[str, str] | None = None
    raw_body: str | None = None
    auth_role: str | None = Field(None, description="Role whose token/cookies to attach; None = anonymous")
    repeat: int = Field(1, ge=1, le=20)
    concurrent: bool = False


class UseSession(Strict):
    """Continue as another visitor, with cookies and tabs of their own. The first use opens the session. The session that
    a scenario starts in is called "main"."""

    action: Literal["use_session"] = "use_session"
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    role: str | None = Field(None, description="Signed in on first use; None = guest")
    same_user_tab: bool = Field(False, description="A second tab that shares the cookies of the current session. Browser only")


class Together(Strict):
    """Sends these requests at the same moment. The checks same_status_all and count_success look at all of them."""

    action: Literal["together"] = "together"
    requests: list[HttpRequest] = Field(min_length=2, max_length=20)


class Conditions(Strict):
    """Browser only. Changes the connection between the browser and the application, until the next `conditions` step."""

    action: Literal["conditions"] = "conditions"
    network: Literal["normal", "slow", "offline"] = "normal"


class Fault(Strict):
    """Browser only. The next `times` matching answers are replaced, to see what the page tells the user. `after_send`
    lets the application process the request and loses only the answer. It does not reach services behind the server."""

    action: Literal["fault"] = "fault"
    url_pattern: str = Field(description="Part of the path, * as a wildcard. Only the application's own hosts")
    method: str | None = None
    answer: Literal["error_500", "error_503", "malformed", "empty", "timeout", "dropped", "after_send"]
    times: int = Field(1, ge=1, le=20)


class Extract(Strict):
    action: Literal["extract"] = "extract"
    var: str
    source: Literal["json", "header", "text", "url", "json_length", "number"] = Field(
        description="json_length: size of the list at `expression`. number: the first number in the text of the CSS selector")
    expression: str = Field("", description="Dotted JSON path, header name, or CSS selector")


class LaunchApp(Strict):
    """Desktop and mobile. The app must be on the job's allowed_apps list."""

    action: Literal["launch_app"] = "launch_app"
    app: str = Field(description="Bundle id, executable path or application name")


class FindRecord(Strict):
    """Browser adapter. Looks for a record the scenario saved: on the page that is open, then in the list, its search, its
    newest-first order and its other pages. Stops on the page that shows the record. The record_* checks read the outcome."""

    action: Literal["find_record"] = "find_record"
    text: str = Field(description="Text that identifies the record")
    list_url: str
    field_name: str = Field("", description="Form field that held the text. Tells whether the list shows this field at all")
    field_label: str = ""
    search: Target | None = Field(None, description="Search box of the list")
    on_page: bool = Field(True, description="Also accept the page that is open now")
    open: bool = Field(False, description="Then open the record")


# ---- mobile steps ----
class Swipe(Strict):
    action: Literal["swipe"] = "swipe"
    direction: Literal["up", "down", "left", "right"]
    target: Target | None = Field(None, description="None = the whole screen")


class DeviceControl(Strict):
    """Mobile adapters only."""

    action: Literal["device"] = "device"
    do: Literal["rotate_landscape", "rotate_portrait", "background", "foreground", "terminate", "network_off", "network_on",
                "grant_permission", "deny_permission"]
    value: str = Field("", description="Permission name, for the two permission actions")


class OpenLink(Strict):
    action: Literal["open_link"] = "open_link"
    url: str = Field(description="Deep link the app under test handles")


StepAction = Annotated[
    Navigate | Click | Fill | Select | SetChecked | Press | Upload | Hover | GoBack | Reload | WaitFor
    | Login | HttpRequest | Extract | LaunchApp | Drag | Download | FindRecord | Swipe | DeviceControl | OpenLink
    | UseSession | Together | Conditions | Fault,
    Field(discriminator="action"),
]


def http_requests(action: BaseModel) -> list[HttpRequest]:
    """The requests that a step sends itself, also those inside `together`."""
    return [action] if isinstance(action, HttpRequest) else list(action.requests) if isinstance(action, Together) else []


class Assertion(Strict):
    """A deterministic check. `kind` fixes the meaning of the other fields.

    url_matches(value=regex) url_not_matches(value=regex)
    text_visible(value) text_absent(value)          visible page text, case-insensitive substring
    element_visible(target) element_absent(target) element_enabled(target)
    element_count(target, op, number)
    http_status(op, number) or http_status(one_of=[..])   last document navigation or http_request
    json_path(expression, op, value)                last http_request body
    json_schema(json_schema)                        last http_request body
    header_present(value=name)
    no_server_error()          no 5xx from an in-scope origin since the scenario began
    no_console_error()         no uncaught JavaScript exception since the scenario began
    state_changed()            last step changed URL, DOM text, open dialogs or sent a request
    field_invalid(target)      browser validity or an associated visible error marks the field invalid
    same_status_all(one_of)    every repeated response of the last http_request has a status in one_of
    count_success(op, number)  number of 2xx among the repeated responses
    response_time_ms(op, number)
    focus_visible()            the focused element is visible and shows that it has the focus
    file_downloaded(value)     name of the last downloaded file, regular expression; op/number compare its size when given
    submit_accepted(target)    the form with this submit control was accepted: it was left, or a success message is shown
    field_value(target, value) the field holds this value
    record_found()             the last find_record found it; not evaluable when the list does not show such a field
    record_shows(value)        the record, wherever it was found, shows this text; not evaluable when it was not found
    record_count(op, number)   how often the list holds the record; not evaluable when it was not found in the list
    record_absent()            the last find_record did not find it, although an earlier one did in the list
    expression(expression)     arithmetic comparison of captured values: "after == before - 1", with + - * / ( ) and, or, not,
                               abs, min, max, round. Names are the vars of extract steps. Not evaluable when one is missing
    app_running()              mobile and desktop: the app under test has not crashed or closed
    """

    kind: Literal[
        "url_matches", "url_not_matches", "text_visible", "text_absent", "element_visible",
        "element_absent", "element_enabled", "element_count", "http_status", "json_path", "json_schema",
        "header_present", "no_server_error", "no_console_error", "state_changed", "field_invalid",
        "same_status_all", "count_success", "response_time_ms", "focus_visible", "file_downloaded", "app_running",
        "submit_accepted", "field_value", "record_found", "record_shows", "record_count", "record_absent",
        "expression",
    ]
    description: str = ""
    target: Target | None = None
    value: Any | None = None
    expression: str | None = None
    op: Literal["eq", "ne", "lt", "lte", "gt", "gte", "contains", "exists"] = "eq"
    number: float | None = None
    one_of: list[int] | None = None
    json_schema: dict[str, Any] | None = None
    severity_if_failed: Severity = Severity.MEDIUM
    oracle: Literal["specified", "universal", "heuristic"] = Field(
        "heuristic",
        description="specified: user, spec or source states it. universal: always wrong (5xx, dead link). "
        "heuristic: convention-based expectation, so a failure alone is only a potential bug.",
    )


class Step(Strict):
    title: str
    do: StepAction
    assertions: list[Assertion] = []
    optional: bool = Field(False, description="A failed action does not block the scenario")
    setup: bool = Field(False, description="Prepares or proves the situation that the scenario needs. When a check of this step "
                        "fails, nothing was tested: the scenario is blocked, not failed. Only a `universal` check still fails it")


class ScenarioSpec(Strict):
    schema_version: str = SCENARIO_SCHEMA_VERSION
    key: str = Field(description="Stable dedup key, e.g. form.login.empty_submit")
    title: str
    objective: str = ""
    feature_key: str | None = None
    category: TestCategory
    risk: Severity = Severity.MEDIUM
    priority: int = Field(3, ge=1, le=5, description="1 = most important")
    adapter: Literal["browser", "api", "desktop", "android", "ios"]
    user_role: str | None = Field(None, description="None = guest")
    preconditions: list[str] = []
    test_data: dict[str, str] = Field({}, description="Values for {{data...}}. Filled with only those that the steps use")
    mutates_state: bool = Field(False, description="Blocked under Observe autonomy")
    destructive: bool = Field(False, description="Deletes or irreversibly changes data; needs approval")
    steps: list[Step] = Field(min_length=1)
    cleanup: list[Step] = []
    expected_results: list[str] = []
    hypothesis: str = Field("", description="What may be wrong, in one sentence. Shown to people, never used as evidence")
    technique: str = Field("", description="How it was designed: state_transition, boundary, double_submit, stale_tab, ...")
    persona: str | None = Field(None, description="quality.Persona. The browser adapter sets viewport, input and connection to match")
    rule_keys: list[str] = Field([], description="Business rules that this scenario tests")
    evidence_requirements: list[EvidenceType] = [EvidenceType.SCREENSHOT, EvidenceType.NETWORK_LOG]
