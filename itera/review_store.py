"""PostgreSQL writes for versioned review runs and append-only audit events."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .approvals import (
    ApprovalGrant, AuthorizationRejected, check_binding, create_grant, simulate_fixture, verify_fixture,
)
from .config import DatabaseConfig
from .jira import JIRA_REQUEST_TIMEOUT_SECONDS
from .reviews import ReviewEvent, ReviewRun
from .snapshot import Snapshot
from .telemetry import DatabaseOperation, Metrics


class StoreUnavailable(RuntimeError):
    pass


class StoreTimeout(TimeoutError):
    pass


class ReviewNotFound(ValueError):
    pass


class ReviewConflict(ValueError):
    pass


JiraOutcome = Literal["jira_applied", "jira_apply_refused", "jira_apply_uncertain"]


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

    def check_approval_schema(self) -> None:
        with self._connection("verify_schema") as connection:
            connection.execute("SELECT authorization_id, claims FROM public.itera_review_authorization LIMIT 0")
            connection.execute("SELECT authorization_id, snapshot FROM public.itera_fixture_execution LIMIT 0")
            grants = connection.execute(
                "SELECT has_table_privilege('public.itera_review_authorization', 'INSERT') "
                "AND has_table_privilege('public.itera_fixture_execution', 'INSERT')"
            ).fetchone()
            if not grants or not grants[0]:
                raise StoreUnavailable("Review approval tables unavailable")

    def check_jira_schema(self) -> None:
        with self._connection("verify_schema") as connection:
            connection.execute("SELECT review_id, version, site, issue_key FROM public.itera_jira_dispatch LIMIT 0")
            grants = connection.execute("SELECT has_table_privilege('public.itera_jira_dispatch', 'INSERT')").fetchone()
            if not grants or not grants[0]:
                raise StoreUnavailable("Jira dispatch table unavailable")

    def insert(self, run: ReviewRun) -> None:
        with self._connection("create_review") as connection:
            self._append_version(connection, run, "review_created")

    def get(self, review_id: UUID, version: int | None = None) -> ReviewRun | None:
        with self._connection("read_review") as connection:
            return self._get(connection, review_id, version)

    def revise(self, run: ReviewRun) -> None:
        with self._connection("revise_review") as connection:
            current = self._lock_version(connection, run.review_id, run.version - 1)
            if current.status not in {"pending", "approved"}:
                raise ReviewConflict("This review is closed")
            self._append_version(connection, run, "review_revised")

    def reject(self, review_id: UUID, version: int) -> ReviewRun:
        with self._connection("reject_review") as connection:
            current = self._lock_version(connection, review_id, version)
            if current.status == "rejected":
                return current
            if current.status not in {"pending", "approved"}:
                raise ReviewConflict("This review already has a recorded execution attempt")
            self._append_event(connection, current, "review_rejected", datetime.now(UTC))
            return current.model_copy(update={"status": "rejected"})

    def approve(
        self, review_id: UUID, version: int, verify_jira: Callable[[ReviewRun], object] | None = None,
    ) -> ApprovalGrant:
        with self._connection("approve_review") as connection:
            current = self._lock_version(connection, review_id, version)
            if current.status not in {"pending", "approved"}:
                raise ReviewConflict("This review is closed")
            if not current.diff:
                raise AuthorizationRejected("Approval requires assignment changes")
            if current.snapshot.source == "jira":
                if verify_jira is None:
                    raise AuthorizationRejected("Jira execution is disabled")
                verify_jira(current)
            existing = self._authorization(connection, current)
            if existing is not None:
                check_binding(existing, current)
                return existing
            grant = create_grant(current)
            connection.execute(
                "INSERT INTO public.itera_review_authorization (review_id, version, authorization_id, claims) "
                "VALUES (%s, %s, %s, %s)",
                (review_id, version, grant.authorization_id, Jsonb(grant.model_dump(mode="json"))),
            )
            self._append_event(connection, current, "review_approved", datetime.now(UTC))
            return grant

    def authorized_review(self, grant: ApprovalGrant) -> ReviewRun:
        with self._connection("read_authorization") as connection:
            current = self._get(connection, grant.review_id)
            if current is None:
                raise ReviewNotFound("Review not found")
            if current.version != grant.version:
                raise ReviewConflict("Review version changed. Open the latest version.")
            self._verify_authorization(connection, current, grant)
            return current

    def claim_jira(self, grant: ApprovalGrant, site: str, issue_key: str) -> None:
        with self._connection("claim_jira_apply") as connection:
            current = self._lock_version(connection, grant.review_id, grant.version)
            self._verify_authorization(connection, current, grant)
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (f"{site}/{issue_key}",))
            blocking = connection.execute(
                "SELECT 1 FROM public.itera_jira_dispatch AS dispatch WHERE site = %s AND issue_key = %s "
                "AND NOT EXISTS (SELECT 1 FROM public.itera_review_event AS event "
                "WHERE event.review_id = dispatch.review_id AND event.version = dispatch.version "
                "AND event.action IN ('jira_applied', 'jira_apply_refused', 'jira_apply_reconciled')) LIMIT 1",
                (site, issue_key),
            ).fetchone()
            if blocking is not None:
                raise ReviewConflict("A Jira execution for this issue is in progress or unverified")
            connection.execute(
                "INSERT INTO public.itera_jira_dispatch (review_id, version, site, issue_key) VALUES (%s, %s, %s, %s)",
                (grant.review_id, grant.version, site, issue_key),
            )
            self._append_event(connection, current, "jira_apply_started", datetime.now(UTC))

    def finish_jira(self, grant: ApprovalGrant, outcome: JiraOutcome) -> None:
        with self._connection("finish_jira_apply") as connection:
            current = self._lock_version(connection, grant.review_id, grant.version)
            if current.status != "applying":
                raise ReviewConflict("Jira execution is no longer in progress")
            self._append_event(connection, current, outcome, datetime.now(UTC))

    def jira_reconciliation_review(self, review_id: UUID, version: int) -> ReviewRun:
        with self._connection("read_jira_reconciliation") as connection:
            current = self._lock_version(connection, review_id, version)
            if current.status == "applying":
                grant = self._authorization(connection, current)
                if grant is None or datetime.now(UTC) < grant.expires_at + timedelta(seconds=JIRA_REQUEST_TIMEOUT_SECONDS):
                    raise ReviewConflict("Jira execution may still be in progress. Check the outcome again later.")
            elif current.status not in {"uncertain", "applied"}:
                raise ReviewConflict("This review has no Jira assignment outcome to verify")
            return current

    def record_jira_observation(self, review_id: UUID, version: int, verified: bool) -> ReviewRun:
        with self._connection("record_jira_reconciliation") as connection:
            current = self._lock_version(connection, review_id, version)
            if current.status == "applied":
                return current
            if current.status not in {"applying", "uncertain"}:
                raise ReviewConflict("This review has no Jira assignment outcome to verify")
            if verified:
                self._append_event(connection, current, "jira_apply_reconciled", datetime.now(UTC))
                return current.model_copy(update={"status": "applied"})
            if current.status == "applying":
                self._append_event(connection, current, "jira_apply_uncertain", datetime.now(UTC))
            return current.model_copy(update={"status": "uncertain"})

    def execute_fixture(self, grant: ApprovalGrant, snapshot: Snapshot) -> Snapshot:
        with self._connection("fixture_apply") as connection:
            current = self._lock_version(connection, grant.review_id, grant.version)
            self._verify_authorization(connection, current, grant)
            diff = verify_fixture(current, snapshot)
            completed_at = datetime.now(UTC)
            updated = simulate_fixture(snapshot, diff, completed_at)
            stored = connection.execute(
                "INSERT INTO public.itera_fixture_execution (authorization_id, completed_at, snapshot) "
                "VALUES (%s, %s, %s) RETURNING snapshot",
                (grant.authorization_id, completed_at, Jsonb(updated.model_dump(mode="json"))),
            ).fetchone()
            if stored is None:
                raise StoreUnavailable("Fixture execution could not be read back")
            self._append_event(connection, current, "fixture_applied", completed_at)
            return Snapshot.model_validate(stored[0])

    def fixture_execution(self, run: ReviewRun) -> tuple[datetime, Snapshot] | None:
        with self._connection("read_execution") as connection:
            row = connection.execute(
                "SELECT execution.completed_at, execution.snapshot FROM public.itera_fixture_execution AS execution "
                "JOIN public.itera_review_authorization AS approval USING (authorization_id) "
                "WHERE approval.review_id = %s AND approval.version = %s",
                (run.review_id, run.version),
            ).fetchone()
            return (row[0], Snapshot.model_validate(row[1])) if row is not None else None

    def _verify_authorization(self, connection: psycopg.Connection, current: ReviewRun, grant: ApprovalGrant) -> None:
        check_binding(grant, current)
        if current.status != "approved" or self._authorization(connection, current) != grant:
            raise ReviewConflict("Approval is no longer available for this review version")

    @staticmethod
    def _authorization(connection: psycopg.Connection, current: ReviewRun) -> ApprovalGrant | None:
        row = connection.execute(
            "SELECT claims FROM public.itera_review_authorization WHERE review_id = %s AND version = %s",
            (current.review_id, current.version),
        ).fetchone()
        return ApprovalGrant.model_validate(row[0]) if row is not None else None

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
            "SELECT run.payload, (SELECT event.action FROM public.itera_review_event AS event "
            "WHERE event.review_id = run.review_id AND event.version = run.version "
            "ORDER BY event.sequence DESC LIMIT 1) "
            "FROM public.itera_review_run AS run WHERE run.review_id = %s "
            "AND (%s::integer IS NULL OR run.version = %s) ORDER BY run.version DESC LIMIT 1",
            (review_id, version, version),
        ).fetchone()
        if row is None:
            return None
        statuses = {
            "review_rejected": "rejected", "review_approved": "approved", "fixture_applied": "simulated",
            "jira_apply_started": "applying", "jira_applied": "applied", "jira_apply_uncertain": "uncertain",
            "jira_apply_refused": "refused", "jira_apply_reconciled": "applied",
        }
        return ReviewRun.model_validate({**row[0], "status": statuses.get(row[1], "pending")})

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
                ReviewEvent(version=row[0], sequence=row[1], action=row[2], actor=row[3], created_at=row[4].astimezone(UTC))
                for row in rows
            )
