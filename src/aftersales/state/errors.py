"""Service-level errors with their API mapping (SPEC §10.1)."""


class ServiceError(Exception):
    http_status = 409
    code = "CONFLICT"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.code)


class NotFoundError(ServiceError):
    http_status = 404
    code = "NOT_FOUND"


class VersionConflictError(ServiceError):
    code = "VERSION_CONFLICT"


class AlreadyDecidedError(ServiceError):
    code = "ALREADY_DECIDED"


class TicketClosedError(ServiceError):
    code = "TICKET_CLOSED"


class ItemExpiredError(ServiceError):
    http_status = 410
    code = "EXPIRED"


class ItemStaleError(ServiceError):
    code = "STALE"


class AppealLimitError(ServiceError):
    code = "APPEAL_LIMIT"


class UnknownReferenceError(ServiceError):
    """Intake references a customer / order / line that does not exist (or not together)."""

    http_status = 422
    code = "UNKNOWN_REFERENCE"


class AppealParentError(ServiceError):
    http_status = 422
    code = "INVALID_APPEAL_PARENT"


class L2ViolationError(ServiceError):
    http_status = 422
    code = "L2_VIOLATION"


class ReviewerLimitExceededError(ServiceError):
    http_status = 422
    code = "REVIEWER_LIMIT_EXCEEDED"


class InvalidModificationError(ServiceError):
    http_status = 422
    code = "INVALID_MODIFICATION"


class ModeNotSupportedError(ServiceError):
    http_status = 501
    code = "MODE_NOT_IMPLEMENTED"


class ModeMismatchError(ServiceError):
    """The request's mode differs from the mode the ticket was created with."""

    http_status = 409
    code = "MODE_MISMATCH"
