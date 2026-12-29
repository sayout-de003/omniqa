"""Shared vocabulary. The control plane, workers and dashboard all use these exact string values."""

from enum import StrEnum


class EvidenceLevel(StrEnum):
    """PRD section 16 verification hierarchy, strongest first."""

    DETERMINISTIC = "deterministic"  # level 1: explicit assertion on an explicit expected value
    RUNTIME = "runtime"  # level 2: network trace, console error, stack trace
    CORRELATED = "correlated"  # level 3: several independent observations agree
    AI_INTERPRETATION = "ai_interpretation"  # level 4: never enough to confirm a defect


class DiscoverySource(StrEnum):
    UI = "ui"
    API = "api"
    SOURCE = "source"
    SPEC = "spec"
    USER = "user"
    LLM = "llm"


class VerificationStatus(StrEnum):
    OBSERVED = "observed"  # seen at runtime
    INFERRED = "inferred"  # derived from source or spec, not seen running
    NEEDS_VALIDATION = "needs_validation"
    VERIFIED = "verified"  # exercised by a passing scenario
    REJECTED = "rejected"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingClassification(StrEnum):
    CONFIRMED_BUG = "confirmed_bug"
    POTENTIAL_BUG = "potential_bug"
    REGRESSION = "regression"
    SECURITY_VULNERABILITY = "security_vulnerability"
    PERFORMANCE_DEGRADATION = "performance_degradation"
    VISUAL_DEFECT = "visual_defect"
    ACCESSIBILITY_DEFECT = "accessibility_defect"
    INFRASTRUCTURE_FAILURE = "infrastructure_failure"
    ENVIRONMENT_FAILURE = "environment_failure"
    FLAKY_TEST = "flaky_test"
    CONFIGURATION_ISSUE = "configuration_issue"
    UNVERIFIED = "unverified"
    UX_CONCERN = "ux_concern"  # a supported usability problem, not a broken function
    IMPROVEMENT = "improvement"  # advice; never counts as a defect
    EXPECTED_BEHAVIOR = "expected_behavior"  # looked into, and intended


class FailureClassification(StrEnum):
    """Why a job or a scenario did not pass. Only the first is evidence about the customer's application."""

    APPLICATION_FAILURE = "application_failure"
    TEST_DEFECT = "test_defect"  # locator not found, invalid scenario
    ENVIRONMENT_FAILURE = "environment_failure"  # app unreachable, login impossible
    INFRASTRUCTURE_FAILURE = "infrastructure_failure"  # worker, browser or network-proxy fault
    POLICY_BLOCKED = "policy_blocked"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class ExecutionResultStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"  # could not be evaluated: never counted as pass or as defect
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class EvidenceType(StrEnum):
    SCREENSHOT = "screenshot"
    VIDEO = "video"
    TRACE = "trace"
    DOM_SNAPSHOT = "dom_snapshot"
    CONSOLE_LOG = "console_log"
    NETWORK_LOG = "network_log"
    API_EXCHANGE = "api_exchange"
    AXE_REPORT = "axe_report"
    VISUAL_DIFF = "visual_diff"
    ANALYSIS_BUNDLE = "analysis_bundle"  # JSON output of repository.analyze
    DISCOVERY_BUNDLE = "discovery_bundle"  # JSON output of browser.discover
    PATCH = "patch"
    TEST_OUTPUT = "test_output"
    REPORT = "report"
    DEVICE_LOG = "device_log"
    LOAD_REPORT = "load_report"
    SCAN_REPORT = "scan_report"
    DOWNLOAD = "download"  # a file the tested application offered
    UX_CAPTURE = "ux_capture"  # quality.UxCapture
    APP_BUILD = "app_build"  # an APK or a zipped .app that a person uploaded


class Operation(StrEnum):
    BROWSER_DISCOVER = "browser.discover"
    BROWSER_EXECUTE_SCENARIO = "browser.execute_scenario"
    BROWSER_AUDIT = "browser.audit"  # accessibility, visual, security headers, web vitals
    API_EXECUTE_SCENARIO = "api.execute_scenario"
    DESKTOP_EXECUTE_SCENARIO = "desktop.execute_scenario"
    DESKTOP_DISCOVER = "desktop.discover"
    REPOSITORY_ANALYZE = "repository.analyze"
    REPAIR_VERIFY = "repair.verify"
    CONNECTION_CHECK = "connection.check"
    MOBILE_EXECUTE_SCENARIO = "mobile.execute_scenario"
    MOBILE_DISCOVER = "mobile.discover"
    DATABASE_CHECK = "database.check"  # read-only consistency and constraint checks
    PERFORMANCE_LOAD = "performance.load"
    LOGIC_STATEFUL = "logic.stateful"  # generated API sequences, checked against business rules
    SECURITY_SCAN = "security.scan"  # static rules and vulnerable dependencies of a repository


class TestCategory(StrEnum):
    __test__ = False
    FUNCTIONAL = "functional"
    REGRESSION = "regression"
    INTEGRATION = "integration"
    API = "api"
    UI = "ui"
    ACCESSIBILITY = "accessibility"
    VISUAL = "visual"
    SECURITY = "security"
    PERFORMANCE = "performance"
    RELIABILITY = "reliability"
    COMPATIBILITY = "compatibility"
    DATA_INTEGRITY = "data_integrity"
    AUTHORIZATION = "authorization"
    SESSION = "session"
    WORKFLOW = "workflow"
    NEGATIVE = "negative"
    BOUNDARY = "boundary"
    EXPLORATORY = "exploratory"
    BUSINESS_LOGIC = "business_logic"
    CONCURRENCY = "concurrency"
    RESILIENCE = "resilience"
    UX = "ux"


class Autonomy(StrEnum):
    OBSERVE = "observe"  # no state-changing action
    TEST = "test"
    REPAIR = "repair"


class RunStatus(StrEnum):
    QUEUED = "queued"
    ANALYZING = "analyzing"
    DISCOVERING = "discovering"
    PLANNING = "planning"
    RUNNING = "running"
    PAUSED = "paused"
    INVESTIGATING = "investigating"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DEAD = "dead"  # attempts exhausted


TERMINAL_RUN = {RunStatus.COMPLETED, RunStatus.PARTIAL, RunStatus.FAILED, RunStatus.CANCELLED}
TERMINAL_JOB = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.DEAD}
