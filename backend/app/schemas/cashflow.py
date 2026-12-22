"""Schemas for cash flow events and runway projections."""

import datetime as _dt
from uuid import UUID

from pydantic import BaseModel, Field, computed_field


class CashflowEventCreate(BaseModel):
    name: str
    event_type: str  # "income" or "expense"
    # Dollars, a SIZE (converted to cents on save): event_type sets the direction.
    # A negative expense would silently project as income.
    amount: float = Field(ge=0.0)
    date: _dt.date
    is_recurring: bool = False
    recurrence: str | None = None  # "monthly", "quarterly", "annual"
    end_date: _dt.date | None = None
    probability: float = Field(1.0, ge=0.0, le=1.0)  # 0 is valid: a parked event
    status: str = "planned"
    category: str | None = None
    linked_account_id: UUID | None = None
    # The amount follows the linked account's balance (a 0% card paid off in one go).
    # `amount` stays stored and is used if the account goes away.
    amount_from_account: bool = False
    notes: str | None = None


class CashflowEventUpdate(BaseModel):
    name: str | None = None
    event_type: str | None = None
    amount: float | None = Field(None, ge=0.0)
    date: _dt.date | None = None
    is_recurring: bool | None = None
    recurrence: str | None = None
    end_date: _dt.date | None = None
    probability: float | None = Field(None, ge=0.0, le=1.0)
    status: str | None = None
    category: str | None = None
    linked_account_id: UUID | None = None
    amount_from_account: bool | None = None
    notes: str | None = None


class CashflowEventResponse(BaseModel):
    id: UUID
    name: str
    event_type: str
    amount_cents: int
    date: _dt.date
    is_recurring: bool
    recurrence: str | None = None
    end_date: _dt.date | None = None
    probability: float = 1.0
    status: str = "planned"
    category: str | None = None
    linked_account_id: UUID | None = None
    amount_from_account: bool = False
    live_amount_cents: int | None = None  # the linked account's balance, when the amount follows it
    notes: str | None = None
    created_at: _dt.datetime | None = None

    @computed_field
    @property
    def amount(self) -> float:
        """What projections use: the live amount when the event follows an account."""
        return (self.amount_cents if self.live_amount_cents is None else self.live_amount_cents) / 100

    model_config = {"from_attributes": True}


class MonthlyProjectionPoint(BaseModel):
    month: str  # "YYYY-MM"
    starting_cash: float
    income: float
    expenses: float
    net: float
    ending_cash: float
    events: list[str]  # names of events hitting this month
    from_day: int | None = None  # month 0 only: the row covers this day → month end


class BurnExclusion(BaseModel):
    """A trailing-window payment left out of the burn: it paid a cashflow event."""
    event_name: str
    amount: float
    date: _dt.date
    merchant: str | None = None


class ScenarioSale(BaseModel):
    """A pinned property sale from the active plan, as the Runway applies it."""
    key: str
    month: str  # "YYYY-MM"
    month_index: int  # row index in the projection
    net_proceeds: float  # lands in this month (same formula as the Retirement engine)
    proceeds_to: str  # where the Retirement engine routes it ("taxable" / "cash")
    # What the Runway APPLIES per month from the sale on. Future sale: post-sale rent −
    # carrying cost, and the property's rental income stops. Closed sale: only what the
    # baseline still remembers — the trailing burn's shrinking share, modeled income;
    # 0 against a burn / income the user typed.
    burn_change: float
    income_change: float
    closed: bool = False  # sale already happened: no proceeds (they're in the balance)


class RunwayResponse(BaseModel):
    current_cash: float
    monthly_burn: float  # active baseline (override or trailing)
    monthly_income: float  # CURRENT month's baseline (override, or modeled from income sources — tapers over the projection)
    net_monthly: float  # current-month income minus burn
    months_remaining: float | None  # from the projection's cash-zero crossing; None if cash never hits zero in the window
    cash_zero_date: _dt.date | None
    income_provenance: str = "modeled"  # "override" | "modeled" — where monthly_income came from
    modeled_income: float = 0  # this month's income-sources figure, reported even when an override replaces it
    trailing_burn: float  # trailing 90-day average, event-matched payments excluded (the default burn)
    trailing_burn_raw: float = 0  # the same average with nothing excluded
    burn_exclusions: list[BurnExclusion] = []
    trailing_income: float  # observed trailing average — REFERENCE ONLY, never a projection input
    projection: list[MonthlyProjectionPoint]
    scenario_name: str | None = None  # active scenario whose pinned property sales are applied
    scenario_sales: list[ScenarioSale] = []
