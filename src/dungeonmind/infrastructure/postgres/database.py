"""PostgreSQL connection and transaction boundary (Psycopg 3).

No client, pool, or environment lookup occurs at module import time.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import get_ident
from typing import Any, Protocol

import psycopg
from psycopg import Connection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ...domain.errors import PersistenceIntegrityError, PersistenceUnavailableError

SCHEMA = "dungeonmind"


def _map_driver_error(exc: BaseException) -> None:
    """Re-raise domain persistence errors; never leak Psycopg types upward."""
    if isinstance(exc, (PersistenceUnavailableError, PersistenceIntegrityError)):
        raise exc
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        raise PersistenceUnavailableError(str(exc)) from exc
    if isinstance(exc, psycopg.Error):
        raise PersistenceIntegrityError(str(exc)) from exc


class ReadTransactions(Protocol):
    def transaction(self) -> AbstractContextManager[Connection[Any]]: ...

    def read_scope(self) -> AbstractContextManager[ReadTransactions]: ...


class _ScopedReadTransactions:
    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection
        self._owner = get_ident()
        self._active = False

    def _check_owner(self) -> None:
        if self._connection.closed:
            raise PersistenceUnavailableError("native source read scope is closed")
        if get_ident() != self._owner:
            raise PersistenceUnavailableError("native source read scope belongs to another thread")

    @contextmanager
    def transaction(self) -> Iterator[Connection[Any]]:
        self._check_owner()
        if self._active:
            raise PersistenceUnavailableError("native source read scope requires sequential reads")
        self._active = True
        try:
            with self._connection.transaction():
                yield self._connection
        except Exception as exc:
            _map_driver_error(exc)
            raise
        finally:
            self._active = False

    @contextmanager
    def read_scope(self) -> Iterator[ReadTransactions]:
        self._check_owner()
        yield self


class _BorrowedReadTransactions:
    """One revocable read scope on a session-owned connection."""

    def __init__(self, session: _ScopedReadTransactions) -> None:
        self._session: _ScopedReadTransactions | None = session

    def close(self) -> None:
        self._session = None

    def _open_session(self) -> _ScopedReadTransactions:
        session = self._session
        if session is None:
            raise PersistenceUnavailableError("native source read scope is closed")
        return session

    @contextmanager
    def transaction(self) -> Iterator[Connection[Any]]:
        with self._open_session().transaction() as connection:
            yield connection

    @contextmanager
    def read_scope(self) -> Iterator[ReadTransactions]:
        self._open_session()._check_owner()
        yield self


class PostgresDatabase:
    """Explicit connection factory. Constructed by callers with a DSN string."""

    def __init__(self, database_url: str) -> None:
        if not database_url:
            raise ValueError("database_url must be a non-empty PostgreSQL DSN")
        self._database_url = database_url
        self._revision_read: ContextVar[bool] = ContextVar("revision_read", default=False)
        self._read_session: ContextVar[_ScopedReadTransactions | None] = ContextVar(
            "postgres_read_session", default=None
        )
        self._record_read_session: ContextVar[_ScopedReadTransactions | None] = ContextVar(
            "postgres_record_read_session", default=None
        )

    def connect(self) -> Connection[Any]:
        try:
            conn = psycopg.connect(self._database_url, row_factory=dict_row)
        except Exception as exc:
            _map_driver_error(exc)
            raise
        return conn

    @contextmanager
    def transaction(self) -> Iterator[Connection[Any]]:
        try:
            with self.connect() as conn:
                if self._revision_read.get():
                    # Consume the request once. Nested work owns its own connection.
                    self._revision_read.set(False)
                    conn.read_only = True
                    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                with conn.transaction():
                    yield conn
        except Exception as exc:
            _map_driver_error(exc)
            raise

    @contextmanager
    def _revision_snapshot(self) -> Iterator[Connection[Any]]:
        """Keep host transaction guards and choose isolation before the first statement."""
        token = self._revision_read.set(True)
        try:
            with self.transaction() as conn:
                yield conn
        finally:
            self._revision_read.reset(token)

    @contextmanager
    def _new_read_scope(self) -> Iterator[_ScopedReadTransactions]:
        try:
            with self.connect() as connection:
                connection.read_only = True
                yield _ScopedReadTransactions(connection)
        except Exception as exc:
            _map_driver_error(exc)
            raise

    @contextmanager
    def reuse_read_connection(self) -> Iterator[None]:
        """Share one connection across sequential read scopes of this database."""
        session = self._read_session.get()
        if session is not None:
            session._check_owner()
            yield
            return
        with self._new_read_scope() as session:
            token = self._read_session.set(session)
            try:
                yield
            finally:
                self._read_session.reset(token)

    @contextmanager
    def reuse_record_read_connection(self) -> Iterator[None]:
        """Share transport across retained reads and current head/epoch checks.

        Each check opens a fresh transaction. Writes and source views that
        outlive the scope continue to use their original transaction provider.
        """
        session = self._record_read_session.get()
        if session is not None:
            session._check_owner()
            yield
            return
        with self._new_read_scope() as session:
            token = self._record_read_session.set(session)
            try:
                yield
            finally:
                self._record_read_session.reset(token)

    @contextmanager
    def _retained_record_snapshot(self) -> Iterator[Connection[Any]]:
        """Acquire a fresh read-only snapshot and keep normal write transport separate."""
        session = self._record_read_session.get()
        transaction = self.transaction if session is None else session.transaction
        with transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield conn

    @contextmanager
    def read_scope(self) -> Iterator[ReadTransactions]:
        """Reuse an owned read-only connection without merging transactions."""
        session = self._read_session.get()
        if session is None:
            with self._new_read_scope() as owned:
                yield owned
            return

        session._check_owner()
        borrowed = _BorrowedReadTransactions(session)
        try:
            yield borrowed
        finally:
            borrowed.close()


def authority_read_transaction(
    database: ReadTransactions,
) -> AbstractContextManager[Connection[Any]]:
    """Borrow only for a single head or epoch SELECT, never for later view reads."""
    if isinstance(database, PostgresDatabase):
        session = database._record_read_session.get()
        if session is not None:
            session._check_owner()
            if not session._active:
                return session.transaction()
    return database.transaction()


def jsonb(value: Any) -> Jsonb:
    return Jsonb(value)


def ensure_world(conn: Connection[Any], world_id: str, *, created_at: datetime) -> None:
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.worlds (world_id, created_at)
            VALUES (%s, %s)
            ON CONFLICT (world_id) DO NOTHING
            """
        ).format(sql.Identifier(SCHEMA)),
        (world_id, created_at),
    )


def ensure_campaign(
    conn: Connection[Any],
    world_id: str,
    campaign_id: str,
    *,
    created_at: datetime,
) -> None:
    ensure_world(conn, world_id, created_at=created_at)
    conn.execute(
        sql.SQL(
            """
            INSERT INTO {}.campaigns (world_id, campaign_id, created_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (world_id, campaign_id) DO NOTHING
            """
        ).format(sql.Identifier(SCHEMA)),
        (world_id, campaign_id, created_at),
    )


def lock_world(conn: Connection[Any], world_id: str, *, created_at: datetime) -> None:
    """Per-world lock anchor used by graph publication and rollback."""
    ensure_world(conn, world_id, created_at=created_at)
    row = conn.execute(
        sql.SQL(
            """
            SELECT world_id FROM {}.worlds
            WHERE world_id = %s
            FOR UPDATE
            """
        ).format(sql.Identifier(SCHEMA)),
        (world_id,),
    ).fetchone()
    if row is None:
        raise PersistenceIntegrityError(f"world row missing after ensure: {world_id!r}")


def utcnow() -> datetime:
    return datetime.now(tz=UTC)
