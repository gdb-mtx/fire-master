from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.merge import json_merge_patch
from app.engines.fire_projections import FireProjectionsEngine
from app.engines.net_worth import NetWorthEngine
from app.engines.plan_months import is_closed, is_held, pin_plan_months
from app.engines.spending import SpendingEngine
from app.models.fire_config import FireConfig
from app.models.fire_config_history import FireConfigHistory
from app.models.fire_scenario import FireScenario
from app.models.fire_scenario_history import FireScenarioHistory
from app.models.goal import Goal
from app.models.income_source import IncomeSource
from app.schemas.fire import (
    FireConfigHistoryEntry,
    FireConfigResponse,
    FireConfigUpdate,
    FireMetricsResponse,
    FireNumberResponse,
    FireScenarioCreate,
    FireScenarioHistoryEntry,
    FireScenarioResponse,
    FireScenarioUpdate,
    GoalCreate,
    GoalResponse,
    GoalUpdate,
    IncomeSourceCreate,
    IncomeSourceResponse,
    IncomeSourceUpdate,
    IncomeSummaryResponse,
    LifetimeProjectionResponse,
    BridgeStatus,
    MilestonesResponse,
    ReadinessResponse,
    WealthPoolProjection,
    RetirementTimelineResponse,
    ScenarioComparison,
    ScenarioInput,
    PropertyCostLine,
    SpendingBreakdown,
    SpendingSensitivityPoint,
    SpendingSensitivityResponse,
)

router = APIRouter(prefix="/api/fire", tags=["fire"])


# --- FIRE Config ---


def _pinned_overrides(overrides: dict | None) -> dict | None:
    """Scenario overrides with plan-month offsets pinned to calendar months."""
    if not isinstance(overrides, dict) or "custom_assumptions" not in overrides:
        return overrides
    return {**overrides, "custom_assumptions": pin_plan_months(overrides["custom_assumptions"], date.today())}


