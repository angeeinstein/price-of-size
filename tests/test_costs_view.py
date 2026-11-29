"""The panel's LLM costs: per day, per stage and model, and the month's budget."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pos_coordinator.models import LlmCall


async def test_costs_per_day_and_stage(admin, sessionmaker):
    now = datetime.now(UTC)
    async with sessionmaker() as s:
        for stage, model, batch, cost, at in [
            ("classify", "claude-haiku-5-5", True, "0.10", now),
            ("classify", "claude-haiku-5-5", True, "0.20", now - timedelta(days=1)),
            ("extract", "claude-sonnet-5-5", False, "1.50", now),
            ("extract", "claude-sonnet-5-5", False, "9.00", now - timedelta(days=60)),  # out
        ]:
            s.add(
                LlmCall(
                    model=model,
                    stage=stage,
                    batch=batch,
                    input_tokens=1000,
                    output_tokens=100,
                    cost_usd=Decimal(cost),
                    created_at=at,
                )
            )
        await s.commit()
    r = await admin.get("/api/panel/costs", params={"days": 30})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["per_day"]) == 2
    assert round(sum(d["cost_usd"] for d in body["per_day"]), 2) == 1.80
    stages = [(x["stage"], x["calls"], round(x["cost_usd"], 2)) for x in body["per_stage"]]
    assert stages == [("extract", 1, 1.5), ("classify", 2, 0.3)]  # most expensive first
    assert body["month"]["hard_cap_usd"] > 0
