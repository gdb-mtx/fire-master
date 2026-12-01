"""The FIRE number reads the plan's recurring life, not just the budget.

Until Nov 2026 `compute_fire_number` was target spending minus undated income
sources and Social Security. It never added health insurance before Medicare or
a home carried on top of the budget, and it counted a rental for life even when
the plan sold the house. A real plan with all three read $578K against a
projection that needed about three times that.

Each line below is pinned on its own, against arithmetic done by hand in the
test, plus the case that must NOT move: a plain plan equals the old closed form.
"""

from contextlib import ExitStack
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.engines.fire_projections import FireProjectionsEngine, plan_property_lines
from app.engines.monte_carlo import DEFAULT_RETURN_STD
from app.models.enums import IncomeType

from .conftest import FROZEN_TODAY, _make_fire_config
from .test_lifetime_projection import _patch_common
from .test_runway_income import _src

R = (7.0 - 3.0) / 100 - DEFAULT_RETURN_STD ** 2 / 2  # the engine's real return
SPEND = 153_000.0     # persona target spending, a year
SS = 4_650.0 * 12     # from 67
YEARS = 90 - 53       # persona: retires at 53 (Jul 2026, 3 months after FROZEN_TODAY), lives to 90


def _phase(age: float) -> float:
    return 1.0 if age < 70 else 0.85 if age < 80 else 0.75


def _pv(yearly) -> float:
    """PV of max(0, yearly(age, yr)) from 53, discounted at the start of each year."""
    return sum(max(0.0, yearly(53 + yr, yr)) / (1 + R) ** yr for yr in range(YEARS))


def _plain(age, yr):
    return SPEND * _phase(age) - (SS if age >= 67 else 0)


def _event(name, dollars, d, *, recurring, etype="income", recurrence="monthly", probability=1.0):
    ev = MagicMock()
    ev.name = name
    ev.amount_cents = int(dollars * 100)
    ev.probability = probability
    ev.event_type = etype
    ev.is_recurring = recurring
    ev.recurrence = recurrence if recurring else None
    ev.end_date = None
    ev.date = d
    return ev


