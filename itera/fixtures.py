"""Synthetic sprint shared by the local demo and planner checks."""

from datetime import UTC, datetime, timedelta

from .snapshot import Issue, Member, Snapshot


def demo_snapshot() -> Snapshot:
    captured_at = datetime(2026, 12, 22, 16, 30, tzinfo=UTC)
    members = (
        Member(account_id="asha", name="Asha", skills=("api",),
               owned_components=("api",), capacity_points=8, wip_limit=2),
        Member(account_id="dev", name="Dev", skills=("api", "data"),
               owned_components=("data",), capacity_points=10, wip_limit=2),
        Member(account_id="ira", name="Ira", skills=("web",),
               owned_components=("web",), capacity_points=8, wip_limit=2),
        Member(account_id="kabir", name="Kabir", skills=("ops", "api"),
               owned_components=("ops",), capacity_points=8, wip_limit=2),
        Member(account_id="leena", name="Leena", skills=("data", "ops"),
               capacity_points=6, wip_limit=1, available=False),
        Member(account_id="mina", name="Mina", skills=("web", "qa"),
               owned_components=("qa",), capacity_points=8, wip_limit=2),
    )

    tickets = (
        ("Replace legacy imports", "api", 5),
        ("Handle duplicate imports", "api", 5),
        ("Publish release candidate", "ops", 3),
        ("Confirm migration rollback", "data", 5),
        ("Investigate missing event records", "data", None),
        ("Update onboarding screen", "web", 3),
        ("Verify keyboard navigation", "qa", 2),
        ("Add saved filters", "web", 5),
        ("Export filtered records", "api", 3),
        ("Check reporting totals", "data", 3),
        ("Reduce cache latency", "ops", 3),
        ("Review recovery checklist", "qa", 2),
        ("Fix empty search results", "web", 2),
        ("Clarify validation errors", "api", 2),
        ("Check index usage", "data", 3),
        ("Document environment setup", "ops", 2),
        ("Automate smoke tests", "qa", 5),
        ("Show import progress", "web", 3),
        ("Add batch status endpoint", "api", 5),
        ("Backfill missing summary rows", "data", 5),
        ("Test backup restoration", "ops", 5),
        ("Verify exported file content", "qa", 3),
        ("Improve narrow screen layout", "web", 3),
        ("Enforce import size limit", "api", 2),
        ("Validate timezone conversion", "data", 3),
        ("Update service dashboard", "ops", 2),
        ("Exercise slow network states", "qa", 3),
        ("Add sprint summary view", "web", 5),
        ("Document status responses", "api", 2),
        ("Index old report records", "data", 3),
    )
    blockers = {3: ("ITER-4",), 7: ("ITER-6",), 28: ("ITER-19",)}
    preferred_skills = {9: ("data",), 11: ("api",), 18: ("qa",)}
    issues = tuple(
        Issue(
            key=f"ITER-{number}",
            summary=summary,
            updated_at=captured_at,
            points=points,
            priority="urgent" if number == 3 else "normal",
            state="in_progress" if number in (1, 2) else "backlog",
            component=component,
            required_skills=(component,),
            preferred_skills=preferred_skills.get(number, ()),
            blockers=blockers.get(number, ()),
            assignee_id="asha" if number in (1, 2) else None,
        )
        for number, (summary, component, points) in enumerate(tickets, start=1)
    )
    return Snapshot(
        source="fixture",
        project_key="ITER",
        sprint_name="December release",
        captured_at=captured_at,
        budget_points=35,
        members=members,
        issues=issues,
    )


def demo_previous_snapshot() -> Snapshot:
    snapshot = demo_snapshot()
    captured_at = snapshot.captured_at - timedelta(days=1)
    return snapshot.model_copy(update={
        "captured_at": captured_at,
        "issues": tuple(
            issue.model_copy(update={"updated_at": captured_at,
                                     "state": "todo" if issue.key in {"ITER-1", "ITER-2"} else issue.state})
            for issue in snapshot.issues if issue.key != "ITER-30"
        ),
    })
