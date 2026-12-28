"""Payloads of the discovery and analysis bundles. Workers produce them; the control plane ingests them."""

from typing import Any, Literal

from pydantic import BaseModel, Field

from .enums import Confidence, EvidenceLevel, Severity
from .protocol import ApiAuth
from .scenario import Target


class ControlInfo(BaseModel):
    kind: Literal["button", "link", "input", "select", "textarea", "checkbox", "radio", "file", "menu", "other"]
    name: str = ""
    target: Target
    href: str | None = None
    input_type: str | None = None
    field_name: str | None = None
    required: bool = False
    disabled: bool = False
    options: list[str] = []
    attributes: dict[str, str] = Field({}, description="min, max, minlength, maxlength, pattern, accept, placeholder")
    destructive_hint: bool = False
    explored: bool = False


class FormInfo(BaseModel):
    key: str
    name: str = ""
    purpose: Literal["login", "register", "search", "create", "edit", "delete", "upload", "reset", "other"] = "other"
    method: str = "get"
    action: str = ""
    fields: list[ControlInfo] = []
    submit: ControlInfo | None = None


class PageState(BaseModel):
    key: str = Field(description="Stable identity: normalised route + role-independent structure")
    url: str
    route: str = Field(description="Path with ids replaced, e.g. /items/{id}")
    title: str = ""
    heading: str = ""
    status: int | None = None
    roles: list[str] = Field([], description="Roles that reached it; 'guest' when unauthenticated")
    controls: list[ControlInfo] = []
    forms: list[FormInfo] = []
    dialogs: list[str] = []
    text_excerpt: str = ""
    screenshot_evidence_id: str | None = None


class Transition(BaseModel):
    from_key: str
    to_key: str
    action: str
    target: Target | None = None
    role: str = "guest"


class ObservedRequest(BaseModel):
    method: str
    url: str
    route: str
    status: int | None = None
    page_key: str | None = None
    role: str = "guest"
    resource_type: str = ""
    request_content_type: str | None = None
    response_content_type: str | None = None
    duration_ms: float | None = None


class Observation(BaseModel):
    """An anomaly seen while exploring or auditing. The control plane decides whether it becomes a finding."""

    key: str = Field(description="Stable dedup key")
    kind: str = Field(description="server_error, js_exception, broken_link, dead_control, missing_header, axe_violation, "
                      "visual_diff, slow_page, broken_image, horizontal_overflow, ...")
    title: str
    detail: str = ""
    page_url: str = ""
    role: str = "guest"
    severity: Severity = Severity.MEDIUM
    evidence_level: EvidenceLevel = EvidenceLevel.RUNTIME
    reproduction: list[str] = []
    evidence_ids: list[str] = []
    target: Target | None = None
    data: dict[str, Any] = {}


class CoverageStats(BaseModel):
    states_discovered: int = 0
    controls_discovered: int = 0
    controls_explored: int = 0
    actions_taken: int = 0
    actions_skipped_by_policy: int = 0
    stop_reason: str = ""


class DiscoveryBundle(BaseModel):
    schema_version: str = "1.0"
    base_url: str
    pages: list[PageState] = []
    transitions: list[Transition] = []
    requests: list[ObservedRequest] = []
    observations: list[Observation] = []
    external_origins: list[str] = []
    login_ok: dict[str, bool] = Field({}, description="role -> whether login succeeded")
    coverage: CoverageStats = CoverageStats()
    # Raw OpenAPI document if one was found or supplied.
    openapi: dict[str, Any] | None = None
    openapi_url: str | None = None
    # The `__schema` object of a GraphQL introspection, if an endpoint answered one.
    graphql: dict[str, Any] | None = None
    graphql_url: str | None = None
    api_auth: ApiAuth | None = Field(None, description="API sign-in that the application's own pages were seen to use")


# ---- repository analysis ----
class SourceRef(BaseModel):
    path: str
    line_start: int = 1
    line_end: int | None = None
    symbol: str | None = None
    excerpt: str | None = None


class UiElement(BaseModel):
    """A control or form as it is written in a template or component."""

    path: str
    line_start: int
    line_end: int
    tag: str
    text: str = ""
    attributes: dict[str, str] = Field({}, description="id, name, type, aria-label, placeholder, data-testid; literal values only")


class SymbolInfo(BaseModel):
    id: str = Field(description="path::qualified_name")
    name: str
    kind: str
    ref: SourceRef
    calls: list[str] = Field([], description="Unresolved callee names, or symbol ids when resolved")


class RouteInfo(BaseModel):
    kind: Literal["backend", "frontend"]
    method: str | None = None
    path: str
    handler: str | None = Field(None, description="SymbolInfo.id")
    ref: SourceRef
    auth: list[str] = Field([], description="Guards seen on the route, e.g. require_admin")
    framework: str = ""


class ModelInfo(BaseModel):
    name: str
    table: str | None = None
    fields: list[dict[str, Any]] = []
    relationships: list[str] = []
    ref: SourceRef


class TestInfo(BaseModel):
    __test__ = False
    name: str
    kind: str = "unit"
    ref: SourceRef
    covers: list[str] = Field([], description="Symbol ids or route paths the test refers to")


class ApiCall(BaseModel):
    method: str | None = None
    path: str
    ref: SourceRef


class StaticIssue(BaseModel):
    rule: str
    title: str
    severity: Severity
    confidence: Confidence
    category: str = "security"
    ref: SourceRef
    detail: str = ""
    source: SourceRef | None = Field(None, description="Data flow only: where the input enters. `ref` is where it is used")


class AnalysisBundle(BaseModel):
    schema_version: str = "1.0"
    commit_sha: str | None = None
    branch: str | None = None
    languages: dict[str, int] = Field({}, description="language -> file count")
    frameworks: list[str] = []
    dependencies: list[dict[str, str]] = Field([], description="name, version, ecosystem, manifest")
    files: list[dict[str, Any]] = Field([], description="path, language, lines, sha256")
    symbols: list[SymbolInfo] = []
    imports: list[tuple[str, str]] = Field([], description="(importer path, imported path)")
    routes: list[RouteInfo] = []
    api_calls: list[ApiCall] = []
    models: list[ModelInfo] = []
    components: list[SymbolInfo] = []
    elements: list[UiElement] = []
    tests: list[TestInfo] = []
    static_issues: list[StaticIssue] = []
    rules: list[dict[str, Any]] = Field([], description="quality.SourceRule")
    config_keys: list[str] = Field([], description="Environment variable names only, never values")
    unresolved: list[str] = Field([], description="Disclosed limits: dynamic imports, unparsed files, unsupported languages")
