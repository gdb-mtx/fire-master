"""Income limits for free health cover (engines/health_cover.py), and what the pool
engine reports for them: each year's counted income and the limits it is held against.

The limits are checked against the published 2026 figures for a household of two
(HHS guideline 21,640; Oregon's chart HIM-5063). The engine tests reuse the plans in
tests/test_projection_taxes.py: frozen today is 2026-04-14, growth and inflation off.
"""

from datetime import date

import pytest

from app.engines import health_cover
from app.engines.fire_projections import property_sale_gain, property_sale_net_proceeds
from app.engines.withdrawal_tax import JOINT
from app.models.enums import IncomeType
from tests.test_cash_cushion import FLAT, _ca, _source
from tests.test_projection_taxes import _engine

YOUNG = date(1975, 6, 20)  # 50: Medicare in June 2040


# ── The limits ───────────────────────────────────────────────────────────────

def test_the_guideline_grows_by_one_step_a_person():
    assert health_cover.poverty_guideline(1) == 15_960
    assert health_cover.poverty_guideline(2) == 21_640
    assert health_cover.poverty_guideline(4) == 33_000
    assert health_cover.poverty_guideline(0) == 15_960  # never fewer than one


def test_oregon_has_two_limits_for_two_people():
    low, top = health_cover.cover_limits("or", 2)
    assert (low["name"], low["yearly"], low["monthly"], low["tested"]) == ("Oregon Health Plan", 29_863, 2_489, "month")
    assert (top["name"], top["yearly"], top["monthly"], top["tested"]) == ("OHP Bridge", 43_280, 3_607, "year")


def test_any_other_state_gets_the_general_medicaid_limit():
    (only,) = health_cover.cover_limits("UT", 1)
    assert (only["key"], only["percent"], only["yearly"], only["tested"]) == ("medicaid", 138.0, 22_025, "month")
    assert health_cover.cover_limits(None, 1) == health_cover.cover_limits("UT", 1)
    assert health_cover.known_state("or") == "OR" and health_cover.known_state("UT") is None


def test_a_joint_return_is_at_least_two_people():
    assert health_cover.household_size({"household_size": 1}, JOINT) == 2
    assert health_cover.household_size({}, JOINT) == 2
    assert health_cover.household_size({"household_size": 4}, JOINT) == 4
    assert health_cover.household_size({"household_size": None}, "single") == 1


# ── What the projection reports ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_projection_carries_the_limits_and_when_medicare_starts(frozen_today):
    ca = _ca(taxable=900_000, **FLAT)
    ca["tax"] = {"filing_status": JOINT, "state": "OR"}
    run = await _engine(ca, dob=YOUNG, healthcare_monthly_cost=120_000).project_wealth_pools(
        end_age=70, bridge_months=1200, taxes=True)
    hc = run.health_cover
    assert (hc.household, hc.guideline, hc.state, hc.medicare_from) == (2, 21_640, "OR", "2040-06")
    assert [(lim.name, lim.yearly) for lim in hc.limits] == [("Oregon Health Plan", 29_863), ("OHP Bridge", 43_280)]
    assert hc.monthly_cost == 1_200

    single = await _engine(_ca(taxable=900_000, **FLAT), dob=YOUNG).project_wealth_pools(end_age=70, taxes=False)
    assert single.health_cover.household == 1 and single.health_cover.state is None
    assert [lim.key for lim in single.health_cover.limits] == ["medicaid"]


@pytest.mark.asyncio
async def test_counted_income_is_every_line_with_the_whole_of_social_security(frozen_today):
    annuity = _source("Annuity", IncomeType.OTHER, 1_000)
    annuity.is_taxable = True
    ca = _ca(ira_b=3_000_000, **FLAT)
    ca["rrsp"] = {"total_available": 500_000, "monthly_net": 1_700, "start_date": "2026-05", "withholding_rate": 0.15}
    run = await _engine(ca, sources=[annuity], social_security_monthly=200_000, social_security_start_age=62,
                        ).project_wealth_pools(end_age=70, bridge_months=1200, taxes=True)
    y = next(t for t in run.tax_years if t.year == 2028)
    assert y.other == 12_000 and y.social_security == 24_000
    assert 0 < y.taxed_social_security <= 0.85 * y.social_security  # only part of it is taxed...
    assert y.counted_income == pytest.approx(  # ...but all of it counts
        y.pretax_withdrawals + y.rrif + y.social_security + y.gains + y.interest + y.other, abs=3)
    assert 0 < y.foreign_tax_credit <= y.rrif * 0.15 + 1
    assert y.home_sale_gains == 0


@pytest.mark.asyncio
async def test_a_home_sale_counts_in_its_year_and_is_not_taxed_twice(frozen_today):
    sale = {"key": "cabin", "value": 400_000, "cost_basis": 250_000, "agent_fee_pct": 0.05, "ltcg_rate": 0.15,
            "sale_date": "2028-03", "proceeds_to": "taxable", "appreciation_rate": 0.0, "re_bucket": "income"}

    async def run(**changes):
        ca = _ca(ira_b=3_000_000, **FLAT)
        ca["property_sales"] = [{**sale, **changes}]
        return await _engine(ca).project_wealth_pools(end_age=70, bridge_months=1200, taxes=True)

    sold, held = await run(), await run(sale_date=None)
    by = {t.year: t for t in sold.tax_years}
    gain = 400_000 * 0.95 - 250_000
    assert by[2028].home_sale_gains == gain and by[2027].home_sale_gains == by[2029].home_sale_gains == 0
    assert by[2028].counted_income == pytest.approx(by[2028].pretax_withdrawals + gain, abs=2)
    # The sale's own tax came out of its proceeds: the year's income tax is on the withdrawals alone.
    assert by[2027].total > 0 and by[2028].total <= by[2027].total
    assert all(t.home_sale_gains == 0 for t in held.tax_years)

    closed = await run(sale_date="2026-01", closed=True)
    assert all(t.home_sale_gains == 0 for t in closed.tax_years)  # already happened: nothing ahead


def test_the_profit_reported_is_the_profit_taxed():
    s = {"value": 500_000, "cost_basis": 300_000, "agent_fee_pct": 0.06, "ltcg_rate": 0.15, "state_tax_rate": 0.05,
         "section_121_exclusion": 100_000, "appreciation_rate": 0.02}
    gain = property_sale_gain(s, 24, 0.0)
    price = 500_000 * 1.02 ** 2 * 0.94
    assert gain == pytest.approx(price - 300_000 - 100_000)
    assert property_sale_net_proceeds(s, 24, 0.0) == pytest.approx(price - gain * 0.20)
    assert property_sale_gain({**s, "cost_basis": 600_000}, 24, 0.0) == 0  # a loss counts as nothing