@router.get("/config", response_model=FireConfigResponse)
async def get_fire_config(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    config = await engine.get_or_create_config()
    await db.commit()
    return config


@router.patch("/config", response_model=FireConfigResponse)
async def update_fire_config(
    data: FireConfigUpdate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm.attributes import flag_modified

    engine = FireProjectionsEngine(db)
    config = await engine.get_or_create_config()
    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field == "custom_assumptions":
            # RFC 7386 merge patch, NOT replace (fire-master#9): omitted keys
            # survive, explicit null deletes, explicit top-level null clears.
            # Plan-month offsets in the patch are pinned to calendar months first
            # (engines/plan_months.py) — nothing stored slides with today.
            value = json_merge_patch(
                config.custom_assumptions, pin_plan_months(value, date.today(), as_patch=True)
            )
        setattr(config, field, value)
    # JSONB columns need explicit dirty-flagging for SQLAlchemy change detection
    if "custom_assumptions" in update_data:
        flag_modified(config, "custom_assumptions")
    await db.commit()
    await db.refresh(config)
    return config


# --- FIRE Config History (fire-master#10) ---
#
# History rows are written by a Postgres trigger on every fire_config
# UPDATE/DELETE (see app/models/fire_config_history.py) — the API only reads
# and restores. Restoring is itself an UPDATE, so the pre-restore state is
# captured too; a restore can always be undone by restoring the entry the
# restore just created.


@router.get("/config/history", response_model=list[FireConfigHistoryEntry])
async def get_config_history(
    limit: int = 50,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(FireConfigHistory)
        .order_by(FireConfigHistory.id.desc())
        .limit(max(1, min(limit, 200)))
    )
    return result.scalars().all()


@router.post("/config/history/{entry_id}/restore", response_model=FireConfigResponse)
async def restore_config_history(
    entry_id: int,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm.attributes import flag_modified

    entry = await db.get(FireConfigHistory, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="History entry not found")

    engine = FireProjectionsEngine(db)
    config = await engine.get_or_create_config()

    # Route the raw JSONB snapshot through FireConfigUpdate for type coercion
    # (ISO date strings -> date objects). Only keys present in the snapshot are
    # applied; custom_assumptions is REPLACED, not merged — restore means
    # "return to exactly this state".
    snapshot = FireConfigUpdate(
        **{k: v for k, v in entry.data.items() if k in FireConfigUpdate.model_fields}
    )
    for field, value in snapshot.model_dump(exclude_unset=True).items():
        if field == "custom_assumptions":
            # An old snapshot may hold plan-month offsets; pin them where they
            # point today, as every other write does.
            value = pin_plan_months(value, date.today())
        setattr(config, field, value)
    flag_modified(config, "custom_assumptions")
    await db.commit()
    await db.refresh(config)
    return config


# --- Income Sources ---


@router.get("/income", response_model=list[IncomeSourceResponse])
async def list_income_sources(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(IncomeSource).order_by(IncomeSource.annual_amount.desc())
    )
    sources = result.scalars().all()
    return [IncomeSourceResponse.from_model(s) for s in sources]


@router.post("/income", response_model=IncomeSourceResponse)
async def create_income_source(
    data: IncomeSourceCreate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    source = IncomeSource(**data.model_dump())
    db.add(source)
    await db.commit()
    return IncomeSourceResponse.from_model(source)


@router.put("/income/{source_id}", response_model=IncomeSourceResponse)
async def update_income_source(
    source_id: UUID,
    data: IncomeSourceUpdate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    source = await db.get(IncomeSource, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Income source not found")
    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(source, field, value)
    await db.commit()
    return IncomeSourceResponse.from_model(source)


@router.delete("/income/{source_id}")
async def delete_income_source(
    source_id: UUID,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    source = await db.get(IncomeSource, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Income source not found")
    await db.delete(source)
    await db.commit()
    return {"ok": True}


@router.get("/income/summary", response_model=IncomeSummaryResponse)
async def income_summary(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(IncomeSource).where(IncomeSource.is_active == True)
    )
    sources = result.scalars().all()
    total_annual = sum(s.annual_amount for s in sources)
    by_type: dict[str, float] = {}
    for s in sources:
        key = s.income_type.value
        by_type[key] = by_type.get(key, 0) + s.annual_amount / 100

    return IncomeSummaryResponse(
        sources=[IncomeSourceResponse.from_model(s) for s in sources],
        total_annual_cents=total_annual,
        total_monthly_cents=total_annual // 12,
        by_type=by_type,
    )


# --- Goals ---


@router.get("/goals", response_model=list[GoalResponse])
async def list_goals(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Goal).order_by(Goal.created_at.desc()))
    return list(result.scalars().all())


@router.post("/goals", response_model=GoalResponse)
async def create_goal(
    data: GoalCreate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    goal = Goal(**data.model_dump())
    db.add(goal)
    await db.commit()
    return goal


@router.put("/goals/{goal_id}", response_model=GoalResponse)
async def update_goal(
    goal_id: UUID,
    data: GoalUpdate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    goal = await db.get(Goal, goal_id)
    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found")
    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(goal, field, value)
    await db.commit()
    return goal


@router.delete("/goals/{goal_id}")
async def delete_goal(
    goal_id: UUID,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    goal = await db.get(Goal, goal_id)
    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found")
    await db.delete(goal)
    await db.commit()
    return {"ok": True}


# --- Projections ---


@router.get("/number", response_model=FireNumberResponse)
async def get_fire_number(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.compute_fire_number()


@router.get("/milestones", response_model=MilestonesResponse)
async def get_milestones(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.compute_milestones()


@router.get("/bridge-status", response_model=BridgeStatus)
async def get_bridge_status(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.compute_bridge_status()


@router.get("/wealth-projection", response_model=WealthPoolProjection)
async def get_wealth_projection(
    end_age: int = 82,
    bridge_months: int = 0,
    spending_override: int | None = None,
    scenario_id: UUID | None = None,
    base: bool = False,
    taxes: bool | None = None,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Pool-aware projection of the active plan; `scenario_id` previews another
    plan without activating it, `base=true` the base plan (unknown id → 404).
    `taxes` previews the plan with or without the tax on withdrawals; unset, the
    plan's own setting (projection.withdrawal_taxes) decides."""
    engine = FireProjectionsEngine(db)
    plan = dict(scenario_id=scenario_id, base_only=base and scenario_id is None)
    what_if = dict(spending_override_cents=spending_override, taxes=taxes)
    result = await engine.project_wealth_pools(end_age, bridge_months=bridge_months, **plan, **what_if)
    if result.points:
        result.paid_until = await engine.paid_until(**plan, **what_if)
        result.inputs = await engine.projection_inputs(**plan)
    return result


def spending_breakdown(ca: dict, base_monthly: float) -> SpendingBreakdown:
    """What sits inside (and on top of) the monthly budget, per the effective config."""
    # Housing ingredients from the effective config (scenario-aware).
    # LEGACY single-property keys (miami_sale / park_city / sauvie_sale) — superseded
    # by property_sales; read with neutral defaults for author back-compat.
    miami_cfg = ca.get("miami_sale", {})
    pc_cfg = ca.get("park_city", {})
    proj_cfg = ca.get("projection", {})
    primary_all_in = miami_cfg.get("monthly_cost", 0)
    primary_pi = proj_cfg.get("primary_property_mortgage_pi", 0)
    income_property_cost = ca.get("sauvie_sale", {}).get("monthly_cost_saved", 0)
    secondary_property_cost = pc_cfg.get("monthly_cost", 0)
    post_sale_rent = miami_cfg.get("post_sale_rent", 0)

    # Generic property_sales supersede the legacy keys (same gate as the pool
    # engine). Describe each property the way the engine treats it: in_base_burn
    # costs sit INSIDE the budget and leave at sale; the others are added ON TOP
    # while held. Reading only the legacy keys showed an add-on property inside
    # the budget and understated the modeled monthly total by its cost.
    property_lines: list[PropertyCostLine] = []
    outside_budget = 0.0
    sold_adjustment = 0.0
    sales = ca.get("property_sales") or []
    if sales:
        buckets = {"miami": "primary", "park_city": "secondary", "sauvie": "income"}
        in_budget_by_bucket = {"primary": 0.0, "secondary": 0.0, "income": 0.0}
        primary_all_in = primary_pi = post_sale_rent = 0
        for sale in sales:
            cost = float(sale.get("monthly_cost", 0) or 0)
            in_budget = bool(sale.get("in_base_burn", True))
            bucket = buckets.get(sale.get("re_bucket"), sale.get("re_bucket"))
            property_lines.append(PropertyCostLine(
                label=str(sale.get("key", "property")).replace("_", " ").title(),
                monthly_cost=cost,
                mortgage_pi=float(sale.get("mortgage_pi", 0) or 0),
                in_budget=in_budget,
                post_sale_rent=float(sale.get("post_sale_rent", 0) or 0),
                held=is_held(sale),
                closed=is_closed(sale),
            ))
            if in_budget and bucket in in_budget_by_bucket:
                in_budget_by_bucket[bucket] += cost
            if is_closed(sale):
                # Already sold: the engine takes an in-budget cost off and puts any
                # rent on from month 0; a cost carried on top simply stops.
                sold_adjustment += float(sale.get("post_sale_rent", 0) or 0) - (cost if in_budget else 0.0)
            elif not in_budget:
                outside_budget += cost
            if bucket == "primary":
                primary_pi = float(sale.get("mortgage_pi", 0) or 0)
                post_sale_rent = float(sale.get("post_sale_rent", 0) or 0)
        primary_all_in = in_budget_by_bucket["primary"]
        income_property_cost = in_budget_by_bucket["income"]
        secondary_property_cost = in_budget_by_bucket["secondary"]
    non_housing = base_monthly - primary_all_in - income_property_cost - secondary_property_cost

    return SpendingBreakdown(
        primary_property_all_in=primary_all_in,
        primary_property_pi=primary_pi,
        income_property_cost=income_property_cost,
        secondary_property_cost=secondary_property_cost,
        non_housing=non_housing,
        post_sale_rent=post_sale_rent,
        properties=property_lines,
        outside_budget_monthly=outside_budget,
        sold_adjustment_monthly=sold_adjustment,
    )


@router.get("/spending-sensitivity", response_model=SpendingSensitivityResponse)
async def spending_sensitivity(
    step: int = 100_000,
    levels: int = 5,
    end_age: int = 82,
    taxes: bool | None = None,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run projections at multiple spending levels and return comparison."""
    engine = FireProjectionsEngine(db)
    config = await engine.get_effective_config()
    base_spending = await engine._get_annual_spending(config)
    healthcare = config.healthcare_monthly_cost or 0
    ca = config.custom_assumptions or {}

    base_monthly = round(base_spending / 12 / 100, 0)
    breakdown = spending_breakdown(ca, base_monthly)

    # Center on current spending, ± levels//2 steps
    half = levels // 2
    points = []
    for i in range(-half, levels - half):
        override = base_spending + i * step * 12  # step is monthly cents, convert to annual
        result = await engine.project_wealth_pools(
            end_age=end_age, spending_override_cents=override, taxes=taxes,
        )
        points.append(SpendingSensitivityPoint(
            monthly_spending=round(override / 12 / 100, 0),
            total_at_end=round(result.total_at_end, 0),
            cash_zero_month=result.cash_zero_month,
            paid_until=await engine.paid_until(spending_override_cents=override, taxes=taxes) if result.points else None,
        ))

    return SpendingSensitivityResponse(
        current_monthly=base_monthly,
        base_monthly=base_monthly,
        healthcare_monthly=round(healthcare / 100, 0),
        breakdown=breakdown,
        points=points,
    )


@router.get("/readiness", response_model=ReadinessResponse)
async def get_readiness(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.compute_readiness()


@router.get("/timeline", response_model=RetirementTimelineResponse)
async def get_timeline(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.project_timeline()


@router.get("/lifetime", response_model=LifetimeProjectionResponse)
async def get_lifetime_projection(
    scenario: str = "moderate",
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.project_lifetime(scenario)


# --- Scenarios ---


@router.post("/scenario", response_model=ScenarioComparison)
async def run_scenario(
    scenario_input: ScenarioInput,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    engine = FireProjectionsEngine(db)
    return await engine.run_scenario(scenario_input)


# --- Named Scenarios (saved assumption overrides) ---


@router.get("/scenarios", response_model=list[FireScenarioResponse])
async def list_scenarios(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(FireScenario).order_by(FireScenario.is_active.desc(), FireScenario.updated_at.desc())
    )
    return result.scalars().all()


# --- Scenario History (trigger-backed, same pattern as config history) ---


@router.get("/scenarios/history", response_model=list[FireScenarioHistoryEntry])
async def get_scenario_history(
    limit: int = 50,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(FireScenarioHistory)
        .order_by(FireScenarioHistory.id.desc())
        .limit(max(1, min(limit, 200)))
    )
    return result.scalars().all()


@router.post(
    "/scenarios/history/{entry_id}/restore", response_model=FireScenarioResponse
)
async def restore_scenario_history(
    entry_id: int,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore a scenario to a captured prior state.

    If the scenario still exists, its content (name, description, overrides)
    is restored; is_active is left as it currently stands — the active flag
    is a selection pointer, not scenario content. If the scenario was deleted,
    it is re-created under its original id, inactive, so a restore can never
    produce two active scenarios.
    """
    from datetime import datetime as _datetime

    from sqlalchemy.orm.attributes import flag_modified

    entry = await db.get(FireScenarioHistory, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="History entry not found")

    data = entry.data
    overrides = _pinned_overrides(data.get("overrides"))
    scenario = await db.get(FireScenario, UUID(data["id"]))
    if scenario:
        scenario.name = data["name"]
        scenario.description = data.get("description")
        scenario.overrides = overrides
        flag_modified(scenario, "overrides")
    else:
        scenario = FireScenario(
            id=UUID(data["id"]),
            name=data["name"],
            description=data.get("description"),
            overrides=overrides,
            is_active=False,
            created_at=_datetime.fromisoformat(data["created_at"]),
        )
        db.add(scenario)
    await db.commit()
    await db.refresh(scenario)
    return scenario


@router.post("/scenarios", response_model=FireScenarioResponse, status_code=201)
async def create_scenario(
    data: FireScenarioCreate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # If this scenario should be active, deactivate others first
    if data.is_active:
        result = await db.execute(select(FireScenario).where(FireScenario.is_active == True))
        for s in result.scalars().all():
            s.is_active = False

    scenario = FireScenario(
        name=data.name,
        description=data.description,
        overrides=_pinned_overrides(data.overrides),
        is_active=data.is_active,
    )
    db.add(scenario)
    await db.commit()
    await db.refresh(scenario)
    return scenario


@router.put("/scenarios/{scenario_id}", response_model=FireScenarioResponse)
async def update_scenario(
    scenario_id: UUID,
    data: FireScenarioUpdate,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(FireScenario).where(FireScenario.id == scenario_id)
    )
    scenario = result.scalar_one_or_none()
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    update_data = data.model_dump(exclude_unset=True)
    if "overrides" in update_data:
        update_data["overrides"] = _pinned_overrides(update_data["overrides"])
    for field, value in update_data.items():
        setattr(scenario, field, value)
    await db.commit()
    await db.refresh(scenario)
    return scenario


@router.delete("/scenarios/{scenario_id}")
async def delete_scenario(
    scenario_id: UUID,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(FireScenario).where(FireScenario.id == scenario_id)
    )
    scenario = result.scalar_one_or_none()
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    await db.delete(scenario)
    await db.commit()
    return {"ok": True}


@router.post("/scenarios/{scenario_id}/activate", response_model=FireScenarioResponse)
async def activate_scenario(
    scenario_id: UUID,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Activate a scenario — deactivates all others first."""
    result = await db.execute(
        select(FireScenario).where(FireScenario.id == scenario_id)
    )
    scenario = result.scalar_one_or_none()
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    # Deactivate all
    all_result = await db.execute(select(FireScenario).where(FireScenario.is_active == True))
    for s in all_result.scalars().all():
        s.is_active = False

    # Activate this one
    scenario.is_active = True
    await db.commit()
    await db.refresh(scenario)
    return scenario


@router.post("/scenarios/deactivate")
async def deactivate_all_scenarios(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate all scenarios — revert to base config."""
    result = await db.execute(select(FireScenario).where(FireScenario.is_active == True))
    for s in result.scalars().all():
        s.is_active = False
    await db.commit()
    return {"ok": True}


@router.get("/scenarios/{scenario_id}/preview", response_model=WealthPoolProjection)
async def preview_scenario(
    scenario_id: UUID,
    end_age: int = 82,
    bridge_months: int = 0,
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Preview wealth projection for a specific scenario without activating it."""
    result = await db.execute(
        select(FireScenario).where(FireScenario.id == scenario_id)
    )
    scenario = result.scalar_one_or_none()
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    engine = FireProjectionsEngine(db)
    return await engine.project_wealth_pools_for_scenario(
        scenario_id, end_age=end_age, bridge_months=bridge_months
    )


# --- Power endpoint ---


@router.get("/metrics", response_model=FireMetricsResponse)
async def get_fire_metrics(
    _user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """All FIRE metrics in one call — the Claude Code power endpoint."""
    engine = FireProjectionsEngine(db)
    spending_engine = SpendingEngine(db)

    fire_number = await engine.compute_fire_number()
    readiness = await engine.compute_readiness()

    # Timeline (may be None if config not set)
    config = await engine.get_or_create_config()
    timeline = None
    if config.date_of_birth and config.target_retirement_age:
        timeline = await engine.project_timeline()

    # Income summary
    result = await db.execute(
        select(IncomeSource).where(IncomeSource.is_active == True)
    )
    sources = result.scalars().all()
    total_annual = sum(s.annual_amount for s in sources)
    by_type: dict[str, float] = {}
    for s in sources:
        key = s.income_type.value
        by_type[key] = by_type.get(key, 0) + s.annual_amount / 100

    income_summary = IncomeSummaryResponse(
        sources=[IncomeSourceResponse.from_model(s) for s in sources],
        total_annual_cents=total_annual,
        total_monthly_cents=total_annual // 12,
        by_type=by_type,
    )

    # Savings rate
    savings_data = await spending_engine.get_savings_rate(months=12)

    # Goals
    goal_result = await db.execute(select(Goal).order_by(Goal.created_at.desc()))
    goals = list(goal_result.scalars().all())

    # Net worth growth
    nw_engine = NetWorthEngine(db)
    nw = await nw_engine.calculate_current()

    return FireMetricsResponse(
        fire_number=fire_number,
        readiness=readiness,
        timeline=timeline,
        income_summary=income_summary,
        savings_rate_current=savings_data.current_rate,
        savings_rate_average=savings_data.average_rate,
        net_worth_growth_30d=nw.change_30d,
        net_worth_growth_1y=None,  # TODO: compute from snapshots
        goals=goals,
    )
