"""Unified exception hierarchy and error helpers for ansible-know."""

from __future__ import annotations


class AnsibleKnowError(Exception):
    """Base exception for all ansible-know errors."""


class AnsibleDocError(AnsibleKnowError):
    """Raised when ansible-doc fails or returns unexpected output."""


class CollectionNotFoundError(AnsibleDocError):
    """Module or collection not found locally — triggers Galaxy fallback."""


class GalaxyError(AnsibleKnowError):
    """Raised when a Galaxy API request fails."""


class CollectionInstallError(AnsibleKnowError):
    """Raised when ansible-galaxy collection install fails."""


class ValidationError(AnsibleKnowError):
    """Raised when tool input fails validation."""


class MissingHandleError(AnsibleKnowError):
    """Raised when a remote connection has no collection_handle to resolve."""

    def __init__(
        self,
        message: str = (
            "collection_handle is required on remote connections. "
            "Call ensure_collection first and pass the returned handle."
        ),
    ) -> None:
        super().__init__(message)


class UnknownHandleError(AnsibleKnowError):
    """Raised when a well-formed collection_handle has no registered session."""

    def __init__(
        self,
        message: str = (
            "Unknown or expired collection_handle. Call ensure_collection to obtain a fresh handle."
        ),
    ) -> None:
        super().__init__(message)


class InvalidHandleError(AnsibleKnowError):
    """Raised when a collection_handle fails the format check."""

    def __init__(self, message: str = "Malformed collection_handle.") -> None:
        super().__init__(message)


_MISSING_COLLECTION_PATTERNS = ("has no attribute", "was not found", "could not be found")


def request_error_provenance(exc: BaseException) -> str:
    """Typed, credential-safe provenance suffix for GalaxyError messages.

    Records only the exception *type* name — exception messages can embed
    credentials (header values, URLs with embedded tokens) and must never
    reach client-visible errors (#298 review). The format is a contract
    with the advisory-network soft-skip classifier in
    ``tests/integration/conftest.py`` (``Last request error: <Type>.``).
    """
    return f"Last request error: {type(exc).__name__}."


def collection_hint(namespace: str) -> str:
    return (
        f" Collection '{namespace}' not installed locally. "
        f"Use ensure_collection('{namespace}') to install it from Ansible Galaxy "
        f"(latest version, or specify version='X.Y.Z')."
    )


def is_missing_collection_error(error_msg: str) -> bool:
    """Check if an error message indicates a missing/not-found collection or module."""
    msg_lower = error_msg.lower()
    return any(p in msg_lower for p in _MISSING_COLLECTION_PATTERNS)


def maybe_add_hint(error_msg: str, namespace: str | None) -> str:
    if namespace and is_missing_collection_error(error_msg):
        return error_msg + collection_hint(namespace)
    return error_msg
