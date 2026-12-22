"""What the plan runs on, against real Postgres: when each balance last changed, an
event that follows its account, and the list the Retirement page shows.

Runs only when TEST_DATABASE_URL is set (CI provides a service container;
locally: create a scratch DB and export TEST_DATABASE_URL — NEVER point
this at a real database, tables are created and dropped).
"""

import os
from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.cashflow import create_event, list_events, update_event
from app.api.fire import get_wealth_projection
from app.engines.cashflow import CashflowEngine
from app.engines.fire_projections import FireProjectionsEngine
from app.engines.live_inputs import balance_changed_on
from app.models.account import Account
from app.models.balance_snapshot import BalanceSnapshot
from app.models.enums import AccountType, DataSource
from app.models.fire_config import FireConfig
from app.schemas.cashflow import CashflowEventCreate, CashflowEventUpdate

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DB_URL,
    reason="TEST_DATABASE_URL not set (integration tests run in CI or against a scratch DB)",
)

TODAY = date.today()


@pytest.fixture
async def db():
    """Engine + schema on the scratch database; dropped afterwards."""
    from app.core.database import Base

    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def household(db):
    """name → account, each with 40 days of history; the last change is `moved` days ago."""
    out = {}
    for name, kind, role, dollars, asset, moved in [
        ("Savings", AccountType.CHECKING, "cash_reserve", 80_000, True, 1),
        ("Old pension", AccountType.IRA, "retirement_bridge", 100_000, True, 30),
        ("Cabin", AccountType.REAL_ESTATE, "sell_candidate", 340_000, True, None),  # never moved
        ("Cabin loan", AccountType.REAL_ESTATE, "sell_with_property", 150_000, False, 12),
        ("Zero card", AccountType.CREDIT_CARD, "short_term_debt", 8_123, False, 3),
    ]:
        a = Account(name=name, account_type=kind, fire_role=role, current_balance=dollars * 100,
                    is_asset=asset, source=DataSource.MANUAL)
        db.add(a)
        await db.flush()
        for ago in range(40):
            size = dollars * 100 + (0 if moved is None or ago <= moved else 5_000)
            db.add(BalanceSnapshot(account_id=a.id, date=TODAY - timedelta(days=ago),
                                   balance=size if asset else -size, source=DataSource.MANUAL))
        out[name] = a
    db.add(FireConfig(
        date_of_birth=date(TODAY.year - 53, 7, 1), target_retirement_age=53, life_expectancy=90, fire_variant="regular",
        safe_withdrawal_rate=4.0, expected_annual_return=7.0, expected_inflation_rate=3.0,
        target_annual_spending=6_000_000, custom_assumptions={
            "rrsp": {"monthly_net": 500, "start_date": f"{TODAY.year + 1}-06", "withholding_rate": 0.15,
                     "balance_from_roles": ["retirement_bridge"]},
            "property_sales": [{"key": "cabin", "value": 1, "current_mortgage_balance": 1, "in_base_burn": False,
                                "monthly_cost": 900, "sale_date": f"{TODAY.year + 2}-06", "proceeds_to": "taxable",
                                "balance_from_roles": ["sell_candidate", "sell_with_property"]}],
        }))
    await db.commit()
    return out


@pytest.mark.asyncio
async def test_when_each_balance_last_changed(db, household):
    changed = await balance_changed_on(db, [a.id for a in household.values()])
    ago = {name: (TODAY - changed[a.id]).days for name, a in household.items()}
    assert ago == {"Savings": 1, "Old pension": 30, "Cabin": 39, "Cabin loan": 12, "Zero card": 3}


@pytest.mark.asyncio
async def test_an_event_follows_its_account_on_every_page(db, household):
    card = household["Zero card"]
    made = await create_event(CashflowEventCreate(
        name="Card payoff", event_type="expense", amount=9_000, date=TODAY + timedelta(days=60),
        linked_account_id=card.id, amount_from_account=True), _user="t", db=db)
    assert made.live_amount_cents == 812_300 and made.amount_cents == 900_000

    (listed,) = await list_events(status=None, _user="t", db=db)
    assert listed.live_amount_cents == 812_300
    assert (await CashflowEngine(db).get_active_events())[0].live_amount_cents == 812_300
    row = next(i for i in await FireProjectionsEngine(db).projection_inputs() if i.label == "Card payoff")
    assert (row.source, row.value, row.accounts) == ("live", -8_123, ["Zero card"])

    # Turned off again: the typed amount is back.
    off = await update_event(made.id, CashflowEventUpdate(amount_from_account=False), _user="t", db=db)
    assert off.amount_from_account is False
    row = next(i for i in await FireProjectionsEngine(db).projection_inputs() if i.label == "Card payoff")
    assert (row.source, row.value) == ("typed", -9_000)


@pytest.mark.asyncio
async def test_the_runway_sells_at_the_live_value(db, household):
    sales, _, _ = await CashflowEngine(db)._get_plan_sales()
    assert (sales[0]["value"], sales[0]["current_mortgage_balance"]) == (340_000, 150_000)


@pytest.mark.asyncio
async def test_the_retirement_page_gets_inputs_and_paid_until(db, household):
    r = await get_wealth_projection(end_age=82, bridge_months=0, spending_override=None, scenario_id=None,
                                    base=False, taxes=True, _user="t", db=db)
    rows = {i.label: i for i in r.inputs}
    assert rows["Cash"].value == 80_000 and rows["Cash"].source == "live"
    pension = rows["RRSP, paid out as a RRIF"]
    assert pension.value == 85_000 and pension.changed_on == (TODAY - timedelta(days=30)).isoformat()
    assert rows["Cabin, value"].value == 340_000 and rows["Cabin, loan"].value == 150_000
    assert (rows["Monthly budget"].source, rows["Monthly budget"].value) == ("typed", 5_000)
    assert rows["Cabin, on top of the budget"].value == 900
    assert r.taxes_on and r.paid_until.taxes_on and r.paid_until.growth == 0.035
