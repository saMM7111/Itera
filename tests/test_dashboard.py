import httpx
import pytest

from itera.api import create_app
from itera.config import AppConfig


TOKEN = "synthetic-reviewer-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_app():
    return create_app(AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TOKEN}))


@pytest.mark.anyio
async def test_html_shell_works_without_auth_and_keeps_fixture_data_protected():
    app = make_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        shell = await client.get("/")
        assert shell.status_code == 200
        assert "/assets/review.js" in shell.text
        assert "frame-ancestors 'none'" in shell.headers["Content-Security-Policy"]
        assert TOKEN not in shell.text and "ITER-3" not in shell.text
        assert (await client.get("/assets/review.css")).status_code == 200
        assert (await client.get("/assets/workspace.jinja")).status_code == 404
        assert (await client.get("/review/workspace")).status_code == 401
        assert (await client.get("/review/export")).status_code == 401


@pytest.mark.anyio
async def test_fixture_workspace_simulates_leave_and_exports_the_exact_preview():
    app = make_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        baseline = (await client.get("/api/snapshot", headers=AUTH)).json()
        dashboard = await client.get("/review/workspace?leave=asha", headers=AUTH)
        report = await client.get("/review/export?leave=asha", headers=AUTH)

        assert dashboard.status_code == 200
        assert "Asha is unavailable in this preview" in dashboard.text
        assert "Fixture data" in dashboard.text and "Current" in dashboard.text and "Proposed" in dashboard.text
        assert "{{" not in dashboard.text and "{%" not in dashboard.text
        assert "Ranked option" in dashboard.text and "Standup brief" in dashboard.text
        assert 'href="#ticket-ITER-4"' in dashboard.text
        assert report.headers["Cache-Control"] == "no-store"
        assert report.json()["dry_run"] is True
        assert report.json()["unavailable"] == ["asha"]
        assert len(report.json()["proposal"]["reassignments"]) == 2
        assert (await client.get("/api/snapshot", headers=AUTH)).json() == baseline
        assert (await client.get("/review/workspace?leave=unknown", headers=AUTH)).status_code == 422


@pytest.mark.anyio
async def test_dashboard_escapes_ticket_text_in_server_rendered_html():
    app = make_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        snapshot = app.state.review.snapshot
        first = snapshot.issues[0].model_copy(update={"summary": "<img src=x onerror=alert(1)>"})
        app.state.review.snapshot = snapshot.model_copy(update={"issues": (first, *snapshot.issues[1:])})

        response = await client.get("/review/workspace", headers=AUTH)

        assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
        assert "<img src=x onerror=alert(1)>" not in response.text
