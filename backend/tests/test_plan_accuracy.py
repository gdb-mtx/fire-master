"""The accuracy pass, Dec 2026: balances from the accounts, RRSP growth, the sale tax
on depreciation, and the pages that ran on the bare budget.

Opt-in keys (`balance_from_roles`, `rrsp.return_rate`, `rrsp.withholding_rate`,
`property_sales[].recapture_tax`): unset, the pool engine is unchanged byte for byte
(tests/test_wealth_pools_golden.py). The timeline, Monte Carlo and the Tracker's
target are fixes, not options: they left out costs the plan already carried.

Frozen today is 2026-04-14. Growth and interest are off wherever a dollar is exact.
"""

from contextlib import ExitStack
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.engines.fire_projections import (
    FireProjectionsEngine,
    live_pool_balance,
    property_sale_net_proceeds,
)
from app.engines.monte_carlo import MonteCarloEngine
from app.engines.net_worth import NetWorthEngine
from app.engines.spending import SpendingEngine
from tests.conftest import _make_fire_config
from tests.test_cash_cushion import QUIET, _run
from tests.test_monte_carlo import _mc_env, frozen_today_mc  # noqa: F401 (fixture)
from tests.test_projection_snapshots import _make_engine
from app.schemas.fire import NetWorthBreakdown


def _acct(role, dollars, is_asset=True):
    return SimpleNamespace(fire_role=role, current_balance=int(dollars * 100), is_asset=is_asset)


ACCOUNTS = [
    _acct("retirement_core", 500_000), _acct("Retirement_Supplemental ", 10_000),
    _acct("retirement_bridge", 180_000), _acct("tax_free_reserve", 25_000),
    _acct("cash_reserve", 90_000), _acct(None, 9_999),
]
IRA_ROLES = ["retirement_core", "retirement_supplemental"]


def _pool_engine(ca, accounts=ACCOUNTS, liquid=5_000_000):
    config = _make_fire_config(social_security_monthly=0, healthcare_monthly_cost=None,
                               target_annual_spending=12_000_000, date_of_birth=date(1973, 7, 1))
    config.custom_assumptions = {"projection": QUIET, **ca}
    breakdown = NetWorthBreakdown(liquid=liquid, retirement=0, real_estate_equity=0,
                                  illiquid_private=0, other=0)
    return _make_engine(config, breakdown, accounts, [], [])


# ── Balances from the accounts ───────────────────────────────────────────────

def test_live_balance_sums_matching_roles_only():
    assert live_pool_balance({"balance_from_roles": IRA_ROLES}, ACCOUNTS) == 510_000
    assert live_pool_balance({}, ACCOUNTS) is None
    # A renamed role must not quietly empty the pool: the typed balance stands.
    assert live_pool_balance({"balance_from_roles": ["retired_core"]}, ACCOUNTS) is None


@pytest.mark.asyncio
async def test_pools_start_from_the_accounts(frozen_today):
    ca = {
        "sepp": {"ira_a_balance": 350_000, "ira_b_balance": 80_000, "sepp_monthly": 0,
                 "ira_growth_rate": 0.0, "balance_from_roles": IRA_ROLES},
        "rrsp": {"total_available": 120_000, "monthly_net": 1_500, "start_date": "2030-01",
                 "balance_from_roles": ["retirement_bridge"], "withholding_rate": 0.15},
        "roth_pool": {"balance_from_roles": ["tax_free_reserve"], "return_rate": 0.0},
    }
    r, pts = await _run(_pool_engine(ca), months=2)
    assert (pts[0].ira_sepp, pts[0].ira_growth) == (350_000, 160_000)  # IRA-A keeps its typed size
    assert pts[0].rrsp == pytest.approx(180_000 * 0.85)
    assert pts[0].roth == 25_000
    row = next(a for a in r.assumptions if a.key == "retirement_balances")
    assert row.value == "from your accounts" and "$510,000" in row.detail


@pytest.mark.asyncio
async def test_ira_a_never_exceeds_the_accounts(frozen_today):
    ca = {"sepp": {"ira_a_balance": 900_000, "ira_b_balance": 1, "sepp_monthly": 0,
                   "ira_growth_rate": 0.0, "balance_from_roles": IRA_ROLES}}
    _, pts = await _run(_pool_engine(ca), months=1)
    assert (pts[0].ira_sepp, pts[0].ira_growth) == (510_000, 0)


@pytest.mark.asyncio
async def test_typed_balances_are_flagged_as_typed(frozen_today):
    ca = {"sepp": {"ira_a_balance": 0, "ira_b_balance": 100_000, "sepp_monthly": 0}}
    r, _ = await _run(_pool_engine(ca), months=1)
    row = next(a for a in r.assumptions if a.key == "retirement_balances")
    assert row.value == "typed in" and row.is_default


