"""Optional real consumer proof with the matching WorldKeeper checkout on PYTHONPATH."""

import pytest

from dungeonmind.domain.canonical import canonical_sha256
from dungeonmind.infrastructure.postgres.vnext_deletion import PostgresDeletionAuthority
from tests.integration.test_postgres_vnext_deletion import Host, _graph
from tests.integration.test_postgres_vnext_pdf_deletion import _intent, _pdf
from tests.unit.test_vnext_cas_publication import SPACE

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", ["world", "entity", "assertion", "pdf_revision"])
def test_real_consumer_recovers_the_same_purge_after_lost_ack(pg, kind):
    wk = pytest.importorskip("worldkeeper")
    integration = pytest.importorskip("worldkeeper.integrations.dungeonmind")
    if not hasattr(integration, "DungeonMindPurgeAuthority"):
        pytest.skip("requires the matching WorldKeeper purge adapter")
    if kind == "pdf_revision":
        repo, host, _, _, revision = _pdf(pg)
        intent = _intent(host, revision)
        target = wk.NativePdfSourceRevisionPurgeTarget(SPACE, revision.source_revision_id)
    else:
        repo, _ = _graph(pg)
        host = Host(pg)
        identity = {"world": SPACE, "entity": "ent:alice", "assertion": "edge:1"}[kind]
        intent = host.request(kind, identity)
        target = (
            wk.WorldPurgeTarget(SPACE)
            if kind == "world"
            else wk.GraphObjectPurgeTarget(SPACE, identity)
        )
    owner = host.scope["actor_subject"]

    class LoseAck:
        def preview(self, **kwargs):
            return host.api.preview(**kwargs)

        def confirm(self, **kwargs):
            host.api.confirm(**kwargs)
            raise ConnectionError("disposable lost acknowledgement")

        def receipt(self, **kwargs):
            raise ConnectionError("disposable receipt outage")

    adapter = integration.DungeonMindPurgeAuthority(
        authority=LoseAck(),
        actor_subject=owner,
        request=intent,
    )
    service = wk.OwnerScopedPurgeCoordinator(adapter)
    preview = service.preview_purge(wk.PurgePreviewRequest(owner, target))
    assert preview.eligible
    host.scope.update(
        fenced_request_sha256=canonical_sha256(intent),
        confirmed_purge_id=preview.purge_id,
        confirmed_preview_sha256=preview.authority_version,
    )
    with pytest.raises(wk.PurgeOutcomeUnknown):
        service.commit_purge(preview, preview.confirmation, owner)
    host.scope.update(mode="recovery", exclusive=False)
    reopened = integration.DungeonMindPurgeAuthority(
        authority=PostgresDeletionAuthority(pg.database, guard=host.guard),
        actor_subject=owner,
        request=intent,
        native_preview=adapter.native_preview,
    )
    recovered = wk.OwnerScopedPurgeCoordinator(reopened)
    result = recovered.recover_purge(preview, preview.confirmation)
    assert result.recovered and result.purge_id == preview.purge_id
    assert (
        result.deleted == preview.affected and result.protected_shared == preview.protected_shared
    )
    head = repo.get_head(SPACE)
    if kind == "world":
        assert head is None
    elif kind == "pdf_revision":
        assert not repo.list_public_native_pdf_revisions(SPACE)
        assert head.head_revision_id == intent["expected_revision_id"]
    else:
        assert head.head_revision_id == result.authority_version_after
    assert recovered.commit_purge(preview, preview.confirmation, owner).deleted == result.deleted
    assert repo.get_head(SPACE) == head
