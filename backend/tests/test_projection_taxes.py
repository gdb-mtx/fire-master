"""Taxes on withdrawals and "paid until" inside the pool engine, Dec 2026.

The tax arithmetic itself is tests/test_withdrawal_tax.py. These pin what the engine
does with it: what counts as income each year, when the bill lands, that paying it
costs exactly what it says, and that a plan without the switch is untouched (byte for
byte: tests/test_wealth_pools_golden.py).

Frozen today is 2026-04-14. Growth and inflation are off, so every dollar is exact.
"""

from datetime import date

import pytest

from app.engines.withdrawal_tax import YearIncome, year_tax
from tests.conftest import _make_fire_config
from tests.test_cash_cushion import FLAT, _ca, _event, _source
from tests.test_projection_snapshots import _make_engine
from app.models.enums import IncomeType
from app.schemas.fire import NetWorthBreakdown

OLD_ENOUGH = date(1965, 1, 15)  # 61: the IRAs are open, no required withdrawals before 2038


def _engine(ca, *, liquid=0, dob=OLD_ENOUGH, spending=10_000, inflation=0.0, events=(), sources=(), **cfg):
    config = _make_fire_config(**{
        "social_security_monthly": 0, "healthcare_monthly_cost": None, "expected_inflation_rate": inflation,
        "target_annual_spending": spending * 12 * 100, "date_of_birth": dob, **cfg})
    config.custom_assumptions = ca
    breakdown = NetWorthBreakdown(liquid=liquid, retirement=0, real_estate_equity=0, illiquid_private=0, other=0)
    return _make_engine(config, breakdown, [], list(events), list(sources))


async def _pair(make, **kw):
    """The same plan without and with tax."""
    off = await make().project_wealth_pools(bridge_months=1200, taxes=False, **kw)
    on = await make().project_wealth_pools(bridge_months=1200, taxes=True, **kw)
    return off, on


def _year(points, y, field):
    return sum(getattr(p, field) for p in points if p.date.startswith(str(y)))


@pytest.mark.asyncio
async def test_ira_withdrawals_are_taxed_the_next_april(frozen_today):
    def make():
        return _engine(_ca(ira_b=5_000_000, **FLAT))
    off, on = await _pair(make, end_age=75)
    assert not off.taxes_on and off.tax_years == [] and all(p.tax_paid == 0 for p in off.points)

    row = next(t for t in on.tax_years if t.year == 2028)
    drawn = _year(on.points, 2028, "ira_draw")
    assert row.pretax_withdrawals == pytest.approx(drawn, abs=12)
    assert row.total == pytest.approx(year_tax(YearIncome(pretax=drawn), over_65=False).total, abs=5)
    # One bill, in April 2029, and it is a bill: it sits with the money going out.
    paid = [(p.date[:7], p.tax_paid, p.event_expense) for p in on.points if p.tax_paid and p.date.startswith("2029")]
    assert paid == [("2029-04", row.total, row.total)]
    # The withdrawal that pays the bill is income too: 2029 draws more than plain spending.
    assert _year(on.points, 2029, "ira_draw") == pytest.approx(120_000 + row.total, abs=20)
    # With no growth, the plan ends poorer by exactly the tax paid.
    assert off.total_at_end - on.total_at_end == pytest.approx(sum(p.tax_paid for p in on.points), abs=30)


@pytest.mark.asyncio
async def test_plan_setting_decides_unless_asked(frozen_today):
    ca = _ca(ira_b=3_000_000, **FLAT, withdrawal_taxes=True)
    on = await _engine(ca).project_wealth_pools(end_age=70)
    off = await _engine(ca).project_wealth_pools(end_age=70, taxes=False)
    assert on.taxes_on and on.tax_years and not off.taxes_on
    say = {r.taxes_on: next(a for a in r.assumptions if a.key == "withdrawal_taxes") for r in (on, off)}
    assert say[False].kind == "limit" and say[False].value == "not counted"
    assert say[True].kind != "limit" and say[True].value == "federal only"


@pytest.mark.asyncio
async def test_brokerage_pays_tax_on_profit_only(frozen_today):
    def make(**tax):
        ca = _ca(taxable=4_000_000, **FLAT)
        ca["tax"] = {"cost_basis_pct": 0.25, **tax}
        return _engine(ca, spending=20_000)
    on = await make().project_wealth_pools(end_age=70, bridge_months=1200, taxes=True)
    y = next(t for t in on.tax_years if t.year == 2027)
    sold = _year(on.points, 2027, "taxable_draw")
    assert sold > 200_000
    assert y.gains == pytest.approx(sold * 0.75, rel=1e-3)  # no growth: the profit share never moves
    assert y.pretax_withdrawals == 0


@pytest.mark.asyncio
async def test_new_money_in_the_brokerage_has_no_profit(frozen_today):
    """A windfall swept into the brokerage and sold again owes nothing."""
    ca = _ca(**FLAT, cash_cushion_months=3, invest_cash_above_cushion=True)
    on = await _engine(ca, liquid=2_000_000).project_wealth_pools(end_age=70, bridge_months=1200, taxes=True)
    assert _year(on.points, 2028, "taxable_draw") > 100_000
    assert all(t.gains == 0 and t.total == 0 for t in on.tax_years)


