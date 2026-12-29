"""Validation reuse for exact assertion bodies decoded from PostgreSQL JSON."""

from typing import Any, TypeVar

from dungeonmind.contracts.vnext.domain import (
    Assertion,
    AssertionMetadata,
    AssertionMetadataV2,
    AssertionV2,
)

_Assertion = TypeVar("_Assertion", Assertion, AssertionV2)


def _validate_assertion_row(
    model: type[_Assertion],
    body: Any,
    metadata: dict[str, AssertionMetadata | AssertionMetadataV2],
) -> _Assertion:
    """Share validated metadata within a batch of one assertion schema."""
    raw = body.get("metadata") if type(body) is dict else None
    if type(raw) is not dict:
        return model.model_validate(body)
    # PostgreSQL decodes JSON as built-in values. Their repr distinguishes
    # integer and floating-point values, including the sign of zero.
    key = repr(raw)
    shared = metadata.get(key)
    if shared is not None:
        return model.model_validate({**body, "metadata": shared})
    assertion = model.model_validate(body)
    metadata[key] = assertion.metadata
    return assertion
