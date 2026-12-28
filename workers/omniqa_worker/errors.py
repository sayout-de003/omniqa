"""Failures a handler may raise. Only assertions describe the customer's application; none of these do."""

from omniqa_contracts.enums import FailureClassification as F


class WorkerError(Exception):
    classification = F.INFRASTRUCTURE_FAILURE
    retryable = False


class InfrastructureError(WorkerError):
    retryable = True


class EnvironmentFailure(WorkerError):
    """The application cannot be reached or signed in to."""

    classification = F.ENVIRONMENT_FAILURE


class SignInNotAccepted(EnvironmentFailure):
    """The application treats a role as signed out, although the test account signed in. That says nothing about the check."""


class TestDefect(WorkerError):
    """The scenario does not fit the application, for example a locator that matches nothing."""

    __test__ = False
    classification = F.TEST_DEFECT


class PolicyBlocked(WorkerError):
    classification = F.POLICY_BLOCKED


class DeadlineExceeded(WorkerError):
    classification = F.TIMEOUT


class JobCancelled(WorkerError):
    classification = F.CANCELLED
