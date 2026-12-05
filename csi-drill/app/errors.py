"""Shared HTTP-facing error types.

``ConflictError`` (409), ``UnprocessableError`` (422) and ``NotFoundError``
(404) are mapped to JSON responses in ``app.main``. They live in their own
module because both the expansion drills and the cross-AZ provisioning drill
raise them.
"""
from __future__ import annotations


class ConflictError(Exception):
    """A 409-class business rule violation."""


class UnprocessableError(Exception):
    """A 422-class request that the drill refuses to process."""


class NotFoundError(Exception):
    """A 404-class lookup failure (unknown zone, order or disk operation)."""