async def _fire(nwb, *, sources=(), events=(), ca=None, **config_overrides):
    config = _make_fire_config(**{"healthcare_monthly_cost": None, **config_overrides})
    # No legacy single-property blocks: the FIRE number reads property_sales only.
    config.custom_assumptions = {"rental_occupancy_rate": 1.0, **(ca or {})}
    patches = _patch_common(config, sources=sources, events=events) + [
        patch.object(FireProjectionsEngine, "_compute_net_worth_breakdown", AsyncMock(return_value=nwb)),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return await FireProjectionsEngine(db=None).compute_fire_number()


async def test_a_plain_plan_is_the_old_closed_form(frozen_today, net_worth_breakdown):
    """No health line, no properties, no events, not yet retired: nothing moves."""
    r = await _fire(net_worth_breakdown)
    assert r.fire_number == pytest.approx(_pv(_plain), abs=1.0)
    assert (r.from_age, r.horizon_age, r.discount_rate_pct) == (53.0, 90, round(R * 100, 2))


async def test_health_insurance_counts_until_medicare(frozen_today, net_worth_breakdown):
    plain = (await _fire(net_worth_breakdown)).fire_number
    with_health = (await _fire(net_worth_breakdown, healthcare_monthly_cost=60_000)).fire_number
    # $600 a month for ages 53 to 64, not phased, nothing after 65.
    assert with_health - plain == pytest.approx(sum(7_200 / (1 + R) ** yr for yr in range(12)), abs=1.0)


async def test_a_home_carried_on_top_counts_until_it_sells(frozen_today, net_worth_breakdown):
    plain = (await _fire(net_worth_breakdown)).fire_number
    cabin = {"key": "cabin", "monthly_cost": 2_000, "in_base_burn": False}

    held = (await _fire(net_worth_breakdown, ca={"property_sales": [cabin]})).fire_number
    assert held - plain == pytest.approx(
        _pv(lambda age, yr: _plain(age, yr) + 24_000 * _phase(age)) - _pv(_plain), abs=1.0)

    # Sold Jul 2028: two years after the Jul 2026 retirement, then gone.
    sold = (await _fire(net_worth_breakdown,
                        ca={"property_sales": [{**cabin, "sale_date": "2028-07"}]})).fire_number
    assert sold - plain == pytest.approx(24_000 + 24_000 / (1 + R), abs=1.0)


async def test_a_sold_home_leaves_the_budget_and_rent_arrives(frozen_today, net_worth_breakdown):
    plain = (await _fire(net_worth_breakdown)).fire_number
    condo = {"key": "condo", "monthly_cost": 3_000, "in_base_burn": True, "post_sale_rent": 1_000,
             "closed": True, "sale_date": "2026-01"}
    closed = (await _fire(net_worth_breakdown, ca={"property_sales": [condo]})).fire_number
    # From day one: 3,000 off, 1,000 on, both phased with the budget they sit in.
    assert closed == pytest.approx(_pv(lambda age, yr: _plain(age, yr) - 24_000 * _phase(age)), abs=1.0)
    assert closed < plain


async def test_a_rental_counts_at_the_plan_occupancy_and_stops_at_its_sale(frozen_today, net_worth_breakdown):
    rent = _src("Lake house rent", 24_000_00, IncomeType.RENTAL)          # $2,000 a month, no end date
    full = (await _fire(net_worth_breakdown, sources=[rent])).fire_number
    assert full == pytest.approx(_pv(lambda age, yr: _plain(age, yr) - 24_000), abs=1.0)

    half = (await _fire(net_worth_breakdown, sources=[rent], ca={"rental_occupancy_rate": 0.5})).fire_number
    assert half == pytest.approx(_pv(lambda age, yr: _plain(age, yr) - 12_000), abs=1.0)

    # The plan sells the house Jul 2028: the rent stops there (the source row has no end date).
    house = {"key": "lake_house", "monthly_cost": 0, "monthly_income": 2_000, "occupancy_adjusted": True,
             "sale_date": "2028-07"}
    sold = (await _fire(net_worth_breakdown, sources=[rent],
                        ca={"rental_occupancy_rate": 0.5, "property_sales": [house]})).fire_number
    assert sold == pytest.approx(_pv(lambda age, yr: _plain(age, yr) - (12_000 if yr < 2 else 0)), abs=1.0)


async def test_recurring_events_count_and_one_time_money_does_not(frozen_today, net_worth_breakdown):
    plain = (await _fire(net_worth_breakdown)).fire_number
    # A loan that ends: $500 a month back from Jul 2027, a year into retirement.
    stream = _event("Loan paid off", 500, date(2027, 7, 1), recurring=True)
    with_stream = (await _fire(net_worth_breakdown, events=[stream])).fire_number
    assert with_stream == pytest.approx(_pv(lambda age, yr: _plain(age, yr) - (6_000 if yr >= 1 else 0)), abs=1.0)

    lump = _event("Payout", 150_000, date(2027, 7, 1), recurring=False)
    assert (await _fire(net_worth_breakdown, events=[lump])).fire_number == pytest.approx(plain, abs=1.0)


async def test_once_retired_the_years_ahead_are_counted_not_the_years_lived(frozen_today, net_worth_breakdown):
    """Retired at 48, now 52.8: the number covers 52.8 to 90, not 48 to 90."""
    r = await _fire(net_worth_breakdown, target_retirement_age=48)
    age_now = (FROZEN_TODAY - date(1973, 7, 1)).days / 365.25
    assert r.from_age == pytest.approx(age_now, abs=0.06)

    span = 90 - age_now
    expected = 0.0
    for yr in range(int(span) + 1):
        year = sum(SPEND / 12 * _phase(age_now + yr + k / 12) - (SS / 12 if age_now + yr + k / 12 >= 67 else 0)
                   for k in range(12))
        expected += max(0.0, year) * (1.0 if yr < int(span) else span - int(span)) / (1 + R) ** yr
    assert r.fire_number == pytest.approx(expected, abs=2.0)

    from_48 = sum(max(0.0, SPEND * _phase(48 + yr) - (SS if 48 + yr >= 67 else 0)) / (1 + R) ** yr
                  for yr in range(90 - 48))
    assert r.fire_number < from_48  # what the old axis charged for


def test_plan_property_lines_follow_the_pool_engine_rules():
    today = date(2026, 4, 14)
    sales = [
        {"key": "on_top", "monthly_cost": 2_000, "in_base_burn": False, "sale_date": "2027-04"},   # month 12
        {"key": "in_budget", "monthly_cost": 3_000, "post_sale_rent": 1_000, "monthly_income": 500,
         "occupancy_adjusted": True, "sale_date": "2027-04"},
        {"key": "kept", "monthly_cost": 900, "in_base_burn": False},                                # held for good
        {"key": "gone", "monthly_cost": 4_000, "closed": True},                                     # already sold
    ]
    assert plan_property_lines(sales, 0, today, 0.7) == (2_000 + 900 - 4_000, 0.0)
    assert plan_property_lines(sales, 11, today, 0.7) == (2_000 + 900 - 4_000, 0.0)
    spend, income = plan_property_lines(sales, 12, today, 0.7)
    assert spend == -3_000 + 1_000 + 900 - 4_000
    assert income == pytest.approx(-500 * 0.7)
