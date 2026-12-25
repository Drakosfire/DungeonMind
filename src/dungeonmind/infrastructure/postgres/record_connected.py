"""Exact shape of a new object with one directed link to an existing object."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from dungeonmind.contracts.vnext.domain import Assertion, AssertionV2, EntityRefValue
from dungeonmind.domain.errors import PersistenceIntegrityError


@dataclass(frozen=True, slots=True)
class ConnectedCreation:
    existing_id: str
    predicate: str
    new_object_end: Literal["source", "target"]

    def verify(self, created_id: str, claims: Sequence[Assertion | AssertionV2]) -> str:
        """Return the sole relationship ID after checking every changed assertion."""
        if self.new_object_end not in ("source", "target") or self.existing_id == created_id:
            raise PersistenceIntegrityError("invalid connected creation endpoints")
        source, target = (
            (created_id, self.existing_id)
            if self.new_object_end == "source"
            else (self.existing_id, created_id)
        )
        link = None
        for row in claims:
            if isinstance(row.value, EntityRefValue):
                if (
                    link is not None
                    or row.subject_entity_id != source
                    or row.predicate != self.predicate
                    or row.value.entity_id != target
                ):
                    raise PersistenceIntegrityError("connected creation differs from intent")
                link = row.assertion_id
            elif row.subject_entity_id != created_id:
                raise PersistenceIntegrityError("unexpected connected creation subject")
        if link is None or len(claims) < 2:
            raise PersistenceIntegrityError("expected object facts and one link")
        return link
