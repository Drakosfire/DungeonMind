"""Targeted immutable source/provenance snapshots for vNext candidate admission."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Generic, Literal, NamedTuple, TypeVar

from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.domain.canonical import canonical_json, canonical_sha256
from dungeonmind.domain.errors import PersistenceIntegrityError

from .errors import KnowledgeReadContextIntegrityError

_ModelT = TypeVar("_ModelT", SourceArtifactV3, SourceRevisionV2)


class _SourceVisibilityFact(NamedTuple):
    kind: Literal["public", "labels_any", "labels_all"]
    labels: tuple[str, ...]


class _ArtifactFact(NamedTuple):
    source_artifact_id: str
    source_classification: str
    current_revision_id: str | None
    authority: Literal["primary", "derived", "reference"]
    status: Literal["active", "superseded", "retracted"]
    visibility: _SourceVisibilityFact
    annotation_schemas: tuple[str, ...]
    visibility_json: str
    wire_json: str

    @classmethod
    def from_model(cls, model: SourceArtifactV3) -> _ArtifactFact:
        payload = model.model_dump(mode="json")
        visibility = model.visibility
        return cls(
            model.source_artifact_id, model.source_classification, model.current_revision_id,
            model.authority, model.status,
            _SourceVisibilityFact(
                visibility.kind, () if visibility.kind == "public" else tuple(visibility.labels),
            ),
            tuple(entry.schema_term for entry in model.domain_metadata),
            canonical_json(payload["visibility"]), canonical_json(payload),
        )

    def to_model(self) -> SourceArtifactV3:
        return SourceArtifactV3.model_validate_json(self.wire_json)


class _RevisionFact(NamedTuple):
    source_revision_id: str
    source_artifact_id: str
    content_sha256: str
    body_storage: str
    wire_json: str

    @classmethod
    def from_model(cls, model: SourceRevisionV2) -> _RevisionFact:
        return cls(
            model.source_revision_id, model.source_artifact_id, model.content_sha256,
            model.body_storage, canonical_json(model.model_dump(mode="json")),
        )

    def to_model(self) -> SourceRevisionV2:
        return SourceRevisionV2.model_validate_json(self.wire_json)


_FactT = TypeVar("_FactT", _ArtifactFact, _RevisionFact)


def _seal_facts(facts: Mapping[str, _FactT]) -> Mapping[str, _FactT]:
    return MappingProxyType(dict(sorted(facts.items())))


@dataclass(frozen=True, slots=True, eq=False)
class _ProvenanceWireMap(Mapping[str, _ModelT], Generic[_ModelT, _FactT]):
    """Expose detached wire models to policy and public callers."""

    facts: Mapping[str, _FactT]
    to_model: Callable[[_FactT], _ModelT]

    def __getitem__(self, key: str) -> _ModelT:
        return self.to_model(self.facts[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self.facts)

    def __len__(self) -> int:
        return len(self.facts)

    def __contains__(self, key: object) -> bool:
        return key in self.facts


def _assert_source_identity(
    *,
    artifact_id: str,
    artifact: SourceArtifactV3 | _ArtifactFact,
) -> None:
    if artifact.source_artifact_id != artifact_id:
        raise KnowledgeReadContextIntegrityError(
            f"source artifact identity mismatch: map key {artifact_id!r} != "
            f"source_artifact_id {artifact.source_artifact_id!r}"
        )


def _assert_revision_identity(
    *,
    revision_id: str,
    revision: SourceRevisionV2 | _RevisionFact,
) -> None:
    if revision.source_revision_id != revision_id:
        raise KnowledgeReadContextIntegrityError(
            f"source revision identity mismatch: map key {revision_id!r} != "
            f"source_revision_id {revision.source_revision_id!r}"
        )


def validate_provenance_snapshot_integrity(
    snapshot: KnowledgeProvenanceSnapshot,
    *,
    expected_artifact_ids: Sequence[str] | None = None,
    expected_revision_ids: Sequence[str] | None = None,
) -> None:
    """Fail-closed identity checks for any reader-produced provenance snapshot.

    When ``expected_*`` IDs are supplied (candidate-derived dependency sets), the
    snapshot's self-declared ``requested_*`` tuples must match them exactly so a
    custom reader cannot widen the authority surface exposed to admission/policy.
    """

    if expected_artifact_ids is not None:
        expected_artifacts = tuple(sorted(set(expected_artifact_ids)))
        if snapshot.requested_artifact_ids != expected_artifacts:
            raise KnowledgeReadContextIntegrityError(
                "provenance requested_artifact_ids do not match candidate-derived dependencies"
            )
    if expected_revision_ids is not None:
        expected_revisions = tuple(sorted(set(expected_revision_ids)))
        if snapshot.requested_revision_ids != expected_revisions:
            raise KnowledgeReadContextIntegrityError(
                "provenance requested_revision_ids do not match candidate-derived dependencies"
            )

    requested_artifacts = frozenset(snapshot.requested_artifact_ids)
    requested_revisions = frozenset(snapshot.requested_revision_ids)

    for artifact_id, artifact in snapshot._artifact_facts.items():
        if artifact_id not in requested_artifacts:
            raise KnowledgeReadContextIntegrityError(
                f"unexpected artifact id in provenance snapshot: {artifact_id!r}"
            )
        _assert_source_identity(artifact_id=artifact_id, artifact=artifact)

    for revision_id, revision in snapshot._revision_facts.items():
        if revision_id not in requested_revisions:
            raise KnowledgeReadContextIntegrityError(
                f"unexpected revision id in provenance snapshot: {revision_id!r}"
            )
        _assert_revision_identity(revision_id=revision_id, revision=revision)

    for artifact_id in requested_artifacts:
        if (
            artifact_id not in snapshot._artifact_facts
            and artifact_id not in snapshot.missing_artifact_ids
        ):
            raise KnowledgeReadContextIntegrityError(
                f"requested artifact id neither present nor missing: {artifact_id!r}"
            )

    for revision_id in requested_revisions:
        if (
            revision_id not in snapshot._revision_facts
            and revision_id not in snapshot.missing_revision_ids
        ):
            raise KnowledgeReadContextIntegrityError(
                f"requested revision id neither present nor missing: {revision_id!r}"
            )


def provenance_snapshot_fingerprint(
    *,
    artifacts: Mapping[str, SourceArtifactV3 | _ArtifactFact],
    revisions: Mapping[str, SourceRevisionV2 | _RevisionFact],
    requested_artifact_ids: tuple[str, ...],
    requested_revision_ids: tuple[str, ...],
    missing_artifact_ids: tuple[str, ...],
    missing_revision_ids: tuple[str, ...],
) -> str:
    return canonical_sha256(
        {
            "artifacts": {
                artifact_id: (json.loads(artifact.wire_json) if isinstance(artifact, _ArtifactFact)
                              else artifact.model_dump(mode="json"))
                for artifact_id, artifact in sorted(artifacts.items())
            },
            "revisions": {
                revision_id: (json.loads(revision.wire_json) if isinstance(revision, _RevisionFact)
                              else revision.model_dump(mode="json"))
                for revision_id, revision in sorted(revisions.items())
            },
            "requested_artifact_ids": list(requested_artifact_ids),
            "requested_revision_ids": list(requested_revision_ids),
            "missing_artifact_ids": list(missing_artifact_ids),
            "missing_revision_ids": list(missing_revision_ids),
        }
    )


def coherent_epoch_view_fingerprint(*, epoch: int) -> str:
    """Stable fingerprint for a coherent view pinned at one store generation."""

    return canonical_sha256({"pinned_generation": epoch})


@dataclass(frozen=True, slots=True)
class KnowledgeProvenanceSnapshot:
    """Immutable coherent view of requested source identity for one admission operation."""

    artifacts_by_id: Mapping[str, SourceArtifactV3]
    revisions_by_id: Mapping[str, SourceRevisionV2]
    requested_artifact_ids: tuple[str, ...]
    requested_revision_ids: tuple[str, ...]
    missing_artifact_ids: tuple[str, ...]
    missing_revision_ids: tuple[str, ...]
    fingerprint: str

    _artifact_facts: Mapping[str, _ArtifactFact] = field(init=False, repr=False, compare=False)
    _revision_facts: Mapping[str, _RevisionFact] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        artifacts = self.artifacts_by_id
        if type(artifacts) is not _ProvenanceWireMap:
            artifacts = _ProvenanceWireMap(_seal_facts({
                key: _ArtifactFact.from_model(value) for key, value in artifacts.items()
            }), _ArtifactFact.to_model)
        revisions = self.revisions_by_id
        if type(revisions) is not _ProvenanceWireMap:
            revisions = _ProvenanceWireMap(_seal_facts({
                key: _RevisionFact.from_model(value) for key, value in revisions.items()
            }), _RevisionFact.to_model)
        object.__setattr__(self, "artifacts_by_id", artifacts)
        object.__setattr__(self, "revisions_by_id", revisions)
        object.__setattr__(self, "_artifact_facts", artifacts.facts)
        object.__setattr__(self, "_revision_facts", revisions.facts)

    def _for_custom_policy(self) -> KnowledgeProvenanceSnapshot:
        # Detach the snapshot and wire wrappers. Tuple facts and their read-only maps can be shared.
        return replace(
            self,
            artifacts_by_id=_ProvenanceWireMap(self._artifact_facts, _ArtifactFact.to_model),
            revisions_by_id=_ProvenanceWireMap(self._revision_facts, _RevisionFact.to_model),
        )

    def get_artifact(self, artifact_id: str) -> SourceArtifactV3 | None:
        return self.artifacts_by_id.get(artifact_id)

    def get_revision(self, revision_id: str) -> SourceRevisionV2 | None:
        return self.revisions_by_id.get(revision_id)


class _GenerationCounter:
    __slots__ = ("value",)

    def __init__(self) -> None:
        self.value = 0

    def bump(self) -> int:
        self.value += 1
        return self.value


class _VersionedModelStore(Generic[_ModelT, _FactT]):
    """Append-only generation history for one entity kind (artifacts or revisions)."""

    __slots__ = ("_counter", "_freeze", "_history")

    def __init__(self, counter: _GenerationCounter, freeze: Callable[[_ModelT], _FactT]) -> None:
        self._counter = counter
        self._freeze = freeze
        self._history: dict[str, list[tuple[int, _FactT | None]]] = {}

    def bootstrap(self, items: Mapping[str, _ModelT]) -> None:
        for key, value in items.items():
            self._history[key] = [(0, self._freeze(value))]

    def write(self, key: str, value: _ModelT) -> None:
        generation = self._counter.bump()
        self._history.setdefault(key, []).append((generation, self._freeze(value)))

    def clear_all(self) -> None:
        if not self._history:
            return
        generation = self._counter.bump()
        for key in self._history:
            self._history[key].append((generation, None))

    def get_at(self, key: str, epoch: int) -> _FactT | None:
        entries = self._history.get(key)
        if not entries:
            return None
        resolved: _FactT | None = None
        for generation, value in entries:
            if generation <= epoch:
                resolved = value
            else:
                break
        return resolved

    def keys_at(self, epoch: int) -> tuple[str, ...]:
        present: list[str] = []
        for key in self._history:
            if self.get_at(key, epoch) is not None:
                present.append(key)
        return tuple(sorted(present))

    def values_at(self, epoch: int) -> Iterator[_FactT]:
        for key in self.keys_at(epoch):
            if (value := self.get_at(key, epoch)) is not None:
                yield value


class _VersionedStoreProxy(Mapping[str, _ModelT], Generic[_ModelT, _FactT]):
    """Dict-like facade over a versioned store at the live (latest) generation."""

    __slots__ = ("_store", "_to_model")

    def __init__(self, store: _VersionedModelStore[_ModelT, _FactT],
                 to_model: Callable[[_FactT], _ModelT]) -> None:
        self._store = store
        self._to_model = to_model

    def __getitem__(self, key: str) -> _ModelT:
        value = self._store.get_at(key, self._epoch())
        if value is None:
            raise KeyError(key)
        return self._to_model(value)

    def __setitem__(self, key: str, value: _ModelT) -> None:
        self._store.write(key, value)

    def __delitem__(self, key: str) -> None:
        generation = self._store._counter.bump()
        self._store._history.setdefault(key, []).append((generation, None))

    def _epoch(self) -> int:
        return self._store._counter.value

    def __iter__(self) -> Iterator[str]:
        return iter(self._store.keys_at(self._epoch()))

    def __len__(self) -> int:
        return len(self._store.keys_at(self._epoch()))

    def get(self, key: str, default: _ModelT | None = None) -> _ModelT | None:
        value = self._store.get_at(key, self._epoch())
        if value is None:
            return default
        return self._to_model(value)

    def clear(self) -> None:
        self._store.clear_all()

    def update(self, other: Mapping[str, _ModelT]) -> None:
        for key, value in other.items():
            self[key] = value

    def values(self) -> Iterator[_ModelT]:
        for value in self._store.values_at(self._epoch()):
            yield self._to_model(value)


def _build_snapshot_from_loaded(
    *,
    loaded_artifacts: Mapping[str, SourceArtifactV3 | _ArtifactFact],
    loaded_revisions: Mapping[str, SourceRevisionV2 | _RevisionFact],
    requested_artifacts: tuple[str, ...],
    requested_revisions: tuple[str, ...],
    missing_artifacts: tuple[str, ...],
    missing_revisions: tuple[str, ...],
) -> KnowledgeProvenanceSnapshot:
    frozen_artifacts = _seal_facts({
        key: value if isinstance(value, _ArtifactFact) else _ArtifactFact.from_model(value)
        for key, value in loaded_artifacts.items()
    })
    frozen_revisions = _seal_facts({
        key: value if isinstance(value, _RevisionFact) else _RevisionFact.from_model(value)
        for key, value in loaded_revisions.items()
    })
    fingerprint = provenance_snapshot_fingerprint(
        artifacts=frozen_artifacts,
        revisions=frozen_revisions,
        requested_artifact_ids=requested_artifacts,
        requested_revision_ids=requested_revisions,
        missing_artifact_ids=missing_artifacts,
        missing_revision_ids=missing_revisions,
    )
    snapshot = KnowledgeProvenanceSnapshot(
        artifacts_by_id=_ProvenanceWireMap(frozen_artifacts, _ArtifactFact.to_model),
        revisions_by_id=_ProvenanceWireMap(frozen_revisions, _RevisionFact.to_model),
        requested_artifact_ids=requested_artifacts,
        requested_revision_ids=requested_revisions,
        missing_artifact_ids=missing_artifacts,
        missing_revision_ids=missing_revisions,
        fingerprint=fingerprint,
    )
    validate_provenance_snapshot_integrity(
        snapshot,
        expected_artifact_ids=requested_artifacts,
        expected_revision_ids=requested_revisions,
    )
    return snapshot


class CoherentInMemoryView:
    """O(1) coherent view: pins one authority generation; materializes on snapshot only.

    Epoch lookups are bound in closures at construction. There is no replaceable
    parent/cache dict slot: attribute assignment raises ``TypeError``, matching
    ``FrozenDict`` (no reachable mutable backing for later admission).
    """

    __slots__ = (
        "_artifact_at",
        "_epoch",
        "_loaded_artifact_ids",
        "_loaded_revision_ids",
        "_open_same_epoch",
        "_revision_at",
        "_snapshot_call_count",
        "_view_fingerprint",
    )

    def __init__(self, parent: InMemoryKnowledgeSourceReader, *, epoch: int) -> None:
        artifact_store = parent._artifact_store
        revision_store = parent._revision_store

        def artifact_at(artifact_id: str) -> _ArtifactFact | None:
            return artifact_store.get_at(artifact_id, epoch)

        def revision_at(revision_id: str) -> _RevisionFact | None:
            return revision_store.get_at(revision_id, epoch)

        def open_same_epoch() -> CoherentInMemoryView:
            return CoherentInMemoryView(parent, epoch=epoch)

        object.__setattr__(self, "_artifact_at", artifact_at)
        object.__setattr__(self, "_revision_at", revision_at)
        object.__setattr__(self, "_open_same_epoch", open_same_epoch)
        object.__setattr__(self, "_epoch", epoch)
        object.__setattr__(
            self, "_view_fingerprint", coherent_epoch_view_fingerprint(epoch=epoch)
        )
        object.__setattr__(self, "_loaded_artifact_ids", ())
        object.__setattr__(self, "_loaded_revision_ids", ())
        object.__setattr__(self, "_snapshot_call_count", 0)

    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("CoherentInMemoryView attributes are immutable")

    def __delattr__(self, name: str) -> None:
        raise TypeError("CoherentInMemoryView attributes are immutable")

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def view_fingerprint(self) -> str:
        return self._view_fingerprint

    @property
    def snapshot_call_count(self) -> int:
        return self._snapshot_call_count

    @property
    def materialized_artifact_count(self) -> int:
        return len(self._loaded_artifact_ids)

    @property
    def materialized_revision_count(self) -> int:
        return len(self._loaded_revision_ids)

    def open_coherent_view(self) -> CoherentInMemoryView:
        return self._open_same_epoch()

    def get_provenance_snapshot(
        self,
        *,
        artifact_ids: Sequence[str],
        revision_ids: Sequence[str],
    ) -> KnowledgeProvenanceSnapshot:
        object.__setattr__(self, "_snapshot_call_count", self._snapshot_call_count + 1)
        requested_artifacts = tuple(sorted(set(artifact_ids)))
        requested_revisions = tuple(sorted(set(revision_ids)))

        loaded_artifacts: dict[str, _ArtifactFact] = {}
        missing_artifacts: list[str] = []
        loaded_artifact_ids = self._loaded_artifact_ids
        for artifact_id in requested_artifacts:
            artifact = self._artifact_at(artifact_id)
            if artifact is None:
                missing_artifacts.append(artifact_id)
                continue
            _assert_source_identity(artifact_id=artifact_id, artifact=artifact)
            loaded_artifacts[artifact_id] = artifact
            if artifact_id not in loaded_artifact_ids:
                loaded_artifact_ids = (*loaded_artifact_ids, artifact_id)
        object.__setattr__(self, "_loaded_artifact_ids", loaded_artifact_ids)

        loaded_revisions: dict[str, _RevisionFact] = {}
        missing_revisions: list[str] = []
        loaded_revision_ids = self._loaded_revision_ids
        for revision_id in requested_revisions:
            revision = self._revision_at(revision_id)
            if revision is None:
                missing_revisions.append(revision_id)
                continue
            _assert_revision_identity(revision_id=revision_id, revision=revision)
            loaded_revisions[revision_id] = revision
            if revision_id not in loaded_revision_ids:
                loaded_revision_ids = (*loaded_revision_ids, revision_id)
        object.__setattr__(self, "_loaded_revision_ids", loaded_revision_ids)

        return _build_snapshot_from_loaded(
            loaded_artifacts=loaded_artifacts,
            loaded_revisions=loaded_revisions,
            requested_artifacts=requested_artifacts,
            requested_revisions=requested_revisions,
            missing_artifacts=tuple(missing_artifacts),
            missing_revisions=tuple(missing_revisions),
        )


class InMemoryKnowledgeSourceReader:
    """Test/double reader with mutable backing stores and immutable snapshot returns."""

    def __init__(
        self,
        *,
        artifacts: MutableMapping[str, SourceArtifactV3] | None = None,
        revisions: MutableMapping[str, SourceRevisionV2] | None = None,
        view_fingerprint: str | None = None,
    ) -> None:
        self._generation_counter = _GenerationCounter()
        self._artifact_store: _VersionedModelStore[SourceArtifactV3, _ArtifactFact] = (
            _VersionedModelStore(self._generation_counter, _ArtifactFact.from_model)
        )
        self._revision_store: _VersionedModelStore[SourceRevisionV2, _RevisionFact] = (
            _VersionedModelStore(self._generation_counter, _RevisionFact.from_model)
        )
        if artifacts:
            self._artifact_store.bootstrap(artifacts)
        if revisions:
            self._revision_store.bootstrap(revisions)
        self._artifacts = _VersionedStoreProxy(
            self._artifact_store, _ArtifactFact.to_model
        )
        self._revisions = _VersionedStoreProxy(
            self._revision_store, _RevisionFact.to_model
        )
        self.snapshot_call_count = 0
        self.view_fingerprint = view_fingerprint or coherent_epoch_view_fingerprint(
            epoch=self._generation_counter.value
        )

    def open_coherent_view(self) -> CoherentInMemoryView:
        return CoherentInMemoryView(self, epoch=self._generation_counter.value)

    def get_provenance_snapshot(
        self,
        *,
        artifact_ids: Sequence[str],
        revision_ids: Sequence[str],
    ) -> KnowledgeProvenanceSnapshot:
        self.snapshot_call_count += 1
        epoch = self._generation_counter.value
        requested_artifacts = tuple(sorted(set(artifact_ids)))
        requested_revisions = tuple(sorted(set(revision_ids)))

        loaded_artifacts: dict[str, _ArtifactFact] = {}
        missing_artifacts: list[str] = []
        for artifact_id in requested_artifacts:
            artifact = self._artifact_store.get_at(artifact_id, epoch)
            if artifact is None:
                missing_artifacts.append(artifact_id)
            else:
                _assert_source_identity(artifact_id=artifact_id, artifact=artifact)
                loaded_artifacts[artifact_id] = artifact

        loaded_revisions: dict[str, _RevisionFact] = {}
        missing_revisions: list[str] = []
        for revision_id in requested_revisions:
            revision = self._revision_store.get_at(revision_id, epoch)
            if revision is None:
                missing_revisions.append(revision_id)
            else:
                _assert_revision_identity(revision_id=revision_id, revision=revision)
                loaded_revisions[revision_id] = revision

        return _build_snapshot_from_loaded(
            loaded_artifacts=loaded_artifacts,
            loaded_revisions=loaded_revisions,
            requested_artifacts=requested_artifacts,
            requested_revisions=requested_revisions,
            missing_artifacts=tuple(missing_artifacts),
            missing_revisions=tuple(missing_revisions),
        )



def _batch_provenance_projector(
    union: KnowledgeProvenanceSnapshot,
    *,
    error_type: type[PersistenceIntegrityError],
) -> Callable[[tuple[str, ...], tuple[str, ...]], KnowledgeProvenanceSnapshot]:
    """Project a verified batch back to the exact dependency set of each read."""
    artifact_set = frozenset(union.requested_artifact_ids)
    revision_set = frozenset(union.requested_revision_ids)

    def project(
        artifact_ids: Sequence[str], revision_ids: Sequence[str]
    ) -> KnowledgeProvenanceSnapshot:
        if not artifact_set.issuperset(artifact_ids) or not revision_set.issuperset(
            revision_ids
        ):
            raise error_type("Batch omitted requested provenance dependencies")
        loaded_artifacts = {
            key: value for key in artifact_ids
            if (value := union._artifact_facts.get(key)) is not None
        }
        loaded_revisions = {
            key: value for key in revision_ids
            if (value := union._revision_facts.get(key)) is not None
        }
        return _build_snapshot_from_loaded(
            loaded_artifacts=loaded_artifacts,
            loaded_revisions=loaded_revisions,
            requested_artifacts=tuple(artifact_ids),
            requested_revisions=tuple(revision_ids),
            missing_artifacts=tuple(key for key in artifact_ids if key not in loaded_artifacts),
            missing_revisions=tuple(key for key in revision_ids if key not in loaded_revisions),
        )
    return project
