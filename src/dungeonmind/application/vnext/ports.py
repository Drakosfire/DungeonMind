"""Transport-neutral read ports for vNext knowledge admission."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol

from dungeonmind.contracts.vnext.domain import (
    DomainContractDescriptor,
    SemanticProfileDescriptorV2,
    SemanticProfileDescriptorV3,
)
from dungeonmind.contracts.vnext.knowledge import KnowledgeHead, PublishKnowledgeRevisionCommand
from dungeonmind.contracts.vnext.native_source import (
    NativeSourceAdmissionReceiptV1,
    NativeSourceEvidenceExtensionReceiptV1,
    NativeSourceEvidenceExtensionV1,
    NativeTextSourceAdmissionV1,
    NativeTextSourceOriginV1,
    NativeUtf8SpanProofV1,
)
from dungeonmind.contracts.vnext.native_source_publication import (
    GovernedNativeSourcePublicationReceiptV1,
    GovernedNativeSourcePublicationV1,
    GovernedNativeSourcePublicationV2,
    NativeSourcePublicationSupportRefV1,
)
from dungeonmind.contracts.vnext.operator_source import (
    OperatorSourceAttestationReceiptV1,
    OperatorSourceSelectionV1,
    PreparedOperatorSourceV1,
)
from dungeonmind.contracts.vnext.prospective import (
    KnowledgeProspectivePublication,
    ProspectiveResultBinding,
)
from dungeonmind.contracts.vnext.publication import KnowledgePublicationReceipt
from dungeonmind.contracts.vnext.source import SourceArtifactV3, SourceRevisionV2
from dungeonmind.contracts.vnext.space_provisioning import KnowledgeSpaceProvisioningReceipt

from .operator_approval import TrustedOperatorApproval
from .provenance import KnowledgeProvenanceSnapshot
from .records import KnowledgeHeadEvent, StoredKnowledgeRevision


class KnowledgeSourceReader(Protocol):
    """Read-only source/provenance access for one coherent admission operation."""

    def open_coherent_view(self) -> KnowledgeSourceReader:
        """Pin the current source authority epoch/generation for context construction.

        Implementations must be O(1): pin an epoch only, without preloading or deep-copying
        the full source store. Candidate-local materialization happens in
        ``get_provenance_snapshot`` for the requested ids only.
        """
        ...

    def get_provenance_snapshot(
        self,
        *,
        artifact_ids: Sequence[str],
        revision_ids: Sequence[str],
    ) -> KnowledgeProvenanceSnapshot: ...


class KnowledgeRevisionRepository(Protocol):
    """Native vNext revision/head authority. Not a product write API."""

    def get_head(self, space_id: str) -> KnowledgeHead | None: ...

    def get_revision(self, space_id: str, revision_id: str) -> StoredKnowledgeRevision | None: ...

    def publish_revision(
        self, command: PublishKnowledgeRevisionCommand
    ) -> StoredKnowledgeRevision: ...

    def publish_publication(
        self, command: PublishKnowledgeRevisionCommand, publication_id: str
    ) -> KnowledgePublicationReceipt: ...

    def get_publication_receipt(
        self, space_id: str, publication_id: str
    ) -> KnowledgePublicationReceipt | None: ...

    def provision_empty_space(
        self,
        command: PublishKnowledgeRevisionCommand,
        *,
        allocation_id: str,
        request_sha256: str,
        publication_id: str,
    ) -> KnowledgeSpaceProvisioningReceipt: ...

    def publish_prospective_publication(
        self,
        command: PublishKnowledgeRevisionCommand,
        publication_id: str,
        prospective_request_sha256: str,
        result_bindings: Sequence[ProspectiveResultBinding],
    ) -> KnowledgeProspectivePublication: ...

    def get_prospective_publication(
        self, space_id: str, publication_id: str
    ) -> KnowledgeProspectivePublication | None: ...

    def head_events(self, space_id: str) -> tuple[KnowledgeHeadEvent, ...]: ...


@dataclass(frozen=True, slots=True)
class StoredNativeTextSource:
    """One exact-space native source record returned from a pinned source epoch."""

    source_artifact: SourceArtifactV3
    source_revision: SourceRevisionV2
    body_bytes: bytes
    span_proof: NativeUtf8SpanProofV1
    authority_epoch: int
    # Optional provenance supplied by readers that also verified the admission origin.
    origin: NativeTextSourceOriginV1 | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class StoredNativeTextSpan:
    """Selected bytes and the proofs needed by the native source access owner."""

    content_sha256: str
    span_bytes: bytes
    span_proof: NativeUtf8SpanProofV1
    authority_epoch: int
    body_size: int


@dataclass(frozen=True, slots=True)
class StoredNativeSpanTerms:
    """Query term hits for one authorized, qualified exact span."""

    content_sha256: str
    span_proof: NativeUtf8SpanProofV1
    authority_epoch: int
    body_size: int
    matched_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NativeTextSourceSnapshot:
    """Pinned native metadata plus persisted producer links; never read authority."""

    provenance: KnowledgeProvenanceSnapshot
    _origins: Mapping[tuple[str, str], NativeTextSourceOriginV1 | None]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_origins", MappingProxyType({
            pair: None if origin is None else origin.model_copy(deep=True)
            for pair, origin in self._origins.items()
        }))

    @property
    def origins(self) -> Mapping[tuple[str, str], NativeTextSourceOriginV1 | None]:
        return MappingProxyType({
            pair: self.get_origin(*pair) for pair in self._origins
        })

    def get_origin(self, artifact_id: str, revision_id: str) -> NativeTextSourceOriginV1 | None:
        origin = self._origins.get((artifact_id, revision_id))
        return None if origin is None else origin.model_copy(deep=True)


NativeSpanTransferReservation = Callable[
    [SourceArtifactV3, SourceRevisionV2, NativeUtf8SpanProofV1, int], bool
]
NativeSpanTransferReuse = Callable[
    [SourceArtifactV3, SourceRevisionV2, NativeUtf8SpanProofV1, int], bytes | None
]


class NativeTextSourceView(KnowledgeSourceReader, Protocol):
    """O(1) epoch-pinned native metadata/body reader and general evidence reader."""

    @property
    def epoch(self) -> int: ...

    def read_scope(self) -> AbstractContextManager[NativeTextSourceView]:
        """Use the yielded pinned view sequentially on the originating thread."""
        ...

    def open_coherent_view(self) -> NativeTextSourceView: ...

    def get_native_metadata_snapshot(
        self,
        *,
        artifact_ids: Sequence[str],
        revision_ids: Sequence[str],
    ) -> NativeTextSourceSnapshot: ...

    def get_native_text_source(
        self,
        *,
        source_artifact_id: str,
        source_revision_id: str,
        span_id: str,
    ) -> StoredNativeTextSource | None: ...


class NativeSourceEvidenceRepository(KnowledgeRevisionRepository, Protocol):
    """Atomic text-source admission plus exact-space native source reading."""

    def list_native_origin_admissions(
        self, *, space_id: str, namespace: str, object_id: str, through_epoch: int,
        after_epoch: int = 0, limit: int = 100,
    ) -> tuple[NativeSourceAdmissionReceiptV1, ...]:
        """Page retained admissions for an exact producer origin at a pinned epoch."""
        ...

    def publish_native_text_source_evidence(
        self,
        *,
        request: NativeTextSourceAdmissionV1,
        command: PublishKnowledgeRevisionCommand,
        command_sha256: str,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        source_artifact: SourceArtifactV3,
        source_revision: SourceRevisionV2,
        body_bytes: bytes,
        span_proofs: Sequence[NativeUtf8SpanProofV1],
    ) -> NativeSourceAdmissionReceiptV1: ...

    def get_native_source_admission_receipt(
        self,
        space_id: str,
        admission_id: str,
    ) -> NativeSourceAdmissionReceiptV1 | None: ...

    def publish_native_source_evidence_extension(
        self,
        *,
        request: NativeSourceEvidenceExtensionV1,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        audience_labels: Sequence[str],
    ) -> NativeSourceEvidenceExtensionReceiptV1: ...

    def get_native_source_evidence_extension_receipt(
        self,
        space_id: str,
        extension_id: str,
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None: ...

    def withdraw_native_source(
        self, *, space_id: str, source_artifact_id: str, source_revision_id: str
    ) -> int: ...

    def open_native_source_view(self, space_id: str) -> NativeTextSourceView: ...


class OperatorSourceBindingRepository(NativeSourceEvidenceRepository, Protocol):
    """Prepared, trusted-host-approved proof of existing evidence identities."""

    def prepare_operator_source_span(
        self,
        *,
        selection: OperatorSourceSelectionV1,
        domain_contract: DomainContractDescriptor,
    ) -> PreparedOperatorSourceV1: ...

    def commit_operator_source_span(
        self,
        *,
        space_id: str,
        operation_id: str,
        body_text: str,
        approval: TrustedOperatorApproval,
        domain_contract: DomainContractDescriptor,
    ) -> OperatorSourceAttestationReceiptV1: ...

    def get_operator_source_receipt(
        self, space_id: str, operation_id: str
    ) -> OperatorSourceAttestationReceiptV1 | None: ...


class NativeSourcePublicationRepository(NativeSourceEvidenceRepository, Protocol):
    """Source-authorized publication; exact source metadata is immutable, not a body open."""

    def get_native_source_publication_extension_receipt(
        self, space_id: str, operation_id: str
    ) -> NativeSourceEvidenceExtensionReceiptV1 | None: ...

    def get_native_source_publication_support(
        self, space_id: str, source_revision_id: str, span_id: str
    ) -> NativeSourcePublicationSupportRefV1 | None: ...

    def get_native_source_publication_source(
        self, space_id: str, admission_id: str
    ) -> tuple[
        SourceRevisionV2, tuple[NativeUtf8SpanProofV1, ...], NativeSourceAdmissionReceiptV1
    ]: ...

    def get_native_source_publication_receipt(
        self, space_id: str, publication_id: str
    ) -> GovernedNativeSourcePublicationReceiptV1 | None: ...

    def publish_governed_native_source_publication(
        self,
        *,
        request: GovernedNativeSourcePublicationV1 | GovernedNativeSourcePublicationV2,
        domain_contract: DomainContractDescriptor,
        semantic_profile: SemanticProfileDescriptorV2 | SemanticProfileDescriptorV3,
        audience_labels: Sequence[str],
    ) -> GovernedNativeSourcePublicationReceiptV1: ...
