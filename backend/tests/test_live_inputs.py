"""Live figures: home values, loans and linked-account amounts read from the accounts.

Opt-in per figure, never stored, and a figure no account matches keeps its typed value.
The SQL side (when a balance last changed, the event join) is tests/integration/test_live_inputs_pg.py.
"""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.engines.fire_projections import build_cashflow_schedule, property_sale_net_proceeds
from app.engines.live_inputs import attach_live_event_amounts, event_amount_cents, live_sale_entries
from app.schemas.cashflow import CashflowEventResponse
from tests.test_plan_accuracy import QUIET, _acct, _pool_engine

SALE = {"key": "cabin", "value": 300_000, "current_mortgage_balance": 200_000, "agent_fee_pct": 0.05,
        "cost_basis": 900_000, "sale_date": "2027-04", "proceeds_to": "taxable",
        "balance_from_roles": ["sell_candidate", "sell_with_property"]}
HOME = [_acct("sell_candidate", 340_000), _acct("Sell_With_Property ", 150_000, is_asset=False), _acct("cash_reserve", 5)]


def test_home_value_and_loan_come_from_the_accounts():
    (live,) = live_sale_entries([SALE], HOME)
    assert (live["value"], live["current_mortgage_balance"]) == (340_000, 150_000)
    assert (SALE["value"], SALE["current_mortgage_balance"]) == (300_000, 200_000)  # the plan is untouched
    assert property_sale_net_proceeds(live, 0, 0.0) == 340_000 * 0.95 - 150_000


def test_each_side_falls_back_to_the_typed_figure():
    (no_loan,) = live_sale_entries([SALE], HOME[:1])
    assert (no_loan["value"], no_loan["current_mortgage_balance"]) == (340_000, 200_000)
    (nothing,) = live_sale_entries([SALE], [])
    assert (nothing["value"], nothing["current_mortgage_balance"]) == (300_000, 200_000)


def test_typed_and_closed_entries_are_left_alone():
    typed = {k: v for k, v in SALE.items() if k != "balance_from_roles"}
    closed = {**SALE, "closed": True}
    assert live_sale_entries([typed, closed], HOME) == [typed, closed]


@pytest.mark.asyncio
async def test_the_projection_sells_at_the_live_value(frozen_today):
    ca = {"property_sales": [{**SALE, "appreciation_rate": 0.0}], "projection": QUIET}
    r = await _pool_engine(ca, HOME).project_wealth_pools(end_age=60)
    sale = next(m for m in r.milestones if m.kind == "sale")
    assert sale.amount == pytest.approx(340_000 * 0.95 - 150_000, abs=1)


def _card(**kw):
    return SimpleNamespace(**{
        "id": uuid.uuid4(), "name": "0% card payoff", "event_type": "expense", "amount_cents": 900_000,
        "date": date(2026, 9, 1), "is_recurring": False, "recurrence": None, "end_date": None, "probability": 1.0,
        "linked_account_id": uuid.uuid4(), "custom_data": {"amount_from_account": True}, **kw})


@pytest.mark.asyncio
async def test_an_event_follows_its_account_only_when_told_to():
    follows, linked_only = _card(), _card(custom_data=None)
    db = AsyncMock()
    db.execute.return_value = MagicMock(all=lambda: [(follows.linked_account_id, 812_345)])
    await attach_live_event_amounts(db, [follows, linked_only])
    assert event_amount_cents(follows) == 812_345 and follows.amount_cents == 900_000
    assert event_amount_cents(linked_only) == 900_000
    by_month, _ = build_cashflow_schedule([follows], date(2026, 4, 14), 12)
    assert by_month == {5: [("0% card payoff", -8123.45)]}


@pytest.mark.asyncio
async def test_a_deleted_account_leaves_the_typed_amount():
    card, db = _card(), AsyncMock()
    db.execute.return_value = MagicMock(all=lambda: [])
    await attach_live_event_amounts(db, [card])
    assert event_amount_cents(card) == 900_000


@pytest.mark.asyncio
async def test_no_query_when_nothing_follows_an_account():
    db = AsyncMock()
    await attach_live_event_amounts(db, [_card(custom_data=None), MagicMock()])
    db.execute.assert_not_called()


def test_the_api_shows_the_amount_projections_use():
    row = dict(id=uuid.uuid4(), name="x", event_type="expense", amount_cents=900_000, date=date(2026, 9, 1), is_recurring=False)
    assert CashflowEventResponse(**row).amount == 9_000
    assert CashflowEventResponse(**row, live_amount_cents=812_300).amount == 8_123
