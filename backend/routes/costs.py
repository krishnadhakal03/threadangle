"""Phase 4, Gate 2 — monthly cost report (read-only).

``GET /api/generate/video/cost-report?month=YYYY-MM`` returns the
month's spend from the cost ledger ONLY (``CostLedger`` — see
``utils/cost.py record_costs()``): actuals, never estimates. A row
whose actual is NULL means "not yet known", never zero — those rows
are counted in ``actual_pending_count`` and excluded from the
actual totals. A dry-run month records planned = actual = 0, so it
returns $0 with ``dry_run_confirmed: true``. A month with no ledger
rows at all returns empty totals (200), not an error.

Per-pipeline totals: the ledger does not record pipeline per
generation (no pipeline column on ``cost_ledger`` or
``generations``), so ``per_pipeline`` is empty with a note saying
so — the per-pipeline breakdown lives in ``benchmark_runs`` for
benchmark months. Nothing is invented to fill it.

``COST_REPORT_MONTHS`` (``backend/.env.example``, default 12) is
the retention window the report documents; the ledger itself is
never pruned by it, and the endpoint answers any month the ledger
holds.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import require_full_access_user
from database import get_db
from models import CostLedger, Generation, User

router = APIRouter(prefix="/api/generate/video", tags=["Costs"])

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _retention_months() -> int:
    try:
        return max(1, int(os.getenv("COST_REPORT_MONTHS", "12")))
    except ValueError:
        return 12


@router.get("/cost-report")
async def cost_report(
    month: str,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Monthly spend from the cost ledger (actuals only)."""
    if not _MONTH_RE.match(month or ""):
        raise HTTPException(
            status_code=400,
            detail="month must be YYYY-MM (e.g. 2026-12)",
        )

    rows = (
        await db.execute(
            select(CostLedger).join(
                Generation, CostLedger.generation_id == Generation.id
            ).where(
                Generation.user_id == current_user.id,
                func.strftime("%Y-%m", CostLedger.recorded_at) == month,
            )
        )
    ).scalars().all()

    per_provider: dict[str, dict] = {}
    total_actual = 0.0
    total_planned = 0.0
    actual_pending = 0
    all_actuals_zero = True
    for row in rows:
        bucket = per_provider.setdefault(
            row.provider,
            {"actual_cost_usd": 0.0, "planned_cost_usd": 0.0, "rows": 0},
        )
        bucket["rows"] += 1
        bucket["planned_cost_usd"] = round(
            bucket["planned_cost_usd"] + float(row.planned_cost_usd or 0.0), 4
        )
        total_planned = round(
            total_planned + float(row.planned_cost_usd or 0.0), 4
        )
        if row.actual_cost_usd is None:
            actual_pending += 1
            all_actuals_zero = False
        else:
            bucket["actual_cost_usd"] = round(
                bucket["actual_cost_usd"] + float(row.actual_cost_usd or 0.0), 4
            )
            total_actual = round(
                total_actual + float(row.actual_cost_usd or 0.0), 4
            )
            if float(row.actual_cost_usd or 0.0) != 0.0:
                all_actuals_zero = False

    months = (
        await db.execute(
            select(
                func.strftime("%Y-%m", CostLedger.recorded_at)
            ).join(
                Generation, CostLedger.generation_id == Generation.id
            ).where(
                Generation.user_id == current_user.id,
            ).distinct().order_by(
                func.strftime("%Y-%m", CostLedger.recorded_at).desc()
            )
        )
    ).scalars().all()

    return {
        "month": month,
        "total_cost_usd_actual": total_actual,
        "total_cost_usd_planned": total_planned,
        "actual_pending_count": actual_pending,
        "rows": len(rows),
        "per_provider": per_provider,
        "per_pipeline": {},
        "per_pipeline_note": (
            "the cost ledger does not record pipeline per generation — "
            "per-pipeline totals live in benchmark_runs for benchmark months"
        ),
        "dry_run_confirmed": bool(rows) and all_actuals_zero,
        "dry_run_note": (
            "no ledger rows for this month"
            if not rows
            else (
                "every ledger row this month records $0 actual"
                if all_actuals_zero and actual_pending == 0
                else "actual spend recorded this month"
            )
        ),
        "retention_months": _retention_months(),
        "months_with_ledger_rows": [m for m in months if m],
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
