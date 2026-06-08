class ConflictError(Exception):
    """Raised when an operation violates a uniqueness constraint."""


class ValidationError(Exception):
    """Raised when an operation violates a business rule (bad request input)."""
