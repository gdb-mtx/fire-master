"""Live figures for the plan: what it reads from the synced accounts, not from typing.

A typed balance is right the day it is typed. Each helper here is opt-in per
figure and falls back to the typed one when no account matches, so a renamed role
or a deleted account can't quietly zero a home or a debt.

- `property_sales[].balance_from_roles`: the home's value and loan
- a cashflow event with `custom_data.amount_from_account` and a linked account:
  what is owed (or held) there today, e.g. a 0% card paid off in one go
- retirement balances: fire_projections.live_pool_balance
"""

import logging
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.balance_snapshot import BalanceSnapshot

logger = logging.getLogger(__name__)


def _role(acct) -> str:
    return (acct.fire_role or "").lower().strip()


def roles_of(cfg: dict) -> set[str]:
    return {str(r).lower().strip() for r in (cfg.get("balance_from_roles") or [])}


def live_sale_entries(sales: list, accounts) -> list:
    """property_sales with each `balance_from_roles` entry's `value` read from the
    asset accounts in those roles and `current_mortgage_balance` from the debts.
    Copies: the stored config is never touched. A closed sale is left alone (its
    money is already in the balances), and so is any side no account matches."""
    out = []
    for s in sales:
        roles = roles_of(s) if isinstance(s, dict) and not s.get("closed") else set()
        if not roles:
            out.append(s)
            continue
        matched = [a for a in accounts if _role(a) in roles]
        assets = [a for a in matched if a.is_asset]
        debts = [a for a in matched if not a.is_asset]
        if not assets:
            logger.warning("property_sales %s: no home account in %s; the typed value is used",
                           s.get("key"), sorted(roles))
        entry = dict(s)
        if assets:
            entry["value"] = sum(a.current_balance for a in assets) / 100
        if debts:
            entry["current_mortgage_balance"] = sum(abs(a.current_balance) for a in debts) / 100
        out.append(entry)
    return out


def follows_account(cf) -> bool:
    data = getattr(cf, "custom_data", None)
    return isinstance(data, dict) and bool(data.get("amount_from_account")) and bool(cf.linked_account_id)


def event_amount_cents(cf) -> int:
    """The event's amount: its linked account's balance when it follows one
    (attach_live_event_amounts ran), otherwise the typed amount."""
    live = getattr(cf, "live_amount_cents", None)
    return live if isinstance(live, int) else cf.amount_cents


async def attach_live_event_amounts(db: AsyncSession, events) -> None:
    """Give each event that follows an account that account's balance, as a
    `live_amount_cents` attribute. Never stored: the typed amount stays in the row."""
    for e in events:
        e.live_amount_cents = None  # one session can serve the same row before and after a change
    following = [e for e in events if follows_account(e)]
    if not following:
        return
    rows = (await db.execute(
        select(Account.id, Account.current_balance)
        .where(Account.id.in_({e.linked_account_id for e in following}))
    )).all()
    balance = {i: abs(b) for i, b in rows}
    for e in following:
        e.live_amount_cents = balance.get(e.linked_account_id)


async def balance_changed_on(db: AsyncSession, account_ids) -> dict:
    """account id → the first day it showed today's balance. A date weeks back means
    nothing has moved it since: often an account whose balance is typed in by hand."""
    ids = list(account_ids)
    if not ids:
        return {}
    # Compared as sizes: the history stores a debt as a negative, the account doesn't.
    different = (
        select(BalanceSnapshot.account_id, func.max(BalanceSnapshot.date).label("last"))
        .join(Account, Account.id == BalanceSnapshot.account_id)
        .where(BalanceSnapshot.account_id.in_(ids), func.abs(BalanceSnapshot.balance) != func.abs(Account.current_balance))
        .group_by(BalanceSnapshot.account_id)
        .subquery()
    )
    rows = (await db.execute(
        select(BalanceSnapshot.account_id, func.min(BalanceSnapshot.date))
        .outerjoin(different, different.c.account_id == BalanceSnapshot.account_id)
        .where(
            BalanceSnapshot.account_id.in_(ids),
            or_(different.c.last.is_(None), BalanceSnapshot.date > different.c.last),
        )
        .group_by(BalanceSnapshot.account_id)
    )).all()
    return {i: d for i, d in rows}


def latest(dates) -> date | None:
    known = [d for d in dates if d is not None]
    return max(known) if known else None
