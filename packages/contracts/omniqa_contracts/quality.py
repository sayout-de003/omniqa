"""Vocabulary of the quality intelligence layer: where a fact comes from, what must always hold, and how far each
quality dimension was really tested."""

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .discovery import SourceRef
from .enums import Confidence, Operation
from .protocol import INPUT_MODELS, ApiAuth
from .scenario import ScenarioSpec


class Provenance(StrEnum):
    """An assumption never turns into a requirement by itself: only a person moves a fact to USER_SPECIFIED."""

    USER_SPECIFIED = "user_specified"
    SOURCE_DERIVED = "source_derived"  # read in code or a schema
    OBSERVED = "observed"  # seen in the running application
    INFERRED = "inferred"  # a reasoned hypothesis, by a rule of thumb or a model
    UNVERIFIED = "unverified"


# A broken rule with one of these origins may use the `specified` oracle. Every other rule stays `heuristic`.
BINDING = {Provenance.USER_SPECIFIED, Provenance.SOURCE_DERIVED}


class Dimension(StrEnum):
    FUNCTIONAL = "functional"
    BUSINESS_LOGIC = "business_logic"
    EXPLORATORY = "exploratory"
    UX = "ux"
    VISUAL = "visual"
    SECURITY = "security"
    PERFORMANCE = "performance"
    ACCESSIBILITY = "accessibility"
    DATA_INTEGRITY = "data_integrity"
    INTEGRATION = "integration"
    RELIABILITY = "reliability"
    PRODUCT = "product"


class DimensionStatus(StrEnum):
    VERIFIED = "verified"
    ISSUES_FOUND = "issues_found"
    PARTIALLY_TESTED = "partially_tested"
    NOT_TESTED = "not_tested"  # never counts as passing
    BLOCKED = "blocked"


class Persona(StrEnum):
    """Test profiles, not a claim to imitate real people."""

    FIRST_TIME = "first_time"
    EXPERIENCED = "experienced"
    IMPATIENT = "impatient"
    ERROR_PRONE = "error_prone"
    MOBILE = "mobile"
    LOW_BANDWIDTH = "low_bandwidth"
    RESTRICTED = "restricted"
    ADMINISTRATOR = "administrator"
    CONCURRENT = "concurrent"
    KEYBOARD = "keyboard"


# ---------------------------------------------------------------- business rules
class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LimitRule(Rule):
    """A field stays inside a range. `max_expression` compares with other fields: "order.captured"."""

    type: Literal["limit"] = "limit"
    entity: str
    field: str
    minimum: float | None = None
    maximum: float | None = None
    exclusive: bool = False
    max_expression: str | None = None
    of: Literal["value", "length"] = Field("value", description="length: characters of a text or entries of a list")


class StateChange(Rule):
    source: str
    to: str
    via: str = Field("", description="'METHOD /path' or the name of the control or function, when known")


class TransitionRule(Rule):
    type: Literal["transitions"] = "transitions"
    entity: str
    field: str
    states: list[str] = Field(min_length=2)
    initial: list[str] = []
    allowed: list[StateChange] = []
    complete: bool = Field(False, description="True only when every change that is not listed is known to be forbidden")


class UniqueRule(Rule):
    type: Literal["unique"] = "unique"
    entity: str
    fields: list[str] = Field(min_length=1)


class FormulaRule(Rule):
    """Arithmetic between fields, in the language of the `expression` assertion: "total == subtotal - discount"."""

    type: Literal["formula"] = "formula"
    entity: str
    expression: str


class OwnershipRule(Rule):
    type: Literal["ownership"] = "ownership"
    entity: str
    owner_field: str = ""
    routes: list[str] = Field([], description="'METHOD /path' that must refuse other owners")


class IdempotencyRule(Rule):
    """Doing it twice has the effect of doing it once."""

    type: Literal["idempotent"] = "idempotent"
    operation: str = Field(description="'METHOD /path'")
    effect: str = ""


class PermissionRule(Rule):
    type: Literal["permission"] = "permission"
    operation: str
    roles: list[str] = Field(description="The only roles that may do it")


class RequiredRule(Rule):
    type: Literal["required"] = "required"
    entity: str
    field: str


class StatementRule(Rule):
    """Known, but nothing here can check it by itself. A person or a mission has to."""

    type: Literal["statement"] = "statement"


RuleDefinition = Annotated[
    LimitRule | TransitionRule | UniqueRule | FormulaRule | OwnershipRule | IdempotencyRule | PermissionRule | RequiredRule
    | StatementRule,
    Field(discriminator="type"),
]


class SourceRule(BaseModel):
    """A rule that repository analysis read in the code. Goes into AnalysisBundle.rules."""

    key: str = Field(description="Stable: type, entity and field, never a line number")
    statement: str = Field(description="One plain sentence")
    definition: RuleDefinition
    confidence: Confidence = Confidence.MEDIUM
    ref: SourceRef


