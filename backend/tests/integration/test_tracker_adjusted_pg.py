"""The Tracker's Adjusted view and the Dashboard's account list, against real Postgres.

Both are WHERE clauses, which a mock cannot check: Adjusted leaves out health
insurance (and only health insurance: "Insurance" is also the car's and the boat's)
plus payments that paid a planned event; the Dashboard lists what net worth counts.

Runs only when TEST_DATABASE_URL is set (CI provides a service container;
locally: create a scratch DB and export TEST_DATABASE_URL — NEVER point
this at a real database, tables are created and dropped).
"""

import os
import uuid
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.dashboard import get_dashboard_summary
from app.engines.spending import SpendingEngine
from app.models.account import Account
from app.models.cashflow_event import CashflowEvent
from app.models.category_mapping import CategoryMapping
from app.models.enums import AccountType, DataSource
from app.models.transaction import Transaction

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
async def month(db):
    """This month's spending: four ordinary rows, one premium, one planned payment."""
    for raw, normalized, parent in [
        ("Groceries", "Groceries", "Food & Dining"),
        ("Auto Insurance", "Insurance", "Auto & Transport"),
        ("Health Insurance", "Insurance", "Health & Wellness"),
        ("Dentist", "Dentist", "Health & Wellness"),
        ("Tuition", "Tuition", "Education"),
    ]:
        db.add(CategoryMapping(raw_category=raw, normalized_category=normalized, parent_category=parent,
                               is_income=False, is_transfer=False))
    card = Account(name="Card", account_type=AccountType.CREDIT_CARD, source=DataSource.MANUAL,
                   current_balance=0, is_asset=False)
    db.add(card)
    await db.flush()
    for dollars, category, merchant in [
        (100, "Groceries", "Market"), (-20, "Groceries", "Market"),  # a refund
        (200, "Auto Insurance", "Car insurer"), (50, "Dentist", "Dentist"),
        (900, "Health Insurance", "Health insurer"), (1_200, "Tuition", "School"),
    ]:
        db.add(Transaction(id=uuid.uuid4(), account_id=card.id, date=TODAY, amount=-dollars * 100,
                           category=category, merchant=merchant, source=DataSource.MANUAL))
    db.add(CashflowEvent(name="School fee", event_type="expense", amount_cents=120_000, date=TODAY,
                         is_recurring=False, probability=1.0, status="planned"))
    await db.flush()
    return SpendingEngine(db)


async def test_adjusted_leaves_out_health_insurance_and_planned_payments(month):
    raw = await month.get_tracker_summary(monthly_target=1_000, exclude_planned=False)
    adjusted = await month.get_tracker_summary(monthly_target=1_000, exclude_planned=True)

    assert raw.spent_so_far == 2_430
    assert adjusted.spent_so_far == 330  # market 80, the car's insurance 200, dentist 50
    left_out = [("health_insurance", "Health insurer", 900.0), ("planned_event", "School", 1_200.0)]
    # Both views say what Adjusted leaves out.
    for view in (raw, adjusted):
        assert sorted((x.kind, x.matched_merchant, x.matched_amount)
                      for x in view.planned_exclusions) == left_out


async def test_every_tracker_view_agrees_on_adjusted(month):
    daily = await month.get_tracker_daily(monthly_target=1_000, exclude_planned=True)
    categories = await month.get_tracker_categories(exclude_planned=True)
    feed = await month.get_tracker_transactions(exclude_planned=True, limit=1000)

    assert daily.days[-1].cumulative == 330
    assert sum(c.amount for c in categories) == 330
    assert feed.total_amount == 330 and feed.total_count == len(feed.transactions) == 4


async def test_dashboard_lists_what_net_worth_counts(db):
    def account(name, dollars, **kw):
        db.add(Account(name=name, account_type=AccountType.CHECKING, source=DataSource.MANUAL,
                       current_balance=dollars * 100, **{"is_asset": True, **kw}))

    account("Savings", 5_000, fire_role="cash_reserve")
    account("No role yet", 700)  # a NULL role must not fall out with "system"
    account("Card", 300, is_asset=False)
    account("Sold home's loan", 90_000, is_asset=False, include_in_net_worth=False)
    account("Imported history", 0, fire_role="system")
    await db.flush()

    r = await get_dashboard_summary(_user="test", db=db)

    assert [a.name for a in r.accounts] == ["Savings", "No role yet", "Card"]
    assert r.account_count == 3
    assert sum(a.balance if a.is_asset else -a.balance for a in r.accounts) == r.net_worth.net_worth
