"""Verify the World authority inventory in one read-only PostgreSQL snapshot."""

from psycopg import sql

from ...contracts.graph import WorldGraphHead
from ...domain.errors import PersistenceIntegrityError
from .database import SCHEMA, PostgresDatabase
from .existing_world_adoption import (
    _ADOPTION_SELECT,
    PostgresExistingWorldAdoptionRepository,
)
from .graph import _HEAD_SELECT, _REVISION_SELECT, _head_from_row
from .reviewed_world_initialization import (
    _INIT_SELECT,
    PostgresReviewedWorldInitializationRepository,
)


def verify_world_inventory(database: PostgresDatabase) -> tuple[WorldGraphHead, ...]:
    """Read all published heads and verify their sole recognized genesis receipt."""
    adoption_repository = PostgresExistingWorldAdoptionRepository(database)
    initialization_repository = PostgresReviewedWorldInitializationRepository(database)
    schema = sql.Identifier(SCHEMA)
    with database._revision_snapshot() as connection:
        heads = {
            row["world_id"]: _head_from_row(row)
            for row in connection.execute(
                sql.SQL(f"SELECT {_HEAD_SELECT} FROM {{}}.world_graph_heads").format(schema)
            )
        }
        adoptions = {
            row["world_id"]: adoption_repository._return_receipt(row)
            for row in connection.execute(
                sql.SQL(
                    f"SELECT {_ADOPTION_SELECT} FROM {{}}.existing_world_adoptions"
                ).format(schema)
            )
        }
        initializations = {
            row["world_id"]: initialization_repository._return_receipt(row)
            for row in connection.execute(
                sql.SQL(
                    f"SELECT {_INIT_SELECT} FROM {{}}.reviewed_world_initializations"
                ).format(schema)
            )
        }
        for world_id in sorted(heads.keys() | adoptions.keys() | initializations.keys()):
            head = heads.get(world_id)
            has_single_receipt = (world_id in adoptions) != (world_id in initializations)
            if head is None or not head.head_revision_id.strip() or not has_single_receipt:
                raise PersistenceIntegrityError(
                    f"World {world_id!r} requires a head and exactly one genesis receipt"
                )
        if not heads:
            return ()

        # Stream the revision bodies so verifying one World does not retain all
        # the other genesis Graphs in memory.
        statement = sql.SQL(
            f"""
            SELECT {_REVISION_SELECT}
            FROM {{schema}}.graph_revisions
            WHERE (world_id, revision_id) IN (
                SELECT world_id, published_revision_id FROM {{schema}}.existing_world_adoptions
                UNION
                SELECT world_id, published_revision_id
                FROM {{schema}}.reviewed_world_initializations
            )
            """
        ).format(schema=schema)
        with connection.cursor() as cursor:
            for row in cursor.stream(statement):
                world_id = row["world_id"]
                if world_id in adoptions:
                    receipt = adoptions.pop(world_id)
                    adoption_repository._verify_revision(receipt, row)
                else:
                    initialization = initializations.pop(world_id)
                    initialization_repository._verify_revision(initialization, row)
        if adoptions or initializations:
            raise PersistenceIntegrityError("A World genesis receipt references a missing revision")
        return tuple(heads[world_id] for world_id in sorted(heads))
