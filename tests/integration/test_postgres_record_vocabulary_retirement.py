import pytest

from dungeonmind.infrastructure.postgres import PostgresNativeSourceEvidenceRepository
from dungeonmind.infrastructure.postgres.record_export import export_record_graph
from dungeonmind.infrastructure.postgres.record_vocabulary import (
    prepare_vocabulary,
    publish_vocabulary,
)
from tests.integration.record_conversion import convert_fixture
from tests.integration.test_postgres_record_append import isolated
from tests.integration.test_postgres_record_only_storage import _migrate
from tests.unit.test_vnext_profile_transition import fixture
from tests.unit.test_vnext_record_vocabulary import example

__all__ = ["isolated"]
pytestmark = pytest.mark.integration


def test_replacement_survives_retirement_audit_and_world_purge(isolated, monkeypatch):
    from types import SimpleNamespace

    from tests.integration.test_postgres_vnext_deletion import Host

    # A native World has no external migration authority.
    monkeypatch.setattr("tests.unit.test_vnext_profile_transition._origin", lambda: None)
    args = example()
    req = args["request"]
    fixture(
        PostgresNativeSourceEvidenceRepository(isolated),
        current_override=args["profile"],
        payload=args["graph"],
    )
    convert_fixture(isolated, args["parent"])
    result = _migrate(isolated, "upgrade", "0057_record_display_projection")
    assert result.returncode == 0, result.stderr
    pins = dict(domain=args["domain"], profile=args["profile"])
    plan = prepare_vocabulary(isolated, request=req, **pins)
    receipt = publish_vocabulary(isolated, request=req, intent=plan.intent, **pins)
    from dungeonmind.domain.errors import PersistenceIntegrityError
    from dungeonmind.infrastructure.postgres import record_vocabulary

    pg = SimpleNamespace(database=isolated)
    targets = (("assertion", "a", 1), ("entity", "ent:bob", 0), ("world", req.space_id, 0))
    for kind, target, remaining_projections in targets:
        host = Host(pg)
        if kind == "entity":
            # The previous assertion deletion removed one pair. A second
            # preview still has to prove every remaining replacement.
            with monkeypatch.context() as patch:
                patch.setattr(record_vocabulary, "_surviving_pairs", lambda *_: [])
                with pytest.raises(
                    PersistenceIntegrityError, match="invalid retired vocabulary pairs"
                ):
                    host.api.preview(request=host.request(kind, target))
        fence = host.fence(host.api.preview(request=host.request(kind, target)))
        saved = host.api.confirm(**fence, confirmed=True)
        assert host.api.confirm(**fence, confirmed=True) == saved
        with isolated.transaction() as conn:
            remaining = conn.execute(
                "SELECT count(*) AS count FROM dungeonmind.knowledge_assertion_display_versions"
                " WHERE space_id=%s", (req.space_id,),
            ).fetchone()
            assert remaining["count"] == remaining_projections
        if kind != "world":
            assert (
                export_record_graph(
                    isolated, space_id=req.space_id, revision_id=receipt.published_revision_id
                )
                is None
            )
