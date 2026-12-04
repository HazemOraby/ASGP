class ASGPError(RuntimeError):
    """Base SDK error."""


class VerificationUnavailable(ASGPError):
    """The gateway could not return a trustworthy verification result."""


class RateLimited(VerificationUnavailable):
    """The gateway kept answering ``429`` after the client's retries."""

    def __init__(self, message: str, retry_after_seconds: float | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class RequestRejected(VerificationUnavailable):
    """The gateway refused the request itself (a ``4xx`` other than ``429``); never retried."""

    def __init__(self, message: str, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(message)


class BackendIncompatible(ASGPError):
    """The server is not an ASGP backend, or its version is outside the supported range."""


class IntentTokenUnavailable(ASGPError):
    """The intent token could not be read (for example, its file is missing or empty)."""


class ActionBlocked(ASGPError):
    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        self.reason_codes = reason_codes
        super().__init__(f"ASGP blocked action: {', '.join(reason_codes)}")


class ApprovalRequired(ASGPError):
    """Raised when a tool call needs approval that was not granted."""


class ContentQuarantined(ASGPError):
    """Raised when untrusted content must not be exposed to the agent."""

    def __init__(self, finding_codes: tuple[str, ...]) -> None:
        self.finding_codes = finding_codes
        super().__init__(f"Content quarantined: {', '.join(finding_codes)}")


class ApprovalTimeout(VerificationUnavailable):
    """Nobody approved or rejected the escalated call before the wait ran out."""
