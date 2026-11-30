"""Execution errors. API layer (M4) maps these to HTTP codes (SPEC §10.1)."""


class ExecutionError(Exception):
    """Base class; the transaction has been rolled back when this is raised."""


class GrantNotFoundError(ExecutionError):
    pass


class GrantRevokedError(ExecutionError):
    pass


class GrantExpiredError(ExecutionError):
    pass


class InvalidItemStateError(ExecutionError):
    pass


class IdempotencyConflictError(ExecutionError):
    """Same idempotency key, different request fingerprint (HTTP 409)."""


class LedgerGuardViolationError(ExecutionError):
    """A v2 guard trigger (OVER_REFUND / exclusivity) fired: an upstream check was missed."""


class GrantIssueError(ExecutionError):
    """Grant issuance precondition failed (wrong item state, live grant exists, ...)."""


class FactsUnavailableError(ExecutionError):
    """Facts could not be collected (unknown ticket, mismatch, corrupt data): fail closed."""


class LedgerConflictError(ExecutionError):
    """An unexpected ledger constraint fired (e.g. txn_no collision); nothing was booked."""