# ── RRSP growth ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rrsp_grows_before_and_during_the_draws(frozen_today):
    rrsp = {"total_available": 200_000, "monthly_net": 2_000, "start_date": "2027-04"}
    _, flat = await _run(_pool_engine({"rrsp": rrsp}), months=400)
    _, grown = await _run(_pool_engine({"rrsp": {**rrsp, "return_rate": 0.06}}), months=400)
    # Month 12 = Apr 2027, the first draw. Twelve quiet months of growth come first.
    assert flat[11].rrsp == 200_000
    assert grown[11].rrsp == pytest.approx(200_000 * 1.005 ** 12, abs=1)
    assert grown[12].rrsp == pytest.approx(200_000 * 1.005 ** 13 - 2_000, abs=1)

    def paid(p):
        return sum(x.rrsp_draw for x in p.values())
    assert paid(flat) == 200_000 and paid(grown) > 260_000


# ── Tax on depreciation at a sale ────────────────────────────────────────────

def test_recapture_tax_comes_off_the_proceeds():
    sale = {"value": 500_000, "agent_fee_pct": 0.06, "cost_basis": 500_000, "ltcg_rate": 0.15}
    before = property_sale_net_proceeds(sale, 24, 0.0)
    assert before == 470_000
    assert property_sale_net_proceeds({**sale, "recapture_tax": 30_000}, 24, 0.0) == 440_000
    assert property_sale_net_proceeds({**sale, "recapture_tax": None}, 24, 0.0) == before


# ── The timeline and Monte Carlo pay the plan's bills ────────────────────────

HOMES = {"property_sales": [
    # carried on top of the budget until it sells in month 24
    {"key": "mountain_house", "monthly_cost": 1_800, "in_base_burn": False, "sale_date": "2028-04"},
    # inside the budget; sells in month 24 too, rent after
    {"key": "river_house", "monthly_cost": 1_000, "in_base_burn": True, "post_sale_rent": 2_700,
     "sale_date": "2028-04"},
]}


def _zero_growth_config():
    config = _make_fire_config(expected_annual_return=3.0, expected_inflation_rate=3.0,
                               social_security_monthly=0, target_retirement_date=date(2026, 1, 1))
    config.custom_assumptions = {**HOMES, "monte_carlo": {"return_std": 0, "inflation_std": 0}}
    return config


@pytest.mark.asyncio
async def test_timeline_spending_includes_homes_and_health(frozen_today):
    config = _zero_growth_config()
    with ExitStack() as stack:
        for name, value in (("get_effective_config", config), ("_get_annual_spending", 8_400_000),
                            ("_get_annual_income", 0), ("_get_income_sources", []),
                            ("_get_cashflow_events", [])):
            stack.enter_context(patch.object(FireProjectionsEngine, name, AsyncMock(return_value=value)))
        stack.enter_context(patch.object(NetWorthEngine, "calculate_current",
                                         AsyncMock(return_value=MagicMock(net_worth=5_000_000.0))))
        r = await FireProjectionsEngine(MagicMock()).project_lifetime("moderate")
    monthly = {round(p.age - r.points[0].age): p.spending / 12 for p in r.points}
    assert monthly[0] == pytest.approx(7_000 + 1_800 + 600, abs=1)           # health is $600
    assert monthly[2] == pytest.approx(7_000 - 1_000 + 2_700 + 600, abs=1)   # both sold
    assert monthly[13] == pytest.approx(7_000 - 1_000 + 2_700, abs=1)        # on Medicare


@pytest.mark.asyncio
async def test_monte_carlo_spends_the_same_money(frozen_today_mc):  # noqa: F811
    config = _zero_growth_config()
    with _mc_env(config, net_worth=5_000_000.0, spending_cents=8_400_000):
        r = await MonteCarloEngine(db=None).run_simulation(n_runs=5, seed=1)
    p50 = [c.p50 for c in r.percentile_curves]
    spent = [a - b for a, b in zip(p50, p50[1:])]
    assert spent[0] == spent[1] == pytest.approx(12 * (7_000 + 1_800 + 600), abs=1)
    assert spent[2] == pytest.approx(12 * (7_000 - 1_000 + 2_700 + 600), abs=1)
    assert spent[13] == pytest.approx(12 * (7_000 - 1_000 + 2_700), abs=1)


# ── The Tracker's target ─────────────────────────────────────────────────────

async def _target(config, **kw):
    with patch.object(FireProjectionsEngine, "get_effective_config", AsyncMock(return_value=config)):
        return await SpendingEngine(MagicMock()).get_plan_tracker_target(**kw)


@pytest.mark.asyncio
async def test_tracker_target_is_the_plan_less_homes_plus_health():
    config = _zero_growth_config()
    config.target_annual_spending = 8_400_000
    target, lines = await _target(config)
    assert target == 7_000 - 1_000 + 600  # the home carried on top was never in the budget
    assert [round(x.amount) for x in lines] == [7_000, -1_000, 600]
    # Adjusted leaves the premiums out of spending, so the target drops their line too.
    target, lines = await _target(config, adjusted=True)
    assert target == 6_000 and [round(x.amount) for x in lines] == [7_000, -1_000]


@pytest.mark.asyncio
async def test_tracker_target_without_a_budget_falls_back():
    config = _zero_growth_config()
    config.target_annual_spending = None
    assert await _target(config) == (SpendingEngine.TRACKER_FALLBACK_TARGET, [])
