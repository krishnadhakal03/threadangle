"""Phase 4, Gate 2 — monthly cost report tests.

``GET /api/generate/video/cost-report?month=YYYY-MM`` reads ledger
actuals only (never estimates): a dry-run month returns $0 with
``dry_run_confirmed: true``; an unknown month returns empty totals
(200), not an error; a NULL actual counts as "not yet known" (in
``actual_pending_count``), never as zero. Driven through the real
app (conftest ``auth_client`` + ``test_db`` share one isolated DB).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from models import CostLedger, Generation, User  # noqa: E402


async def _seed_ledger_rows(test_db, month_rows):
    """Seed generations + ledger rows.

    ``month_rows``: list of (month "YYYY-MM", provider, planned,
    actual-or-None). Returns the owner id. All rows belong to the
    conftest user test@example.com.
    """
    async with test_db() as session:
        owner = (
            await session.execute(
                select(User).where(User.email == "test@example.com")
            )
        ).scalar_one()
        for i, (month, provider, planned, actual) in enumerate(month_rows):
            gen = Generation(
                user_id=owner.id,
                input_type="text",
                input_content=f"topic {i}",
                topic=f"topic {i}",
                status="success",
            )
            session.add(gen)
            await session.flush()
            session.add(
                CostLedger(
                    generation_id=gen.id,
                    provider=provider,
                    resource=f"{provider} test row {i}",
                    planned_cost_usd=planned,
                    actual_cost_usd=actual,
                    credits_planned=0.0,
                    credits_actual=0.0,
                    recorded_at=datetime(
                        int(month[:4]), int(month[5:7]), 15, 12, 0, 0
                    ),
                )
            )
        await session.commit()
        return owner.id


async def test_cost_report_returns_ledger_actuals(auth_client, test_db):
    await _seed_ledger_rows(
        test_db,
        [
            ("2026-12", "runway", 2.00, 1.50),
            ("2026-12", "runway", 1.00, 0.50),
            ("2026-12", "elevenlabs", 0.30, 0.30),
            ("2026-11", "runway", 5.00, 5.00),  # other month: excluded
        ],
    )
    resp = await auth_client.get(
        "/api/generate/video/cost-report?month=2026-12"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["month"] == "2026-12"
    assert body["total_cost_usd_actual"] == 2.30
    assert body["total_cost_usd_planned"] == 3.30
    assert body["rows"] == 3
    assert body["actual_pending_count"] == 0
    assert body["per_provider"]["runway"] == {
        "actual_cost_usd": 2.0,
        "planned_cost_usd": 3.0,
        "rows": 2,
    }
    assert body["per_provider"]["elevenlabs"]["actual_cost_usd"] == 0.30
    assert body["dry_run_confirmed"] is False
    assert body["per_pipeline"] == {}
    assert "does not record pipeline" in body["per_pipeline_note"]
    assert "2026-12" in body["months_with_ledger_rows"]
    assert "2026-11" in body["months_with_ledger_rows"]


async def test_cost_report_dry_run_month_returns_zero(auth_client, test_db):
    """Dry-run rows record planned = actual = 0: $0, confirmed."""
    await _seed_ledger_rows(
        test_db,
        [
            ("2026-12", "runway", 0.0, 0.0),
            ("2026-12", "elevenlabs", 0.0, 0.0),
        ],
    )
    resp = await auth_client.get(
        "/api/generate/video/cost-report?month=2026-12"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_cost_usd_actual"] == 0.0
    assert body["total_cost_usd_planned"] == 0.0
    assert body["dry_run_confirmed"] is True


async def test_cost_report_null_actual_is_pending_not_zero(
    auth_client, test_db
):
    """A NULL actual is 'not yet known': excluded from the total,
    counted as pending, and it blocks the dry-run confirmation."""
    await _seed_ledger_rows(
        test_db,
        [
            ("2026-12", "runway", 1.00, None),
            ("2026-12", "elevenlabs", 0.30, 0.30),
        ],
    )
    resp = await auth_client.get(
        "/api/generate/video/cost-report?month=2026-12"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_cost_usd_actual"] == 0.30
    assert body["total_cost_usd_planned"] == 1.30
    assert body["actual_pending_count"] == 1
    assert body["dry_run_confirmed"] is False


async def test_cost_report_unknown_month_returns_empty_not_error(
    auth_client, test_db
):
    await _seed_ledger_rows(
        test_db, [("2026-12", "runway", 1.00, 1.00)]
    )
    resp = await auth_client.get(
        "/api/generate/video/cost-report?month=2026-01"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_cost_usd_actual"] == 0.0
    assert body["total_cost_usd_planned"] == 0.0
    assert body["rows"] == 0
    assert body["per_provider"] == {}
    assert body["dry_run_confirmed"] is False


async def test_cost_report_rejects_bad_month(auth_client, test_db):
    for bad in ("2026-13", "2026-1", "Dec 2026", "202612", ""):
        resp = await auth_client.get(
            f"/api/generate/video/cost-report?month={bad}"
        )
        assert resp.status_code == 400, bad
    resp = await auth_client.get("/api/generate/video/cost-report")
    assert resp.status_code == 422  # missing required query param


async def test_cost_report_other_users_rows_excluded(
    auth_client, test_db
):
    """Another user's ledger rows never leak into my report."""
    owner_id = await _seed_ledger_rows(
        test_db, [("2026-12", "runway", 1.00, 1.00)]
    )
    async with test_db() as session:
        other = User(email="other@example.com", password_hash="x", plan="free")
        session.add(other)
        await session.commit()
        await session.refresh(other)
        gen = Generation(
            user_id=other.id, input_type="text", input_content="x",
            topic="x", status="success",
        )
        session.add(gen)
        await session.flush()
        session.add(
            CostLedger(
                generation_id=gen.id,
                provider="runway",
                resource="other user row",
                planned_cost_usd=99.0,
                actual_cost_usd=99.0,
                credits_planned=0.0,
                credits_actual=0.0,
                recorded_at=datetime(2026, 12, 15, 12, 0, 0),
            )
        )
        await session.commit()

    resp = await auth_client.get(
        "/api/generate/video/cost-report?month=2026-12"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_cost_usd_actual"] == 1.00
    assert body["rows"] == 1


def test_cost_report_registered_on_main_app():
    """The real app serves the endpoint at its exact path."""
    import main as app_main

    paths = {getattr(route, "path", None) for route in app_main.app.routes}
    assert "/api/generate/video/cost-report" in paths
