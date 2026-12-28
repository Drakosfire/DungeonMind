"""PostgreSQL proofs for read-only authority enumeration repository ports."""

from __future__ import annotations

import pytest

from tests.conformance.authority_enumeration_contract_cases import CASES, EnumerationBundle
from tests.conftest import make_publish

pytestmark = pytest.mark.integration


def _enumeration_bundle(pg) -> EnumerationBundle:
    return EnumerationBundle(
        world_graph=pg.world_graph,
        existing_world_adoptions=pg.existing_world_adoptions,
        reviewed_world_initializations=pg.reviewed_world_initializations,
    )


def _table_counts(conn, *, world_ids: tuple[str, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for world_id in world_ids:
        for table, column in (
            ("world_graph_heads", "world_id"),
            ("world_graph_head_events", "world_id"),
            ("graph_revisions", "world_id"),
            ("existing_world_adoptions", "world_id"),
            ("reviewed_world_initializations", "world_id"),
        ):
            key = f"{table}:{world_id}"
            row = conn.execute(
                f"SELECT COUNT(*) AS count FROM dungeonmind.{table} WHERE {column} = %s",
                (world_id,),
            ).fetchone()
            counts[key] = int(row["count"])
    return counts


@pytest.mark.conformance
@pytest.mark.parametrize("case_name,case_fn", CASES, ids=[name for name, _ in CASES])
def test_postgres_authority_enumeration_conformance(case_name: str, case_fn, pg) -> None:
    del case_name
    case_fn(_enumeration_bundle(pg))


def test_postgres_enumeration_ports_are_read_only_witness(pg) -> None:
    """Enumeration calls must not mutate durable rows."""
    bundle = _enumeration_bundle(pg)

    from tests.conformance.authority_enumeration_contract_cases import (
        _adopt_world,
        _initialize_world,
    )

    # Separate worlds per enumeration surface: heads require published revisions,
    # while adoption and reviewed-init require pristine targets.
    head_worlds = ("world:head-alpha", "world:head-zebra")
    adopt_world = "world:adopt-alpha"
    init_world = "world:init-zebra"
    world_ids = (*head_worlds, adopt_world, init_world)

    for world_id in head_worlds:
        bundle.world_graph.publish_revision(
            make_publish(world_id=world_id, payload={"world_id": world_id, "nodes": []})
        )
    _adopt_world(bundle, world_id=adopt_world, token="adopt-alpha")
    _initialize_world(bundle, world_id=init_world, token="init-zebra")

    with pg.database.connect() as conn:
        before = _table_counts(conn, world_ids=world_ids)

    heads = bundle.world_graph.list_heads()
    assert [head.world_id for head in heads] == sorted(world_ids)
    assert bundle.existing_world_adoptions.list_world_ids() == [adopt_world]
    assert bundle.reviewed_world_initializations.list_world_ids() == [init_world]

    with pg.database.connect() as conn:
        after = _table_counts(conn, world_ids=world_ids)
    assert before == after


def test_inventory_verifies_both_genesis_families_and_current_heads(pg) -> None:
    from dungeonmind.infrastructure.postgres.world_inventory import verify_world_inventory
    from tests.conformance.authority_enumeration_contract_cases import (
        _adopt_world,
        _initialize_world,
    )

    assert verify_world_inventory(pg.database) == ()
    bundle = _enumeration_bundle(pg)
    adopted = "world:inventory-adopted"
    initialized = "world:inventory-initialized"
    _adopt_world(bundle, world_id=adopted, token="inventory-adopted")
    _initialize_world(bundle, world_id=initialized, token="inventory-initialized")
    root = pg.world_graph.get_head(adopted)
    assert root is not None
    child = pg.world_graph.publish_revision(
        make_publish(world_id=adopted, parent=root.head_revision_id)
    )

    heads = verify_world_inventory(pg.database)
    assert heads == tuple(pg.world_graph.list_heads())
    assert heads[0].head_revision_id == child.revision_id


@pytest.mark.parametrize(
    "damage, message",
    [
        ("missing_receipt", "head and exactly one genesis receipt"),
        ("missing_head", "head and exactly one genesis receipt"),
        ("receipt_payload", "receipt failed reconstruction"),
        ("genesis_payload", "fingerprint"),
    ],
)
def test_inventory_rejects_unverified_genesis(pg, damage, message) -> None:
    from dungeonmind.domain.errors import PersistenceIntegrityError
    from dungeonmind.infrastructure.postgres.world_inventory import verify_world_inventory
    from tests.conformance.authority_enumeration_contract_cases import _adopt_world

    world_id = "world:inventory-damaged"
    _adopt_world(_enumeration_bundle(pg), world_id=world_id, token="inventory-damaged")
    statements = {
        "missing_receipt": "DELETE FROM dungeonmind.existing_world_adoptions WHERE world_id = %s",
        "missing_head": "DELETE FROM dungeonmind.world_graph_heads WHERE world_id = %s",
        "receipt_payload": (
            "UPDATE dungeonmind.existing_world_adoptions SET payload = '{}' WHERE world_id = %s"
        ),
        "genesis_payload": (
            "UPDATE dungeonmind.graph_revisions SET graph_payload = '{}' WHERE world_id = %s"
        ),
    }
    with pg.database.transaction() as connection:
        connection.execute(statements[damage], (world_id,))

    with pytest.raises(PersistenceIntegrityError, match=message):
        verify_world_inventory(pg.database)


@pytest.mark.parametrize("family", ["adoption", "initialization"])
def test_genesis_verifier_requires_the_exact_receipt_revision(pg, family) -> None:
    from dungeonmind.domain.errors import PersistenceIntegrityError
    from tests.conformance.authority_enumeration_contract_cases import (
        _adopt_world,
        _initialize_world,
    )

    world_id = "world:inventory-exact-revision"
    bundle = _enumeration_bundle(pg)
    if family == "adoption":
        _adopt_world(bundle, world_id=world_id, token="inventory-exact-adoption")
        repository = pg.existing_world_adoptions
    else:
        _initialize_world(bundle, world_id=world_id, token="inventory-exact-init")
        repository = pg.reviewed_world_initializations
    receipt = repository.get_for_world(world_id)
    assert receipt is not None
    with pg.database.transaction() as connection:
        revision_row = connection.execute(
            "SELECT * FROM dungeonmind.graph_revisions WHERE world_id = %s AND revision_id = %s",
            (world_id, receipt.published_revision_id),
        ).fetchone()
    assert revision_row is not None
    repository._verify_revision(receipt, revision_row)

    wrong_receipt = receipt.model_copy(update={"published_revision_id": "different-revision"})
    with pytest.raises(PersistenceIntegrityError, match="disagrees with its published revision"):
        repository._verify_revision(wrong_receipt, revision_row)
