"""PostgreSQL writes for versioned review runs and append-only audit events."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .config import DatabaseConfig
from .reviews import ReviewEvent, ReviewRun
from .telemetry import DatabaseOperation, Metrics


class StoreUnavailable(RuntimeError):
    pass


class StoreTimeout(TimeoutError):
    pass


class ReviewNotFound(ValueError):
    pass


class ReviewConflict(ValueError):
    pass


class ReviewStore:
    def __init__(self, config: DatabaseConfig, metrics: Metrics) -> None:
        self.config = config
        self.metrics = metrics

    @contextmanager
    def _connection(self, operation: DatabaseOperation) -> Iterator[psycopg.Connection]:
        with self.metrics.postgres_operation(operation):
            try:
                with psycopg.connect(
                    host=self.config.host, port=self.config.port, dbname=self.config.name,
                    user=self.config.user, password=self.config.password.get_secret_value(),
                    connect_timeout=3, options="-c statement_timeout=1500",
                ) as connection:
                    connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                    yield connection
            except (psycopg.errors.QueryCanceled, psycopg.errors.ConnectionTimeout):
                raise StoreTimeout("Review database operation timed out") from None
            except (psycopg.Error, ValidationError):
                raise StoreUnavailable("Review database unavailable") from None

    def check_schema(self) -> None:
        with self._connection("verify_schema") as connection:
            connection.execute("SELECT review_id, version, created_at, payload FROM public.itera_review_run LIMIT 0")
            connection.execute("SELECT version, sequence, action, actor, created_at FROM public.itera_review_event LIMIT 0")
            grants = connection.execute(
                "SELECT has_table_privilege('public.itera_review_run', 'INSERT') "
                "AND has_table_privilege('public.itera_review_event', 'INSERT')"
            ).fetchone()
            if not grants or not grants[0]:
                raise StoreUnavailable("Review database unavailable")

    def check_available(self) -> bool:
        try:
            with self._connection("readiness") as connection:
                connection.execute("SELECT 1")
        except (StoreUnavailable, StoreTimeout):
            return False
        return True

    def insert(self, run: ReviewRun) -> None:
        with self._connection("create_review") as connection:
            self._append_version(connection, run, "review_created")

    def get(self, review_id: UUID, version: int | None = None) -> ReviewRun | None:
        with self._connection("read_review") as connection:
            return self._get(connection, review_id, version)

    def revise(self, run: ReviewRun) -> None:
        with self._connection("revise_review") as connection:
            current = self._lock_version(connection, run.review_id, run.version - 1)
            if current.status != "pending":
                raise ReviewConflict("Rejected reviews are closed")
            self._append_version(connection, run, "review_revised")

    def reject(self, review_id: UUID, version: int) -> ReviewRun:
        with self._connection("reject_review") as connection:
            current = self._lock_version(connection, review_id, version)
            if current.status == "rejected":
                return current
            self._append_event(connection, current, "review_rejected", datetime.now(UTC))
            return current.model_copy(update={"status": "rejected"})

    def _lock_version(self, connection: psycopg.Connection, review_id: UUID, version: int) -> ReviewRun:
        # All transitions take the same transaction lock before checking the current version.
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(review_id),))
        current = self._get(connection, review_id)
        if current is None:
            raise ReviewNotFound("Review not found")
        if current.version != version:
            raise ReviewConflict("Review version changed. Open the latest version.")
        return current

    @staticmethod
    def _get(connection: psycopg.Connection, review_id: UUID, version: int | None = None) -> ReviewRun | None:
        row = connection.execute(
            "SELECT run.payload, EXISTS (SELECT 1 FROM public.itera_review_event AS event "
            "WHERE event.review_id = run.review_id AND event.version = run.version AND event.action = 'review_rejected') "
            "FROM public.itera_review_run AS run WHERE run.review_id = %s "
            "AND (%s::integer IS NULL OR run.version = %s) ORDER BY run.version DESC LIMIT 1",
            (review_id, version, version),
        ).fetchone()
        if row is None:
            return None
        return ReviewRun.model_validate({**row[0], "status": "rejected" if row[1] else "pending"})

    def _append_version(self, connection: psycopg.Connection, run: ReviewRun, action: str) -> None:
        connection.execute(
            "INSERT INTO public.itera_review_run (review_id, version, created_at, payload) VALUES (%s, %s, %s, %s)",
            (run.review_id, run.version, run.created_at, Jsonb(run.model_dump(mode="json"))),
        )
        self._append_event(connection, run, action, run.created_at)

    @staticmethod
    def _append_event(connection: psycopg.Connection, run: ReviewRun, action: str, at: datetime) -> None:
        connection.execute(
            "INSERT INTO public.itera_review_event (review_id, version, sequence, action, actor, created_at) "
            "SELECT %s, %s, COALESCE(MAX(sequence), 0) + 1, %s, 'local_reviewer', %s "
            "FROM public.itera_review_event WHERE review_id = %s AND version = %s",
            (run.review_id, run.version, action, at, run.review_id, run.version),
        )

    def audit(self, review_id: UUID) -> tuple[ReviewEvent, ...]:
        with self._connection("read_audit") as connection:
            rows = connection.execute(
                "SELECT version, sequence, action, actor, created_at FROM public.itera_review_event WHERE review_id = %s "
                "ORDER BY version, sequence",
                (review_id,),
            ).fetchall()
            return tuple(
                ReviewEvent(version=row[0], sequence=row[1], action=row[2], actor=row[3], created_at=row[4]) for row in rows
            )
