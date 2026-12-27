"""PostgreSQL writes for versioned review runs and append-only audit events."""

from collections.abc import Iterator
from contextlib import contextmanager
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
            connection.execute(
                "INSERT INTO public.itera_review_run (review_id, version, created_at, payload) VALUES (%s, %s, %s, %s)",
                (run.review_id, run.version, run.created_at, Jsonb(run.model_dump(mode="json"))),
            )
            connection.execute(
                "INSERT INTO public.itera_review_event (review_id, version, sequence, action, actor, created_at) "
                "VALUES (%s, %s, 1, 'review_created', 'local_reviewer', %s)",
                (run.review_id, run.version, run.created_at),
            )

    def get(self, review_id: UUID) -> ReviewRun | None:
        with self._connection("read_review") as connection:
            row = connection.execute(
                "SELECT payload FROM public.itera_review_run WHERE review_id = %s ORDER BY version DESC LIMIT 1",
                (review_id,),
            ).fetchone()
            return ReviewRun.model_validate(row[0]) if row is not None else None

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
