"""Exercise Core conversion only in the dedicated disposable append database."""

import re

from dungeonmind.infrastructure.postgres import record_conversion
from dungeonmind.infrastructure.postgres.record_import import import_record_history


def _check_copy(conn):
    if not re.fullmatch("append_[a-f0-9]{32}", conn.info.dbname):
        raise RuntimeError("expected disposable database")


def convert_fixture(db, revision):
    pin = dict(space_id=revision.space_id, expected_head_revision_id=revision.revision_id)
    with db.transaction() as conn:
        _check_copy(conn)
    report = import_record_history(db, **pin)
    with db.transaction() as conn:
        actual = _convert(conn, **pin)
        assert actual == report


def _convert(conn, **pin):
    _check_copy(conn)
    return record_conversion._convert(conn, **pin)


def _restore(conn, **pin):
    _check_copy(conn)
    return record_conversion._restore(conn, **pin)