@pytest.mark.asyncio
async def test_inflation_turns_basis_into_taxed_profit(frozen_today):
    """Balances are in today's dollars, the tax office counts nominal ones: money that
    only kept up with prices still shows a profit."""
    ca = _ca(taxable=4_000_000, **FLAT)
    ca["tax"] = {"cost_basis_pct": 1.0}
    on = await _engine(ca, inflation=3.0).project_wealth_pools(end_age=75, bridge_months=1200, taxes=True)
    share = {t.year: t.gains / _year(on.points, t.year, "taxable_draw") for t in on.tax_years if t.year >= 2027}
    assert 0 < share[2027] < 0.06 and share[2035] == pytest.approx(1 - 0.97 ** 9.2, abs=0.02)


@pytest.mark.asyncio
async def test_rrif_is_taxed_gross_with_credit_for_what_was_withheld(frozen_today):
    ca = _ca(ira_b=3_000_000, **FLAT)
    ca["rrsp"] = {"total_available": 500_000, "monthly_net": 1_700, "start_date": "2026-05", "withholding_rate": 0.15}
    on = await _engine(ca).project_wealth_pools(end_age=70, bridge_months=1200, taxes=True)
    y = next(t for t in on.tax_years if t.year == 2027)
    gross = 12 * 1_700 / 0.85
    assert y.rrif == pytest.approx(gross, abs=1)
    want = year_tax(YearIncome(pretax=y.pretax_withdrawals, foreign_pension=gross, foreign_withheld=gross * 0.15))
    without_credit = year_tax(YearIncome(pretax=y.pretax_withdrawals + gross))
    assert y.total == pytest.approx(want.total, abs=2)
    assert without_credit.total - want.total == pytest.approx(gross * 0.15, abs=1)


@pytest.mark.asyncio
async def test_rent_and_events_are_not_taxed_other_income_is(frozen_today):
    sources = [_source("Cabin", IncomeType.RENTAL, 2_000), _source("Annuity", IncomeType.OTHER, 9_000)]
    for s in sources:
        s.is_taxable = True
    ca = _ca(**FLAT)
    on = await _engine(ca, liquid=500_000, sources=sources,
                       events=[_event("Gift", "income", 50_000, date(2027, 6, 1))]
                       ).project_wealth_pools(end_age=66, bridge_months=1200, taxes=True)
    y = next(t for t in on.tax_years if t.year == 2027)
    assert y.total == pytest.approx(year_tax(YearIncome(other=108_000)).total, abs=2)


@pytest.mark.asyncio
async def test_the_bill_never_sizes_the_cash_cushion(frozen_today):
    def make():
        return _engine(_ca(ira_b=5_000_000, **FLAT, cash_cushion_months=6), liquid=60_000)
    off, on = await _pair(make, end_age=70)
    assert [p.cash_cushion for p in off.points] == [p.cash_cushion for p in on.points]
    assert sum(p.tax_paid for p in on.points) > 0


# ── Paid until ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_paid_until_names_the_month_the_bills_stop(frozen_today):
    # $245K at $10K a month, no savings: 24 full months, and the 25th comes up short.
    u = await _engine(_ca(**FLAT), liquid=245_000).paid_until()
    assert (u.date, u.age) == ("2028-04", 63.2) and u.short_months == 0 and not u.taxes_on


@pytest.mark.asyncio
async def test_paid_until_uses_one_cautious_rate_everywhere(frozen_today):
    ca = _ca(ira_b=1_000_000, taxable=300_000, roth=100_000, **FLAT)
    ca["sepp"]["ira_growth_rate"] = ca["taxable_pool"]["return_rate"] = ca["roth_pool"]["return_rate"] = 0.20
    u = await _engine(ca).paid_until()
    # $1.4M paying $120K a year at 3.5% lasts 15 years, from 61.2. At 20% it never runs out.
    assert u.growth == 0.035 and u.age == pytest.approx(61.2 + 15.1, abs=0.3)

    flat = _ca(ira_b=1_000_000, taxable=300_000, roth=100_000, **FLAT, cautious_growth=0.0)
    v = await _engine(flat).paid_until()
    assert v.growth == 0 and v.age < u.age


@pytest.mark.asyncio
async def test_paid_until_past_the_horizon_and_a_gap_that_recovers(frozen_today):
    rich = await _engine(_ca(ira_b=20_000_000, **FLAT)).paid_until()
    assert rich.age is None and rich.horizon_age == 95 and rich.short_months == 0
    # At 57 the IRA is locked: cash runs dry, then 59½ opens it. Not the end.
    bridge = await _engine(_ca(ira_b=20_000_000, **FLAT, open_all_iras_after_59_5=True),
                           liquid=60_000, dob=date(1969, 1, 15)).paid_until()
    assert bridge.age is None and bridge.short_months > 12


@pytest.mark.asyncio
async def test_tax_shortens_paid_until(frozen_today):
    def make():
        return _engine(_ca(ira_b=1_800_000, **FLAT))
    before, after = await make().paid_until(taxes=False), await make().paid_until(taxes=True)
    assert after.taxes_on and after.age < before.age - 1