# ---------------------------------------------------------------- stateful API testing (Operation.LOGIC_STATEFUL)
class ApiAction(BaseModel):
    """One operation of the model. `needs` and `gives` connect them, so that a sequence uses real ids."""

    name: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(description="With {name} for a value from `needs`")
    json_schema: dict[str, Any] | None = Field(None, description="Of the body; values are generated from it")
    fixed_body: dict[str, Any] = Field({}, description="Wins over generated values; '{name}' refers to `needs`")
    role: str | None = None
    needs: list[str] = Field([], description="Kinds of values that must exist first, such as order_id")
    gives: dict[str, str] = Field({}, description="kind -> dotted JSON path in the answer")
    reads: str | None = Field(None, description="Entity whose current state the answer shows")
    changes: str | None = Field(None, description="Entity that a success may change")
    expect: list[int] = Field([], description="Statuses that the documentation names. Empty = anything below 500")
    weight: int = 1


class Invariant(BaseModel):
    rule_key: str
    binding: bool = Field(description="From the owner or the source. Otherwise a violation is only a potential bug")
    definition: RuleDefinition


class StatefulInput(BaseModel):
    base_url: str
    api_auth: ApiAuth | None = None
    actions: list[ApiAction] = Field(min_length=1)
    invariants: list[Invariant] = []
    max_examples: int = Field(40, ge=1, le=500)
    max_steps: int = Field(12, ge=2, le=50)
    concurrent: bool = Field(True, description="Also send some changes twice at the same time")
    seed: int = 0


INPUT_MODELS[Operation.LOGIC_STATEFUL] = StatefulInput


class Violation(BaseModel):
    rule_key: str | None = Field(description="None = a server error, which is always wrong")
    message: str
    scenario: ScenarioSpec = Field(description="The shortest sequence that still shows it. The control plane runs it again "
                                   "through the ordinary path before anything is reported")


class StatefulResult(BaseModel):
    sequences: int = 0
    requests: int = 0
    violations: list[Violation] = []
    invariants_checked: dict[str, int] = Field({}, description="rule key -> how often it could be evaluated")
    transitions_seen: list[tuple[str, str, str]] = Field([], description="entity, from, to")
    actions_succeeded: dict[str, int] = Field({}, description="An action that never succeeded was not tested")
    notes: list[str] = []
    seed: int = 0


# ---------------------------------------------------------------- facts for UX review (AuditInput.checks has "ux")
class UxElement(BaseModel):
    ref: str = Field(description="e1, e2, ... inside this capture")
    tag: str
    role: str = ""
    name: str = ""
    text: str = ""
    box: tuple[float, float, float, float] = Field(description="x, y, width, height in CSS pixels")
    visible: bool = True
    interactive: bool = False
    disabled: bool = False
    style: dict[str, str] = Field({}, description="color, background, font_size, font_weight, cursor, border, padding")
    contrast: float | None = None
    landmark: str = ""
    form: str | None = None
    help_text: str = Field("", description="Associated label, description or error text")
    placeholder: str = ""
    label: str = Field("", description="The label a visitor can see beside or above a field")
    input_type: str = ""
    autocomplete: str = ""
    required: bool = False
    marked: Literal["", "required", "optional"] = Field("", description="What the screen itself says about the field")
    filled: bool = Field(False, description="The field came with a value. The value itself is never captured")
    href: str = Field("", description="Path of a link, without its query; '?' at the end says that it had one")
    current: bool = Field(False, description="Marked as the place where the visitor is")
    inline: bool = Field(False, description="A link inside a sentence")
    group: str = Field("", description="The nearest form, dialog, card, row or section")
    line_chars: float | None = Field(None, description="Average characters per line, for text of three lines or more")


class UxMessage(BaseModel):
    text: str
    ref: str | None = Field(None, description="The field it stands beside")
    in_view: bool = True


class UxInteraction(BaseModel):
    """What the screen did when the audit used it. Nothing valid is submitted, and no request leaves on `destructive`."""

    kind: Literal["empty_submit", "click", "destructive"]
    ref: str
    outcome: Literal["native", "messages", "silent", "accepted", "reacted", "confirmed", "unconfirmed", "unknown"] = Field(
        description="native: the browser's own validation message. accepted: the form took it. unconfirmed: a destructive "
                    "control tried to send its request at once")
    messages: list[UxMessage] = []
    invalid_refs: list[str] = []
    focus_ref: str | None = None
    status: int | None = Field(None, description="Of the request that refused the form")
    screenshot_evidence_id: str | None = None


class UxCapture(BaseModel):
    """What one screen offered. JSON content of an EvidenceType.UX_CAPTURE asset."""

    url: str
    route: str
    role: str = "guest"
    viewport: tuple[int, int]
    title: str = ""
    headings: list[tuple[int, str]] = []
    elements: list[UxElement] = []
    text_excerpt: str = ""
    empty_state: bool = Field(False, description="A list, table or feed is present and has no entries")
    empty_text: str = Field("", description="What the screen says about having no entries")
    opaque: bool = Field(False, description="A large part is a frame, a canvas or a closed component that could not be read")
    truncated: bool = Field(False, description="There were more elements than a capture may hold")
    interactions: list[UxInteraction] = []
    not_checked: list[str] = Field([], description="Interactions that were left out, and why")
    scroll_height: float = 0
    screenshot_evidence_id: str | None = None

