"""FIRE Projections Engine — lifetime projections, scenario modeling, readiness scoring.

EVERY projection in this module is REAL-TERMS (today's dollars): spending is
flat (constant purchasing power), SS/pension are flat (COLA offsets
inflation), and balances compound at real (after-inflation) rates. Nominal
config inputs (expected_annual_return / expected_inflation_rate) are deflated
at the point of use: real = (1 + nominal) / (1 + inflation) − 1.

Two modeling STRUCTURES remain (do not copy mechanics between them):
- project_lifetime(): single-pool net-worth simulation. Used for the
  3-scenario timeline and what-if comparisons. (Was nominal until Jul 2026.)
- project_wealth_pools(): pool-aware model (cash / taxable / IRA-A / IRA-B /
  RRSP / real estate). The trusted engine for the retirement dashboard,
  bridge chart, and scenario comparisons.
"""

import logging
import math
import uuid as uuid_mod
from copy import deepcopy
from datetime import date, timedelta
from typing import Callable
from dateutil.relativedelta import relativedelta

from sqlalchemy import Date, select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.cashflow_event import CashflowEvent
from app.models.fire_config import SCENARIO_LOCKED_COLUMNS, FireConfig
from app.models.fire_scenario import FireScenario
from app.models.goal import Goal
from app.models.income_source import IncomeSource
from app.models.net_worth_snapshot import NetWorthSnapshot
from app.engines.event_calendar import RECURRENCE_STEP_MONTHS as _RECURRENCE_STEP_MONTHS
from app.engines.event_calendar import event_occurrence_dates
from app.engines.earned_income import stops_at_retirement
from app.engines.live_inputs import (
    attach_live_event_amounts,
    balance_changed_on,
    event_amount_cents,
    follows_account,
    latest,
    live_sale_entries,
    roles_of,
)
from app.engines.plan_months import is_closed, is_held, resolve_month_offset, sale_offset
from app.engines.net_worth import NetWorthEngine
from app.engines.tax_engine import _get_rmd_divisor
from app.engines import health_cover
from app.engines.withdrawal_tax import JOINT, YearIncome, state_name, year_tax
from app.engines.spending import SpendingEngine
from app.schemas.fire import (
    BridgeStatus,
    CashRule,
    FireNumberResponse,
    HealthCover,
    HealthCoverLimit,
    IncomeStream,
    LifetimeProjectionResponse,
    Milestone,
    MilestonesResponse,
    NetWorthBreakdown,
    PaidUntil,
    ProjectionAssumption,
    ProjectionInput,
    ProjectionMilestone,
    ProjectionPoint,
    ProjectionTaxYear,
    ReadinessBreakdown,
    ReadinessResponse,
    RetirementTimelineResponse,
    ScenarioComparison,
    ScenarioInput,
    UpcomingEvent,
    WealthPoolPoint,
    WealthPoolProjection,
)

logger = logging.getLogger(__name__)


def _cents_to_dollars(cents: int) -> float:
    return cents / 100


def fmtCompact(value: float) -> str:
    """Format dollar amount compactly: $1.2M, $340K, $5.2K."""
    if abs(value) >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if abs(value) >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:,.0f}"


def _dollars_to_cents(dollars: float) -> int:
    return int(round(dollars * 100))


# Retirement spending phases (go-go / slow-go / no-go)
# Based on Blanchett (2013): real spending declines ~1-2%/yr in retirement
SPENDING_PHASES = [
    (70, 1.00),   # Active early retirement: full spending
    (80, 0.85),   # Slower pace: 85% of base
]
SPENDING_FLOOR = 0.75  # Age 80+: 75% of base

# fire_role → net worth category mapping
# speculative (crypto etc.) is deliberately NOT liquid (decided Jul 27, 2026):
# volatile assets aren't bridge fuel. It counts in net worth ("other" bucket via
# the breakdown's fallthrough) but is inert in projections — same as illiquid.
# "Paid until" (paid_until): how far it looks, and the growth it assumes unless
# projection.cautious_growth says otherwise.
PAID_UNTIL_HORIZON = 95
DEFAULT_CAUTIOUS_GROWTH = 0.035

LIQUID_ROLES = {"cash_reserve", "operating_account"}
SPECULATIVE_ROLES = {"speculative"}
RETIREMENT_ROLES = {"retirement_core", "retirement_bridge", "retirement_supplemental", "tax_free_reserve"}
RE_ASSET_ROLES = {"primary_residence", "sell_candidate", "income_producing"}
RE_LIABILITY_ROLES = {"primary_mortgage", "sell_with_property"}
ILLIQUID_ROLES = {"illiquid_private"}


def _spending_multiplier(age: float) -> float:
    """Spending multiplier based on retirement phase (go-go/slow-go/no-go)."""
    for threshold, mult in SPENDING_PHASES:
        if age < threshold:
            return mult
    return SPENDING_FLOOR



def savings_rate_component(rate: float | None) -> float:
    """Readiness sub-score (0-100) for a savings rate (%). 30%+ is full marks.

    Takes the dollar-weighted AVERAGE over the window, not the latest month: one
    miscategorized or partial month must not dominate the score. Clamped on both
    sides — fire-master#11 saw -693,000 on the 0-100 scale from an un-floored
    single-month point.
    """
    if rate is None:
        return 0.0
    return max(0.0, min(100.0, rate / 30 * 100))


def amortized_payoff(s: dict, sale_m: int) -> float:
    """Remaining mortgage at a property_sales entry's sale month. A static
    mortgage_balance_at_sale wins; else amortize the live balance forward from
    current_mortgage_balance + mortgage_rate + mortgage_pi; if rate/P&I are
    missing, fall back to the current balance as-is (conservative)."""
    if s.get("mortgage_balance_at_sale") is not None:
        return float(s["mortgage_balance_at_sale"])
    bal = s.get("current_mortgage_balance")
    if bal is None:
        return 0.0
    bal = float(bal)
    rate = s.get("mortgage_rate")
    pi = s.get("mortgage_pi")
    if not rate or not pi:
        return bal
    r = rate / 12.0
    for _ in range(max(0, int(sale_m))):
        interest = bal * r
        bal = max(0.0, bal - (pi - interest))
    return bal


def _sale_price_and_gain(s: dict, sale_m: int, re_appreciation_rate: float) -> tuple[float, float]:
    """A property_sales entry sold `sale_m` months from now: the price after agent
    fees, and the taxed profit on it (over basis and any §121 exclusion)."""
    appr = s.get("appreciation_rate")
    appr = re_appreciation_rate if appr is None else appr
    value_at_sale = float(s.get("value", 0)) * (1 + appr) ** (sale_m / 12)
    gross_after_fees = value_at_sale * (1 - s.get("agent_fee_pct", 0))
    gain = max(0.0, gross_after_fees - float(s.get("cost_basis", 0))
               - float(s.get("section_121_exclusion", 0)))
    return gross_after_fees, gain


def property_sale_gain(s: dict, sale_m: int, re_appreciation_rate: float) -> float:
    """The taxed profit on a property_sales entry: the same figure
    property_sale_net_proceeds taxes. It is income in the year of the sale for
    anything that looks at the year's income (the health-cover limits).

    Measured against the `cost_basis` entered. Depreciation taken on a rental
    lowers the real basis; unless the entry's basis is already net of it, the
    real profit is larger than this."""
    return _sale_price_and_gain(s, sale_m, re_appreciation_rate)[1]


def property_sale_net_proceeds(s: dict, sale_m: int, re_appreciation_rate: float) -> float:
    """Net cash from a property_sales entry sold `sale_m` months from now: value
    appreciated (real) to the sale month, less agent fees, capital-gains tax
    (federal + state, over basis and any §121 exclusion), the tax on depreciation
    already taken, and the mortgage payoff.
    ONE formula for every consumer — the pool engine and the Runway page.

    `recapture_tax` is a dollar amount the owner enters, not a formula: what is due
    depends on how the price splits between building and furnishings and on losses
    carried forward, which only the tax records know. Unset = none."""
    gross_after_fees, gain = _sale_price_and_gain(s, sale_m, re_appreciation_rate)
    cap_gains_tax = gain * (s.get("ltcg_rate", 0) + s.get("state_tax_rate", 0))
    recapture_tax = max(0.0, float(s.get("recapture_tax") or 0))
    return max(0.0, gross_after_fees - cap_gains_tax - recapture_tax - amortized_payoff(s, sale_m))


def live_pool_balance(cfg: dict, accounts) -> float | None:
    """Dollars held today in the accounts a retirement block points at, or None
    when the block's typed balance stands.

    Opt-in: `balance_from_roles` (a list of fire_role values) on `sepp`, `rrsp` or
    `roth_pool`. Typed balances go stale against the market; this reads the same
    synced accounts net worth does. No matching account also answers None: a
    renamed role must not quietly empty a retirement pool.
    """
    roles = {str(r).lower().strip() for r in (cfg.get("balance_from_roles") or [])}
    if not roles:
        return None
    matched = [a for a in accounts if (a.fire_role or "").lower().strip() in roles]
    if not matched:
        logger.warning("balance_from_roles %s matched no account; the typed balance is used", sorted(roles))
        return None
    cents = sum(a.current_balance if a.is_asset else -a.current_balance for a in matched)
    return max(0.0, _cents_to_dollars(cents))


def plan_property_lines(
    property_sales: list[dict], m: int, today: date, occupancy: float,
) -> tuple[float, float]:
    """What the plan's properties add to MONTHLY spending and income, `m` months
    from today, relative to the base budget and the listed income sources.

    The same rules project_wealth_pools applies to `property_sales`:
      held, carried on top of the budget (in_base_burn: false) → + its cost;
      sold (a dated sale reached, or closed) → − its cost if it sat inside the
      budget, + its post-sale rent, − its rental income (× occupancy when
      occupancy_adjusted) — the income source row has no sale-aware end date.
    Returns (spending change, income change) in dollars a month.
    """
    spend = income = 0.0
    for s in property_sales:
        if not isinstance(s, dict):
            continue
        offset = sale_offset(s, today)
        in_budget = s.get("in_base_burn", True)
        cost = float(s.get("monthly_cost", 0) or 0)
        if offset is not None and m >= offset:
            if in_budget:
                spend -= cost
            spend += float(s.get("post_sale_rent", 0) or 0)
            occ = occupancy if s.get("occupancy_adjusted") else 1.0
            income -= float(s.get("monthly_income", 0) or 0) * occ
        elif not in_budget:
            spend += cost
    return spend, income


def sale_event_suppressed(cf, property_sales: list[dict]) -> bool:
    """True when a property_sales entry owns this cashflow event: an INCOME event
    whose name contains the entry's suppress_cashflow_match (the hand-made
    "… Sale Proceeds" event the modeled sale replaces). Expense events are never
    suppressed — a special assessment on the property being sold is real money
    out (the same rule the single-pool engines follow)."""
    if cf.event_type != "income":
        return False
    name = (cf.name or "").lower()
    return any(
        (s.get("suppress_cashflow_match") or "").lower() in name
        for s in property_sales
        # a HELD property sells nothing, so it replaces no sale event
        if isinstance(s, dict) and s.get("suppress_cashflow_match") and not is_held(s)
    )


def build_cashflow_schedule(
    events,
    today: date,
    total_months: int,
    skip: "Callable[[CashflowEvent], bool] | None" = None,
) -> tuple[dict[int, list[tuple[str, float]]], dict[int, list[str]]]:
    """Expand CashflowEvent rows into a month-offset → [(label, signed $)] map.

    THE one place cashflow events become projection flows. Every engine that
    models the plan forward (project_wealth_pools, project_lifetime, Monte
    Carlo) consumes this so they cannot drift apart again (fire-master#16/#17:
    only project_wealth_pools read events; the other three simulated a
    zero-income household for an event-based plan).

    Returns (by_month, labels_by_month):
      by_month drives the money math for every month an event fires;
      labels_by_month tags label-worthy occurrences only (one-offs + the first
      remaining occurrence of a recurring) so chart markers aren't stamped on
      every month a recurring event is active.

    Rules (the Runway page consumes this same schedule):
    - Amount = amount_cents/100 × probability, signed (+income / −expense).
    - CALENDAR-month offsets (an Aug-12 event 16 days out is "next month",
      never "this month").
    - Recurring: monthly / quarterly / annual, in phase with the start date;
      end_date month is INCLUSIVE (an event ending Jul 31 still fires in July).
    - Anything dated before TODAY already happened and is already in the
      balances — dropped, one-offs and recurring occurrences alike. (Dropping
      only earlier MONTHS double-counted an event from earlier this month; not
      clamping to month 0 is the finished-severance lesson.)
    - `skip(event)` filters events another mechanism owns (e.g. a generic
      property sale that replaces its legacy "… Sale Proceeds" event, or a
      conversion event a single-pool model must not add on top of net worth).
    """
    by_month: dict[int, list[tuple[str, float]]] = {}
    labels_by_month: dict[int, list[str]] = {}
    horizon_end = today.replace(day=1) + relativedelta(months=total_months) - timedelta(days=1)
    for cf in events:
        if skip is not None and skip(cf):
            continue
        sign = 1.0 if cf.event_type == "income" else -1.0
        amount = event_amount_cents(cf) / 100.0 * sign * (cf.probability if cf.probability is not None else 1.0)
        first = True
        for occ in event_occurrence_dates(cf, today, horizon_end):
            mo = (occ.year - today.year) * 12 + (occ.month - today.month)
            by_month.setdefault(mo, []).append((cf.name, amount))
            if first:  # label only the first remaining occurrence
                labels_by_month.setdefault(mo, []).append(cf.name)
                first = False
    return by_month, labels_by_month


def cashflow_by_year(by_month: dict[int, list[tuple[str, float]]], total_years: int) -> list[float]:
    """Collapse a month-offset schedule into net signed dollars per year."""
    out = [0.0] * total_years
    for mo, entries in by_month.items():
        yr = mo // 12
        if 0 <= yr < total_years:
            out[yr] += sum(a for _, a in entries)
    return out


def _fmt_pct(rate: float) -> str:
    """0.065 → '6.5%', 0.06 → '6%' (one decimal at most)."""
    return f"{round(float(rate) * 100, 1):g}%"


def _fmt_usd(dollars: float) -> str:
    return f"${float(dollars):,.0f}"


def _fmt_month(d: date) -> str:
    return d.strftime("%b %Y")


def build_projection_assumptions(config: FireConfig, facts: dict) -> list[ProjectionAssumption]:
    """Every rule project_wealth_pools() rests on, in one plain sentence each.

    Built from the EFFECTIVE config (active scenario applied), so the list always
    describes the numbers on screen. `facts` carries what only the run knows
    (resolved values, which pools exist). A setting the user never set is flagged
    is_default — the engine default is quietly in use (e.g. brokerage growth 6.5%).
    """
    ca = config.custom_assumptions or {}
    proj = ca.get("projection") or {}
    sepp = ca.get("sepp") or {}
    taxable_cfg = ca.get("taxable_pool") or {}
    out: list[ProjectionAssumption] = []

    def add(key, label, detail, value, kind="setting", is_default=False):
        out.append(ProjectionAssumption(key=key, label=label, detail=detail, value=value,
                                        kind=kind, is_default=is_default))

    today = facts["today"]
    add("real_terms", "All figures are in today's dollars",
        f"Growth rates are after inflation, so $1 in {today.year + 24} buys what $1 buys now.",
        "today's $", kind="rule")

    rule = facts["cash_rule"]
    if rule.mode == "cushion":
        refill = []
        if facts["has_iras"] and facts["enforce_rmd"]:
            refill.append("required IRA withdrawals")
        refill.append("the brokerage")
        if facts["has_ira_b"] or (facts["open_all_iras"] and facts["has_ira_a"]):
            later = facts["ira_a_opens_later"]
            refill.append("the IRAs after 59½"
                          + (f" (the 72(t) account from {_fmt_month(later)})" if later else ""))
        if facts["has_roth"]:
            refill.append("the Roth")
        floor = f", never less than {_fmt_usd(rule.cushion_floor)}" if rule.cushion_floor else ""
        detail = (f"Cash is kept at {rule.cushion_months:g} months of what your income doesn't "
                  f"cover{floor}. When it dips, it's refilled from {', then '.join(refill)}.")
        if rule.invest_above_cushion:
            detail += " Cash above the cushion is invested in the brokerage."
        value = f"{rule.cushion_months:g} months" + (f", {_fmt_usd(rule.cushion_floor)} floor" if rule.cushion_floor else "")
        add("cash_rule", "Cash cushion", detail, value)
    else:
        n = rule.threshold_months
        add("cash_rule", "When savings start paying",
            f"Cash pays the bills until it falls below {n:g} months of what income doesn't cover. "
            "From then on savings pay each month's shortfall, so cash holds about where it was.",
            f"below {n:g} months", is_default="ira_b_draw_threshold_months" not in proj)

    if facts["has_brokerage"]:
        add("brokerage_growth", "Brokerage growth",
            "After inflation." + (" Home-sale money goes here." if facts["sales_to_brokerage"] else ""),
            f"{_fmt_pct(facts['taxable_rate'])} a year",
            is_default=taxable_cfg.get("return_rate") is None)
    if facts["has_iras"]:
        add("ira_growth", "IRA growth", "After inflation, for every IRA.",
            f"{_fmt_pct(facts['ira_rate'])} a year", is_default="ira_growth_rate" not in sepp)
    if facts["has_rrsp"]:
        rate = facts["rrsp_rate"]
        add("rrsp_growth", "RRIF growth",
            "After inflation, on what is still inside." if rate
            else "The balance only falls as it pays out. Set rrsp.return_rate to grow it.",
            f"{_fmt_pct(rate)} a year" if rate else "none",
            is_default=(ca.get("rrsp") or {}).get("return_rate") is None)
    if facts["has_iras"] or facts["has_rrsp"] or facts["has_roth"]:
        live = [f"{name} {_fmt_usd(v)}" for name, v in (
            ("IRAs", facts["live_iras"]), ("RRIF", facts["live_rrsp"]), ("Roth", facts["live_roth"]),
        ) if v is not None]
        if live:
            add("retirement_balances", "Retirement balances",
                f"Read from your accounts today: {', '.join(live)}."
                + (" The RRIF figure is after the tax withheld on the way out."
                   if facts["live_rrsp"] is not None else ""),
                "from your accounts")
        else:
            add("retirement_balances", "Retirement balances",
                "Typed into the plan. They don't follow your accounts, so they go stale as markets move.",
                "typed in", is_default=True)
    add("cash_growth", "Cash growth",
        f"Until {_fmt_month(facts['cash_cutover'])}, then {_fmt_pct(facts['cash_rate_late'])}. "
        f"Cash above {facts['cash_reserve_months']:g} months of spending earns "
        f"{_fmt_pct(facts['surplus_rate'])}.",
        f"{_fmt_pct(facts['cash_rate_early'])} a year",
        is_default=not any(k in proj for k in ("cash_savings_rate_early", "cash_savings_rate_late",
                                              "surplus_investment_rate")))
    if facts["has_real_estate"]:
        add("home_values", "Home values",
            "Until each home is sold." if facts["has_sales"] else "Homes you keep.",
            f"{_fmt_pct(facts['re_rate'])} a year", is_default="re_appreciation_rate" not in proj)
    slow, floor_m = facts["spending_slow"], facts["spending_floor"]
    if (slow != 1 or floor_m != 1) and facts["current_age"] < facts["spending_floor_age"]:
        add("spending_steps", "Spending steps down",
            f"To {_fmt_pct(slow)} of today's spending at {facts['spending_slow_age']:g}, and "
            f"{_fmt_pct(floor_m)} at {facts['spending_floor_age']:g}. Retirees tend to spend less as they age.",
            f"at {facts['spending_slow_age']:g} and {facts['spending_floor_age']:g}",
            is_default=not any(k in proj for k in ("spending_phase_slow", "spending_phase_floor",
                                                  "spending_phase_slow_age", "spending_phase_floor_age")))
    if facts["healthcare_monthly"] > 0 and facts["current_age"] < facts["medicare_age"]:
        add("health_cost", "Health insurance",
            f"Added on top of spending until Medicare at {facts['medicare_age']:g}.",
            f"{_fmt_usd(facts['healthcare_monthly'])} a month")
    if facts["ss_monthly"] > 0:
        add("social_security", "Social Security",
            f"From age {facts['ss_age']:g}, steady in today's dollars.",
            f"{_fmt_usd(facts['ss_monthly'])} a month")
    else:
        add("social_security", "Social Security",
            "None is counted. Enter your benefit and claiming age in Configure.", "none entered")
    if facts["has_rental"]:
        match = ca.get("occupancy_source_match") or []
        add("rental_occupancy", "Rental income",
            "Rent is counted at this share of a full year"
            + (f" (rentals matching: {', '.join(match)})." if match else "."),
            f"{_fmt_pct(facts['occupancy'])} occupancy",
            is_default="rental_occupancy_rate" not in ca)
    if facts["has_events"]:
        add("uncertain_money", "Uncertain money",
            "Each planned event counts at its odds on its date: a 50% event counts as half.",
            "by probability", kind="rule")
    if facts["has_iras"] and facts["enforce_rmd"]:
        add("required_withdrawals", "Required withdrawals",
            f"From {facts['rmd_age']:g} the IRS minimum leaves the IRAs every year; "
            "what isn't spent goes to the brokerage.",
            f"from {facts['rmd_age']:g}", kind="rule")
    if facts["has_ira_a"] and facts["open_all_iras"]:
        later = facts["ira_a_opens_later"]
        when = "now" if facts["past_59_5"] else f"from 59½, in {_fmt_month(facts['age_59_5'])}"
        if later:
            add("ira_access", "Which IRA money can be spent",
                f"Every IRA can pay the bills {when}, except the 72(t) account: it joins in "
                f"{_fmt_month(later)}, five years after its first payment. An extra withdrawal "
                "before then would bring back the 10% penalty on every 72(t) payment so far.",
                f"72(t) account from {_fmt_month(later)}")
        else:
            add("ira_access", "Which IRA money can be spent",
                f"Every IRA can pay the bills {when}, the 72(t) account included.",
                "every IRA now" if facts["past_59_5"] else "every IRA from 59½")
    elif facts["has_ira_a"]:
        when = "Now" if facts["past_59_5"] else f"After 59½, in {_fmt_month(facts['age_59_5'])},"
        add("ira_access", "Which IRA money can be spent",
            f"{when} only the IRA not set aside for 72(t) is drawn. The 72(t) account pays only "
            "its 72(t) payments" + (f" and required withdrawals from {facts['rmd_age']:g}."
                                   if facts["enforce_rmd"] else "."),
            "one IRA only", kind="rule")
    if facts["taxes_on"]:
        named = state_name(facts["tax_state"])
        flat = facts["tax_flat_state"]
        where = f"federal and {named}" if named else f"federal and {flat:g}% state" if flat else "federal only"
        filing = "for a couple filing together" if facts["tax_status"] == JOINT else "for one person filing alone"
        detail = (f"Each year's IRA withdrawals, Social Security, brokerage profit and interest are taxed at "
                  f"2026 rates, {filing}. The bill is paid the next April, out of the same money.")
        if facts["has_rrsp"] and facts["withheld"]:
            detail += (f" The RRIF is taxed on the full amount, with credit for the "
                       f"{_fmt_pct(facts['withheld'])} already withheld.")
        detail += " Not taxed here: rent and planned events. A home sale's own tax comes off its proceeds."
        add("withdrawal_taxes", "Taxes on withdrawals", detail, where)
    else:
        add("withdrawal_taxes", "Taxes on withdrawals",
            "IRA, 72(t) and RRIF withdrawals are spent in full. Real results will be lower.",
            "not counted", kind="limit")
    add("work_income", "Paychecks and new savings",
        "Not in this projection yet. Add work income as an income source of type Other, "
        "with start and end dates, and it will count.",
        "not counted", kind="limit")
    return out


class ScenarioNotFoundError(LookupError):
    """An explicit scenario_id matched no saved scenario (the API answers 404)."""


class FireProjectionsEngine:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_or_create_config(self) -> FireConfig:
        """Get the FIRE config (single-row), creating a default if none exists.

        Returns the BASE config — used by API routes for config CRUD.
        For projections, use get_effective_config() which merges active scenario.
        """
        result = await self.db.execute(select(FireConfig).limit(1))
        config = result.scalar_one_or_none()
        if config is None:
            config = FireConfig()
            self.db.add(config)
            await self.db.flush()
        return config

    async def get_effective_config(
        self, scenario_id: uuid_mod.UUID | None = None, base_only: bool = False,
    ) -> FireConfig:
        """Get FIRE config merged with the active scenario (or a specific one).

        If scenario_id is provided, use that scenario — and raise
        ScenarioNotFoundError when it doesn't exist, rather than quietly answering
        with the base plan under the scenario's name.
        Otherwise, check for an active scenario — unless base_only, which answers
        with the base plan whatever is active (the Retirement page's comparison).
        If no scenario, returns a copy of the base config.

        Always returns a DETACHED copy — safe to read or tweak, never written back.
        (The no-scenario path used to return the live session row, so a caller's
        tweak would leak into every later read in the session and into any commit.)
        """
        config = await self.get_or_create_config()

        # Find the scenario to apply
        scenario = None
        if scenario_id is not None:
            result = await self.db.execute(
                select(FireScenario).where(FireScenario.id == scenario_id)
            )
            scenario = result.scalar_one_or_none()
            if scenario is None:
                raise ScenarioNotFoundError(f"Scenario {scenario_id} not found")
        elif not base_only:
            result = await self.db.execute(
                select(FireScenario).where(FireScenario.is_active == True).limit(1)
            )
            scenario = result.scalar_one_or_none()

        return self._apply_overrides(config, (scenario.overrides if scenario else None) or {})

    @staticmethod
    def _apply_overrides(config: FireConfig, overrides: dict) -> FireConfig:
        """Create a detached copy of config with scenario overrides applied.

        Top-level keys override fire_config columns directly.
        The "custom_assumptions" key is deep-merged (scenario subkeys override
        or add to base subkeys; base subkeys not in scenario are preserved).

        Does NOT modify the original config object.

        Read-time tolerant: stored overrides can bypass API validation (psql, seed
        scripts, history restore), so a bad entry is skipped with a warning instead
        of crashing every projection while the scenario is active. A top-level key
        must be a fire_config column; an ISO date string for a date column is
        parsed (JSON has no date type, and a raw string broke date arithmetic).
        """
        merged = FireConfig()
        columns = FireConfig.__table__.columns
        # Copy all column values from original
        for col in columns:
            setattr(merged, col.name, getattr(config, col.name))

        # Apply top-level column overrides
        for key, value in overrides.items():
            if key == "custom_assumptions":
                continue  # handled separately below
            col = columns.get(key)
            if col is None or key in SCENARIO_LOCKED_COLUMNS:
                logger.warning("Scenario override %r is not a fire_config setting; ignored", key)
                continue
            if isinstance(value, str) and isinstance(col.type, Date):
                try:
                    value = date.fromisoformat(value[:10])
                except ValueError:
                    logger.warning("Scenario override %s=%r is not a date; ignored", key, value)
                    continue
            setattr(merged, key, value)

        # Deep-merge custom_assumptions
        base_ca = deepcopy(config.custom_assumptions or {})
        override_ca = overrides.get("custom_assumptions")
        if override_ca is not None and not isinstance(override_ca, dict):
            logger.warning("Scenario custom_assumptions must be an object, got %r; ignored", override_ca)
            override_ca = None
        for subkey, subval in (override_ca or {}).items():
            if isinstance(subval, dict) and isinstance(base_ca.get(subkey), dict):
                base_ca[subkey] = {**base_ca[subkey], **subval}
            else:
                base_ca[subkey] = subval
        merged.custom_assumptions = base_ca

        return merged

    async def _compute_net_worth_breakdown(self) -> NetWorthBreakdown:
        """Partition account balances by fire_role into wealth categories."""
        result = await self.db.execute(
            select(Account).where(Account.include_in_net_worth == True)
        )
        accounts = result.scalars().all()

        liquid = 0
        retirement = 0
        re_equity = 0
        illiquid = 0
        other = 0

        for acct in accounts:
            bal = acct.current_balance if acct.is_asset else -acct.current_balance
            role = (acct.fire_role or "").lower().strip()

            if role in LIQUID_ROLES:
                liquid += bal
            elif role in RETIREMENT_ROLES:
                retirement += bal
            elif role in RE_ASSET_ROLES or role in RE_LIABILITY_ROLES:
                re_equity += bal
            elif role in ILLIQUID_ROLES:
                illiquid += bal
            elif role == "system":
                continue  # exclude system accounts (e.g., Net Worth History)
            else:
                other += bal

        return NetWorthBreakdown(
            liquid=_cents_to_dollars(liquid),
            retirement=_cents_to_dollars(retirement),
            real_estate_equity=_cents_to_dollars(re_equity),
            illiquid_private=_cents_to_dollars(illiquid),
            other=_cents_to_dollars(other),
        )

    async def compute_fire_number(self) -> FireNumberResponse:
        """What has to be invested to pay for the plan's recurring life: the
        present value of every year's shortfall, from retirement (or from today,
        once retired) to life expectancy.

        Each month's shortfall is the plan's own recurring flows, the ones
        project_wealth_pools runs:
        - the budget, with each property as the plan treats it — a home carried on
          top of the budget until it sells, a home inside the budget until it
          sells, its rent after (plan_property_lines) — times the spending phase
          (go-go / slow-go / no-go);
        - health insurance until Medicare (not phased);
        - less continuing income sources (rentals at the plan's occupancy, and a
          sold rental's income gone), Social Security and pension from their
          ages, and recurring cashflow events (probability-weighted).
        One-time money is NOT subtracted: sale proceeds, payouts and vests are
        assets (or not yet anyone's), not income. Target legacy is a terminal value.

        Years are discounted at the geometric real return (volatility-adjusted)
        to match Monte Carlo medians: geo_return ≈ arithmetic_return - σ²/2.

        Until Nov 2026 this was target spending minus undated income and Social
        Security, nothing else: a plan with health insurance, a home carried on
        top of the budget and a planned sale read at a third of its real need.
        """
        from app.engines.monte_carlo import DEFAULT_RETURN_STD

        config = await self.get_effective_config()
        nw_engine = NetWorthEngine(self.db)
        nw = await nw_engine.calculate_current()

        annual_spending_cents = await self._get_annual_spending(config)
        income_sources = await self._get_income_sources()
        today = date.today()
        ca = config.custom_assumptions or {}

        # Real return rate with volatility drag (geometric mean)
        arithmetic_real = (config.expected_annual_return - config.expected_inflation_rate) / 100.0
        volatility_drag = (DEFAULT_RETURN_STD ** 2) / 2
        real_return = arithmetic_real - volatility_drag

        # Time axis. Not yet retired: the years from the retirement age on (the pot
        # needed AT retirement). Already retired: the years still ahead, from today —
        # counting from a retirement age already passed added years already lived.
        retirement_age = config.target_retirement_age or 55
        retirement_date = self._get_retirement_date(config)
        current_age = self._compute_age(config, today) if config.date_of_birth else None
        if retirement_date and retirement_date > today:
            start_age: float = retirement_age
            start_month = (retirement_date.year - today.year) * 12 + (retirement_date.month - today.month)
        else:
            start_age = max(float(retirement_age), current_age) if current_age else retirement_age
            start_month = 0
        years_in_retirement = config.life_expectancy - start_age

        if years_in_retirement <= 0 or real_return <= 0:
            fire_number_cents = int(annual_spending_cents * max(1, years_in_retirement))
        else:
            ss_start_age = config.social_security_start_age if config.social_security_monthly else None
            ss_monthly = config.social_security_monthly or 0
            pension_start_age = config.pension_start_age if config.pension_monthly else None
            pension_monthly = config.pension_monthly or 0
            health_monthly = config.healthcare_monthly_cost or 0
            medicare_age = config.medicare_start_age or 65

            # Continuing income from sources (rental, dividends, work started in
            # retirement). Only count sources WITHOUT an end_date — they persist
            # through retirement. Sources with end_date (severance, unemployment,
            # temp rental) are temporary; working-years pay stops at retirement.
            # Rentals count at the plan's occupancy, like the pool engine.
            occupancy = ca.get("rental_occupancy_rate", 1.0)
            occupancy_match = ca.get("occupancy_source_match", []) or []

            def _annual(src: IncomeSource) -> float:
                haircut = (
                    src.income_type.value == "rental" and occupancy < 1.0
                    and (not occupancy_match
                         or any(t.lower() in (src.name or "").lower() for t in occupancy_match))
                )
                return src.annual_amount * (occupancy if haircut else 1.0)

            continuing_monthly = sum(
                _annual(s) for s in income_sources
                if s.end_date is None and not stops_at_retirement(s, retirement_date)
            ) / 12.0

            property_sales = [x for x in (ca.get("property_sales") or []) if isinstance(x, dict)]

            # Recurring cashflow events (a payment that ends, a stream that starts),
            # by calendar month. One-offs stay out: see the docstring.
            full_years = int(years_in_retirement)
            tail = years_in_retirement - full_years
            total_years = full_years + (1 if tail > 1e-9 else 0)
            events = [cf for cf in await self._get_cashflow_events() if cf.is_recurring]
            by_month, _ = build_cashflow_schedule(events, today, start_month + 12 * total_years)
            event_net = {i: sum(amount for _label, amount in flows) for i, flows in by_month.items()}

            monthly_budget_cents = annual_spending_cents / 12.0
            fire_number_cents = 0
            for yr in range(total_years):
                net_cents = 0.0
                for k in range(12):
                    age = start_age + yr + k / 12.0
                    m = start_month + 12 * yr + k
                    prop_spend, prop_income = plan_property_lines(property_sales, m, today, occupancy)

                    spending = (monthly_budget_cents + prop_spend * 100) * _spending_multiplier(age)
                    if health_monthly and age < medicare_age:
                        spending += health_monthly

                    income = continuing_monthly + prop_income * 100
                    if ss_start_age and age >= ss_start_age:
                        income += ss_monthly
                    if pension_start_age and age >= pension_start_age:
                        income += pension_monthly
                    income += event_net.get(m, 0.0) * 100  # signed: an expense event adds to the need

                    net_cents += spending - income

                # A year in surplus funds nothing else: floor at zero, as before.
                weight = 1.0 if yr < full_years else tail
                net_withdrawal = max(0.0, net_cents) * weight

                # Discount to the start (geometric real return)
                fire_number_cents += int(net_withdrawal / ((1 + real_return) ** yr))

            # PV of target legacy
            legacy_cents = config.target_legacy or 0
            if legacy_cents > 0:
                fire_number_cents += int(legacy_cents / ((1 + real_return) ** years_in_retirement))

        current_nw_cents = _dollars_to_cents(nw.net_worth)
        gap_cents = fire_number_cents - current_nw_cents
        progress = (current_nw_cents / fire_number_cents * 100) if fire_number_cents > 0 else 100.0

        # Compute accessible net worth (liquid + retirement only)
        breakdown = await self._compute_net_worth_breakdown()
        accessible = breakdown.liquid + breakdown.retirement
        accessible_gap = _cents_to_dollars(fire_number_cents) - accessible
        accessible_progress = (accessible / _cents_to_dollars(fire_number_cents) * 100) if fire_number_cents > 0 else 100.0

        return FireNumberResponse(
            fire_number=_cents_to_dollars(fire_number_cents),
            annual_spending=_cents_to_dollars(annual_spending_cents),
            safe_withdrawal_rate=config.safe_withdrawal_rate,
            current_net_worth=nw.net_worth,
            gap=_cents_to_dollars(gap_cents),
            progress_pct=round(progress, 1),
            accessible_net_worth=round(accessible, 2),
            accessible_progress_pct=round(accessible_progress, 1),
            net_worth_breakdown=breakdown,
            discount_rate_pct=round(real_return * 100, 2),
            horizon_age=config.life_expectancy,
            from_age=round(float(start_age), 1),
        )

    async def _get_annual_spending(self, config: FireConfig) -> int:
        """Get annual spending: from config override or trailing 12-month actual."""
        if config.target_annual_spending:
            return config.target_annual_spending

        spending_engine = SpendingEngine(self.db)
        savings_data = await spending_engine.get_savings_rate(months=12)

        if not savings_data.points:
            return 0

        total_spending_dollars = sum(p.spending for p in savings_data.points)
        months_count = len(savings_data.points)
        if months_count < 12:
            total_spending_dollars = total_spending_dollars / months_count * 12

        return _dollars_to_cents(total_spending_dollars)

    async def _get_annual_income(self) -> int:
        """Get annual income from trailing 12-month transaction data."""
        spending_engine = SpendingEngine(self.db)
        savings_data = await spending_engine.get_savings_rate(months=12)

        if not savings_data.points:
            return 0

        total_income_dollars = sum(p.income for p in savings_data.points)
        months_count = len(savings_data.points)
        if months_count < 12:
            total_income_dollars = total_income_dollars / months_count * 12

        return _dollars_to_cents(total_income_dollars)

    async def _get_income_sources(self) -> list[IncomeSource]:
        """Get all active income sources."""
        result = await self.db.execute(
            select(IncomeSource).where(IncomeSource.is_active == True)
        )
        return list(result.scalars().all())

    async def _get_cashflow_events(self) -> list[CashflowEvent]:
        """Planned + confirmed cashflow events — the declared plan's dated flows."""
        result = await self.db.execute(
            select(CashflowEvent).where(
                CashflowEvent.status.in_(["planned", "confirmed"]),
            )
        )
        events = list(result.scalars().all())
        await attach_live_event_amounts(self.db, events)
        return events

    def _single_pool_event_skip(self, config: FireConfig) -> Callable[[CashflowEvent], bool]:
        """Skip predicate for engines that model ONE undifferentiated net worth
        (project_lifetime, Monte Carlo). Their starting balance already holds
        every asset at book value, so a CONVERSION event — a property sale's
        proceeds, a private-investment vest — must not be added on top (that
        would count the asset twice). project_wealth_pools partitions those
        assets out and handles the conversion itself; single-pool models drop
        the event and keep the book value. Only INCOME events are conversions —
        an expense carrying the same label (a special assessment on the property
        being sold) is real money out and stays. Matchers: projection.sell_event_label_match,
        projection.illiquid_vest_event_match, property_sales[].suppress_cashflow_match.
        """
        ca = config.custom_assumptions or {}
        proj_cfg = ca.get("projection", {}) or {}
        tokens: list[str] = []
        sell_match = proj_cfg.get("sell_event_label_match")
        if sell_match:
            tokens.append(sell_match)
        tokens.extend(t for t in (proj_cfg.get("illiquid_vest_event_match", ["vest"]) or []) if t)
        for sale in ca.get("property_sales", []) or []:
            t = (sale.get("suppress_cashflow_match")
                 if isinstance(sale, dict) and not is_held(sale) else None)
            if t:
                tokens.append(t)
        lowered = [t.lower() for t in tokens]
        return lambda cf: cf.event_type == "income" and any(t in cf.name.lower() for t in lowered)

    @staticmethod
    def _recurring_events_active_now(
        events: list[CashflowEvent], today: date,
    ) -> list[tuple[CashflowEvent, float]]:
        """Recurring events whose window covers this calendar month, with their
        MONTHLY-EQUIVALENT signed dollars (quarterly ÷ 3, annual ÷ 12,
        probability-weighted). Used by the "now" snapshots (bridge status,
        readiness) — the forward engines use build_cashflow_schedule()."""
        out: list[tuple[CashflowEvent, float]] = []
        for cf in events:
            if not cf.is_recurring:
                continue
            start_offset = (cf.date.year - today.year) * 12 + (cf.date.month - today.month)
            if start_offset > 0:
                continue
            if cf.end_date:
                end_offset = (cf.end_date.year - today.year) * 12 + (cf.end_date.month - today.month)
                if end_offset < 0:
                    continue
            step = _RECURRENCE_STEP_MONTHS.get(cf.recurrence or "monthly", 1)
            sign = 1.0 if cf.event_type == "income" else -1.0
            prob = cf.probability if cf.probability is not None else 1.0
            out.append((cf, event_amount_cents(cf) / 100.0 * sign * prob / step))
        return out

    def _compute_age(self, config: FireConfig, target_date: date) -> float:
        """Compute age at a given date."""
        if not config.date_of_birth:
            return 0
        delta = target_date - config.date_of_birth
        return delta.days / 365.25

    def _get_retirement_date(self, config: FireConfig) -> date | None:
        """Compute the target retirement date from config."""
        if config.target_retirement_date:
            return config.target_retirement_date
        if config.target_retirement_age and config.date_of_birth:
            return config.date_of_birth + relativedelta(years=config.target_retirement_age)
        return None

    def _income_at_month(
        self,
        sources: list[IncomeSource],
        current_date: date,
        retirement_date: date | None,
        years_from_start: float,
        inflation_pct: float = 0.0,
    ) -> int:
        """Compute monthly REAL income from sources at a given date (in cents)."""
        total = 0
        for src in sources:
            # Check if source is active at this date
            if src.start_date and current_date < src.start_date:
                continue
            if src.end_date and current_date > src.end_date:
                continue

            # Working-years pay (undated earned income that started before
            # retirement) ends at retirement; earned income that starts after it runs.
            if (retirement_date and current_date >= retirement_date
                    and stops_at_retirement(src, retirement_date)):
                continue

            monthly = src.annual_amount / 12

            # growth_rate is a NOMINAL raise — deflate to real before compounding
            if src.growth_rate and years_from_start > 0:
                real_growth = (1 + src.growth_rate / 100) / (1 + inflation_pct / 100) - 1
                monthly = monthly * ((1 + real_growth) ** years_from_start)

            total += int(monthly)
        return total

    async def project_lifetime(
        self,
        scenario: str = "moderate",
        overrides: ScenarioInput | None = None,
    ) -> LifetimeProjectionResponse:
        """Full lifecycle projection: accumulation → retirement → end of life.

        REAL-TERMS (today's dollars): the portfolio compounds at the real
        return derived from the scenario's nominal return and inflation
        ((1+r)/(1+i) − 1); spending stays flat (constant purchasing power,
        plus the retirement phase step-down); SS/pension stay flat (COLA
        offsets inflation). Scenario adjusters shift the NOMINAL inputs
        before deflation, so "conservative" (return −2, inflation +1) still
        squeezes the real return from both sides.
        """
        config = await self.get_effective_config()
        nw_engine = NetWorthEngine(self.db)
        nw = await nw_engine.calculate_current()
        current_nw_cents = _dollars_to_cents(nw.net_worth)

        annual_spending_cents = await self._get_annual_spending(config)
        annual_income_cents = await self._get_annual_income()
        income_sources = await self._get_income_sources()
        cashflow_events = await self._get_cashflow_events()

        # Scenario adjustments
        return_adj = 0.0
        inflation_adj = 0.0
        if scenario == "conservative":
            return_adj = -2.0
            inflation_adj = 1.0
        elif scenario == "optimistic":
            return_adj = 2.0
            inflation_adj = -0.5

        # Override adjustments
        spending_adj_cents = 0
        income_adj_cents = 0
        swr = config.safe_withdrawal_rate
        retirement_age = config.target_retirement_age
        life_exp = config.life_expectancy
        annual_return = config.expected_annual_return + return_adj
        inflation = config.expected_inflation_rate + inflation_adj

        if overrides:
            if overrides.spending_change:
                spending_adj_cents = overrides.spending_change
            if overrides.income_change:
                income_adj_cents = overrides.income_change
            if overrides.return_rate_override is not None:
                annual_return = overrides.return_rate_override + return_adj
            if overrides.retirement_age_override is not None:
                retirement_age = overrides.retirement_age_override
            if overrides.life_expectancy_override is not None:
                life_exp = overrides.life_expectancy_override
            if overrides.swr_override is not None:
                swr = overrides.swr_override
            if overrides.savings_rate_change and annual_income_cents > 0:
                # Convert savings rate change to spending change
                spending_adj_cents = -int(annual_income_cents * overrides.savings_rate_change / 100)

        retirement_date = self._get_retirement_date(config)
        if retirement_age and config.date_of_birth and not config.target_retirement_date:
            retirement_date = config.date_of_birth + relativedelta(years=retirement_age)

        today = date.today()
        # Deflate the (scenario-adjusted) nominal return to REAL, then to monthly
        real_return = (1 + annual_return / 100) / (1 + inflation / 100) - 1
        monthly_return = (1 + real_return) ** (1 / 12) - 1

        # Determine end date from life expectancy
        if config.date_of_birth:
            end_date = config.date_of_birth + relativedelta(years=life_exp)
        else:
            end_date = today + relativedelta(years=40)

        # Cashflow events are part of the declared plan (fire-master#17). Skip
        # conversion events (property sale proceeds, vests): this single-pool
        # model already carries those assets in net worth at book value.
        total_months = (end_date.year - today.year) * 12 + (end_date.month - today.month) + 1
        cf_by_month, _ = build_cashflow_schedule(
            cashflow_events, today, total_months, skip=self._single_pool_event_skip(config),
        )
        has_income_events = any(
            amt > 0 for entries in cf_by_month.values() for _, amt in entries
        )

        # Income comes from the DECLARED plan (income sources + cashflow events)
        # whenever one exists. The trailing-12-month transaction income is a
        # fallback for a blank-slate config only — held flat to retirement it
        # overstates any plan whose income steps down first (fire-master#17).
        use_sources = len(income_sources) > 0 or has_income_events

        net_worth = current_nw_cents
        monthly_spending_base = (annual_spending_cents + spending_adj_cents) / 12

        # The plan's homes, by the pool engine's own rules (plan_property_lines): a home
        # carried on top of the budget costs until it sells, then rent. Until Dec 2026
        # this projection ran on the bare budget.
        ca = config.custom_assumptions or {}
        property_sales = [x for x in (ca.get("property_sales") or []) if isinstance(x, dict)]
        occupancy = ca.get("rental_occupancy_rate", 1.0)

        # Apply one-time events
        if overrides and overrides.one_time_windfall:
            net_worth += overrides.one_time_windfall
        if overrides and overrides.one_time_expense:
            net_worth -= overrides.one_time_expense

        points: list[ProjectionPoint] = []
        lowest_nw = net_worth
        nw_at_retirement = net_worth
        retirement_found = retirement_date
        current = today

        month_idx = 0
        while current <= end_date:
            years_elapsed = month_idx / 12.0
            age = self._compute_age(config, current)
            is_retired = retirement_date and current >= retirement_date
            phase = "retirement" if is_retired else "accumulation"

            # Monthly spending: flat real (constant purchasing power) with
            # the retirement phase step-down
            prop_spend, prop_income = plan_property_lines(property_sales, month_idx, today, occupancy)
            monthly_spending = monthly_spending_base + prop_spend * 100
            if is_retired:
                monthly_spending *= _spending_multiplier(age)

            # Healthcare adjustment
            if config.healthcare_monthly_cost and not is_retired:
                pass  # healthcare costs already in spending
            elif config.healthcare_monthly_cost and is_retired:
                if config.date_of_birth:
                    age_now = self._compute_age(config, current)
                    if age_now < config.medicare_start_age:
                        monthly_spending += config.healthcare_monthly_cost

            # Monthly income (flat real throughout)
            if is_retired:
                # Post-retirement: only SS, pension, rental, dividends
                if use_sources:
                    monthly_income = self._income_at_month(
                        income_sources, current, retirement_date, years_elapsed, inflation
                    )
                else:
                    monthly_income = 0

                # Social Security — flat real (COLA offsets inflation)
                if config.social_security_monthly and config.date_of_birth:
                    ss_start = config.date_of_birth + relativedelta(
                        years=config.social_security_start_age
                    )
                    if current >= ss_start:
                        monthly_income += int(config.social_security_monthly)

                # Pension — flat real (COLA offsets inflation)
                if config.pension_monthly and config.pension_start_age and config.date_of_birth:
                    pension_start = config.date_of_birth + relativedelta(
                        years=config.pension_start_age
                    )
                    if current >= pension_start:
                        monthly_income += int(config.pension_monthly)
            else:
                # Pre-retirement: full income, flat real. The what-if income
                # change applies to whichever income model is in force.
                if use_sources:
                    monthly_income = self._income_at_month(
                        income_sources, current, retirement_date, years_elapsed, inflation
                    ) + income_adj_cents / 12
                else:
                    monthly_income = (annual_income_cents + income_adj_cents) / 12
            if use_sources:  # a sold rental's source has no end date of its own
                monthly_income += prop_income * 100

            # Cashflow events (dollars, signed, probability-weighted) → cents.
            # Income events add to income, expense events to spending, so the
            # chart's income/spending series show them.
            for _label, amount in cf_by_month.get(month_idx, ()):
                cents = int(round(amount * 100))
                if cents >= 0:
                    monthly_income += cents
                else:
                    monthly_spending += -cents

            # Net savings (pre-retirement) or withdrawal (post-retirement)
            monthly_savings = monthly_income - monthly_spending

            # Investment returns on portfolio
            investment_return = net_worth * monthly_return

            net_worth = net_worth + monthly_savings + investment_return

            if net_worth < lowest_nw:
                lowest_nw = net_worth

            # Record retirement net worth
            if retirement_date and current == retirement_date:
                nw_at_retirement = net_worth

            # Record point (yearly granularity for chart efficiency)
            if month_idx % 12 == 0 or current == retirement_date:
                points.append(ProjectionPoint(
                    date=current.isoformat(),
                    age=round(age, 1),
                    net_worth=round(_cents_to_dollars(net_worth), 2),
                    income=round(_cents_to_dollars(monthly_income * 12), 2),
                    spending=round(_cents_to_dollars(monthly_spending * 12), 2),
                    savings=round(_cents_to_dollars(monthly_savings * 12), 2),
                    phase=phase,
                ))

            current += relativedelta(months=1)
            month_idx += 1

        money_lasts = net_worth > 0

        return LifetimeProjectionResponse(
            points=points,
            scenario=scenario,
            retirement_date=retirement_date.isoformat() if retirement_date else None,
            retirement_age=self._compute_age(config, retirement_date) if retirement_date and config.date_of_birth else None,
            net_worth_at_retirement=round(_cents_to_dollars(nw_at_retirement), 2),
            net_worth_at_end=round(_cents_to_dollars(net_worth), 2),
            lowest_net_worth=round(_cents_to_dollars(lowest_nw), 2),
            money_lasts=money_lasts,
        )

    async def project_timeline(self) -> RetirementTimelineResponse:
        """Run 3 scenarios and return the full timeline."""
        conservative = await self.project_lifetime("conservative")
        moderate = await self.project_lifetime("moderate")
        optimistic = await self.project_lifetime("optimistic")

        # Compute months remaining from moderate scenario
        months_remaining = None
        if moderate.retirement_date:
            ret_date = date.fromisoformat(moderate.retirement_date)
            delta = ret_date - date.today()
            months_remaining = max(0, int(delta.days / 30.44))

        on_track = moderate.money_lasts and (months_remaining is not None)

        return RetirementTimelineResponse(
            conservative=conservative,
            moderate=moderate,
            optimistic=optimistic,
            projected_retirement_date=moderate.retirement_date,
            months_remaining=months_remaining,
            on_track=on_track,
        )

    async def run_scenario(self, scenario_input: ScenarioInput) -> ScenarioComparison:
        """Run a what-if scenario and compare against base case."""
        base = await self.project_lifetime("moderate")
        scenario = await self.project_lifetime("moderate", overrides=scenario_input)

        # Compute deltas
        ret_delta_days = None
        if base.retirement_date and scenario.retirement_date:
            base_ret = date.fromisoformat(base.retirement_date)
            scen_ret = date.fromisoformat(scenario.retirement_date)
            ret_delta_days = (scen_ret - base_ret).days

        nw_ret_delta = scenario.net_worth_at_retirement - base.net_worth_at_retirement
        nw_end_delta = scenario.net_worth_at_end - base.net_worth_at_end

        if base.money_lasts == scenario.money_lasts:
            money_change = "unchanged"
        elif scenario.money_lasts:
            money_change = "now_lasts"
        else:
            money_change = "no_longer_lasts"

        return ScenarioComparison(
            base=base,
            scenario=scenario,
            retirement_date_delta_days=ret_delta_days,
            net_worth_at_retirement_delta=round(nw_ret_delta, 2),
            net_worth_at_end_delta=round(nw_end_delta, 2),
            money_lasts_change=money_change,
        )

    async def compute_readiness(self) -> ReadinessResponse:
        """Compute FIRE readiness score (0-100)."""
        fire_num = await self.compute_fire_number()
        config = await self.get_effective_config()

        # Savings progress (40%)
        savings_progress = min(100, fire_num.progress_pct) * 0.4

        # Savings rate (20%)
        spending_engine = SpendingEngine(self.db)
        savings_data = await spending_engine.get_savings_rate(months=6)
        savings_rate_score = savings_rate_component(savings_data.average_rate) * 0.2

        # Income stability (15%) — share of the DECLARED plan that is stable.
        # Income sources by type, plus recurring income cashflow events active
        # now (a monthly event is by construction a stable stream; fire-master#17
        # — an event-based plan used to score 0). Nothing declared → neutral 50.
        sources = await self._get_income_sources()
        cashflow_events = await self._get_cashflow_events()
        stable_types = {"salary", "rental", "pension", "social_security"}
        stable_income = sum(s.annual_amount for s in sources if s.income_type.value in stable_types)
        total_income = sum(s.annual_amount for s in sources)
        for _cf, amt in self._recurring_events_active_now(cashflow_events, date.today()):
            if amt > 0:
                annual_cents = amt * 12 * 100
                stable_income += annual_cents
                total_income += annual_cents
        income_stability = (stable_income / total_income * 100 if total_income > 0 else 50) * 0.15

        # Expense stability (10%) — low variance in monthly spending
        if len(savings_data.points) >= 3:
            spending_values = [p.spending for p in savings_data.points if p.spending > 0]
            if spending_values:
                avg = sum(spending_values) / len(spending_values)
                variance = sum((v - avg) ** 2 for v in spending_values) / len(spending_values)
                cv = (variance ** 0.5) / avg if avg > 0 else 1
                expense_stability = max(0, min(100, (1 - cv) * 100)) * 0.1
            else:
                expense_stability = 50 * 0.1
        else:
            expense_stability = 50 * 0.1

        # Healthcare plan (5%)
        healthcare_score = (100 if config.healthcare_monthly_cost else 0) * 0.05

        # Emergency fund (5%) — check for accounts tagged as emergency fund
        result = await self.db.execute(
            select(Account).where(
                Account.fire_role.ilike("%emergency%"),
                Account.include_in_net_worth == True,
            )
        )
        emergency_accounts = result.scalars().all()
        emergency_score = (100 if emergency_accounts else 0) * 0.05

        # Goal progress (5%)
        goal_result = await self.db.execute(
            select(Goal).where(Goal.status == "active")
        )
        goals = goal_result.scalars().all()
        if goals:
            avg_progress = sum((g.progress_pct or 0) for g in goals) / len(goals)
            goal_score = min(100, avg_progress) * 0.05
        else:
            goal_score = 50 * 0.05  # neutral if no goals set

        total = (
            savings_progress + savings_rate_score + income_stability +
            expense_stability + healthcare_score + emergency_score + goal_score
        )

        return ReadinessResponse(
            score=round(total, 1),
            breakdown=ReadinessBreakdown(
                savings_progress=round(savings_progress / 0.4, 1),
                savings_rate=round(savings_rate_score / 0.2, 1),
                income_stability=round(income_stability / 0.15, 1),
                expense_stability=round(expense_stability / 0.1, 1),
                healthcare_plan=round(healthcare_score / 0.05, 1),
                emergency_fund=round(emergency_score / 0.05, 1),
                goal_progress=round(goal_score / 0.05, 1),
            ),
            fire_number=fire_num.fire_number,
            current_net_worth=fire_num.current_net_worth,
            progress_pct=fire_num.progress_pct,
        )

    async def compute_milestones(self) -> MilestonesResponse:
        """Compute age-gated financial milestones timeline."""
        config = await self.get_effective_config()
        if not config.date_of_birth:
            return MilestonesResponse(
                milestones=[], current_age=0, bridge_end_age=59.5, bridge_months_remaining=0,
            )

        today = date.today()
        current_age = self._compute_age(config, today)
        dob = config.date_of_birth

        # Get retirement account balances for financial impact labels
        breakdown = await self._compute_net_worth_breakdown()

        # SS amounts from config. Engine-wide semantic: social_security_monthly is the
        # benefit AT social_security_start_age (that's how both projection engines apply
        # it), NOT the FRA-67 amount. Back into the implied full benefit via approximate
        # SSA claiming factors, then derive both milestone figures from that — assuming
        # the configured amount was the full benefit double-reduced it for anyone who
        # entered their age-62 figure (field-reported the day after launch).
        _SSA_FACTORS = {62: 0.70, 63: 0.75, 64: 0.80, 65: 0.867, 66: 0.933, 67: 1.0,
                        68: 1.08, 69: 1.16, 70: 1.24}
        ss_monthly = config.social_security_monthly or 0
        ss_start_age = min(max(int(config.social_security_start_age or 67), 62), 70)
        ss_at_start = _cents_to_dollars(ss_monthly) if ss_monthly else 0
        ss_full = round(ss_at_start / _SSA_FACTORS[ss_start_age]) if ss_at_start else 0
        ss_early = round(ss_full * 0.70)
        healthcare_monthly = _cents_to_dollars(config.healthcare_monthly_cost or 0)

        def _milestone_date(age: float) -> date:
            years = int(age)
            months = int((age - years) * 12)
            return dob + relativedelta(years=years, months=months)

        def _status(age: float) -> str:
            if current_age >= age:
                return "past"
            if age - current_age <= 3:
                return "upcoming"
            return "distant"

        milestones = [
            Milestone(
                age=59.5,
                date=_milestone_date(59.5).isoformat(),
                label="Penalty-Free Access",
                description="IRA and 401(k) withdrawals without 10% early penalty",
                financial_impact=f"{fmtCompact(breakdown.retirement)} accessible",
                status=_status(59.5),
            ),
            Milestone(
                age=62,
                date=_milestone_date(62).isoformat(),
                label="Early Social Security",
                description="Reduced SS benefit (~70% of full). Permanent reduction if claimed.",
                financial_impact=f"${ss_early:,.0f}/mo" if ss_early else "Configure SS in FIRE settings",
                status=_status(62),
            ),
            Milestone(
                age=65,
                date=_milestone_date(65).isoformat(),
                label="Medicare",
                description="Federal health insurance. Eliminates private premium.",
                financial_impact=f"Saves ${healthcare_monthly:,.0f}/mo" if healthcare_monthly else "Healthcare cost TBD",
                status=_status(65),
            ),
            Milestone(
                age=67,
                date=_milestone_date(67).isoformat(),
                label="Full Social Security",
                description="Full retirement age benefit. No reduction for claiming.",
                financial_impact=f"${ss_full:,.0f}/mo" if ss_full else "Configure SS in FIRE settings",
                status=_status(67),
            ),
        ]

        # Bridge months remaining (until 59.5)
        bridge_end = _milestone_date(59.5)
        if today < bridge_end:
            bridge_months = max(0, int((bridge_end - today).days / 30.44))
        else:
            bridge_months = 0

        return MilestonesResponse(
            milestones=milestones,
            current_age=round(current_age, 1),
            bridge_end_age=59.5,
            bridge_months_remaining=bridge_months,
        )

    async def project_wealth_pools(
        self,
        end_age: int = 82,
        bridge_months: int = 0,
        scenario_id: uuid_mod.UUID | None = None,
        spending_override_cents: int | None = None,
        base_only: bool = False,
        taxes: bool | None = None,
        growth: float | None = None,
    ) -> WealthPoolProjection:
        """Pool-aware wealth projection: cash, IRA-A (SEPP), IRA-B (growth).

        Pulls all assumptions from the DB (FIRE config, income sources, accounts).

        SEPP/IRA split parameters stored in fire_config.custom_assumptions["sepp"].
        If scenario_id is provided, uses that scenario's overrides directly.
        If spending_override_cents is provided, replaces target_annual_spending.
        base_only projects the base plan even while a scenario is active.
        taxes overrides projection.withdrawal_taxes (to show a plan with and without).
        growth replaces every investment's growth with one real rate (paid_until).
        """
        config = (await self.get_effective_config(scenario_id=scenario_id, base_only=True)
                  if base_only else await self.get_effective_config(scenario_id=scenario_id))
        if not config.date_of_birth:
            return WealthPoolProjection(
                points=[], events=[], cash_zero_month=None,
                total_at_end=0, sepp_monthly=0, sepp_depletes_age=None,
                demo_persona=bool((config.custom_assumptions or {}).get("demo_persona")),
            )

        breakdown = await self._compute_net_worth_breakdown()
        sources = await self._get_income_sources()
        if spending_override_cents is not None:
            annual_spending_cents = spending_override_cents
        else:
            annual_spending_cents = await self._get_annual_spending(config)

        today = date.today()
        dob = config.date_of_birth
        current_age = self._compute_age(config, today)

        # Accounts: live retirement balances (opt-in) and the real-estate split below.
        result = await self.db.execute(
            select(Account).where(Account.include_in_net_worth == True)
        )
        nw_accounts = result.scalars().all()

        # SEPP / IRA-split assumptions from custom_assumptions (inactive unless configured)
        # ALL RATES ARE REAL (after inflation) — see projection config block below.
        sepp_cfg = (config.custom_assumptions or {}).get("sepp", {})
        ira_a_start = sepp_cfg.get("ira_a_balance", 0)
        ira_b_start = sepp_cfg.get("ira_b_balance", 0)
        # Opt-in: the IRA total follows the live accounts. IRA-A keeps its typed size
        # (a 72(t) series is computed on a chosen amount); IRA-B is everything else.
        live_iras = live_pool_balance(sepp_cfg, nw_accounts)
        if live_iras is not None:
            ira_a_start = min(float(ira_a_start or 0), live_iras)
            ira_b_start = live_iras - ira_a_start
        sepp_monthly = sepp_cfg.get("sepp_monthly", 0)
        sepp_start_month = resolve_month_offset(sepp_cfg, "start_date", "sepp_start_month", today)
        ira_growth_rate = sepp_cfg.get("ira_growth_rate", 0.06)  # 6% real — investment return assumption (distinct from SEPP's 5% IRS amortization rate)
        if growth is not None:
            ira_growth_rate = growth

        # LEGACY ("miami_sale") — superseded by custom_assumptions["property_sales"];
        # retained for author back-compat; do not use in new configs.
        # Primary-property sale block: inert unless sale_month is set.
        miami_cfg = (config.custom_assumptions or {}).get("miami_sale", {})
        miami_sale_month = miami_cfg.get("sale_month", None)  # month offset; None = no sale
        miami_sale_proceeds_fixed = miami_cfg.get("proceeds", None)  # legacy fixed proceeds (used as fallback only)
        miami_mortgage_balance_at_sale = miami_cfg.get("mortgage_balance_at_sale", None)  # remaining mortgage at sale
        miami_monthly_cost = miami_cfg.get("monthly_cost", 0)  # current all-in monthly cost
        miami_post_sale_rent = miami_cfg.get("post_sale_rent", 0)  # rent after selling
        miami_rental_income_lost = miami_cfg.get("rental_income_lost", 0)  # rental income that ends at sale

        # LEGACY ("park_city") — superseded by property_sales; do not use in new configs.
        # Secondary-property carrying cost (removed from burn when it sells).
        pc_cfg = (config.custom_assumptions or {}).get("park_city", {})
        pc_monthly_cost = pc_cfg.get("monthly_cost", 0)  # mortgage + HOA + insurance + utilities

        # RRSP/RRIF drawdown assumptions from custom_assumptions (inactive unless configured)
        rrsp_cfg = (config.custom_assumptions or {}).get("rrsp", {})
        rrsp_monthly_net = rrsp_cfg.get("monthly_net", 0)  # net monthly draw after withholding
        rrsp_start_month = resolve_month_offset(rrsp_cfg, "start_date", "start_month", today)  # when draws begin
        rrsp_total_available = rrsp_cfg.get("total_available", 0)  # total net amount available
        # Opt-in: the balance follows the live account, less the tax withheld on the
        # way out (total_available is a NET figure, and so is monthly_net).
        live_rrsp = live_pool_balance(rrsp_cfg, nw_accounts)
        if live_rrsp is not None:
            rrsp_total_available = live_rrsp * (1 - float(rrsp_cfg.get("withholding_rate") or 0))
        # Opt-in: real annual growth on what is still inside. Unset = none: until
        # Dec 2026 the balance could only fall, even in the years before the first draw.
        rrsp_rate = float(rrsp_cfg.get("return_rate") or 0)
        rrsp_rate_m = (growth if growth is not None and rrsp_rate else rrsp_rate) / 12

        # LEGACY ("sauvie_sale") — superseded by property_sales; retained for author
        # back-compat; do not use in new configs. Income-property sale whose proceeds
        # pay down the primary mortgage.
        sauvie_cfg = (config.custom_assumptions or {}).get("sauvie_sale", {})
        sauvie_sale_enabled = sauvie_cfg.get("enabled", False)
        sauvie_sale_month = sauvie_cfg.get("sale_month", 0)  # month offset
        sauvie_net_proceeds = sauvie_cfg.get("net_proceeds", 0)
        sauvie_miami_mortgage_paydown = sauvie_cfg.get("miami_mortgage_paydown", 0)
        sauvie_pc_loan_paydown = sauvie_cfg.get("park_city_loan_paydown", 0)
        sauvie_monthly_cost_saved = sauvie_cfg.get("monthly_cost_saved", 0)
        sauvie_monthly_income_lost = sauvie_cfg.get("monthly_income_lost", 0)

        # LEGACY ("str_income") — superseded by property_sales; retained for author
        # back-compat; do not use in new configs. Short-term-rental income overlay.
        str_cfg = (config.custom_assumptions or {}).get("str_income", {})
        str_enabled = str_cfg.get("enabled", False)
        str_miami_monthly = str_cfg.get("miami_monthly_averaged", 0)
        str_pc_monthly = str_cfg.get("park_city_monthly_averaged", 0)
        str_start_month = str_cfg.get("start_month", 0)

        # Debt paydown assumptions from custom_assumptions
        debt_cfg = (config.custom_assumptions or {}).get("debt_paydown", {})
        debt_car_payoff_month = resolve_month_offset(
            debt_cfg, "car_loan_payoff_date", "car_loan_payoff_month", today, default=None)
        debt_car_payment = debt_cfg.get("car_loan_payment", 0)

        # --- Projection assumptions (all configurable via custom_assumptions["projection"]) ---
        # ALL RATES ARE REAL (after inflation, in today's dollars).
        # Spending is flat nominal = constant purchasing power. SS is flat = COLA offsets inflation.
        proj_cfg = (config.custom_assumptions or {}).get("projection", {})
        # Investment & savings rates (real, after inflation)
        surplus_investment_rate = proj_cfg.get("surplus_investment_rate", 0.04)  # 4% real after-tax (balanced portfolio)
        if growth is not None:
            surplus_investment_rate = min(surplus_investment_rate, growth)
        cash_reserve_months = proj_cfg.get("cash_reserve_months", 12)  # emergency fund = N months expenses
        cash_savings_rate_early = proj_cfg.get("cash_savings_rate_early", 0.01)  # 1% real (savings ~4% nominal - 3% inflation)
        cash_savings_rate_late = proj_cfg.get("cash_savings_rate_late", 0.0)  # 0% real (long-term savings ≈ inflation)
        cash_savings_cutover_month = resolve_month_offset(  # month when the rate drops
            proj_cfg, "cash_savings_cutover_date", "cash_savings_cutover_month", today, default=60)
        # Real estate
        re_appreciation_rate = proj_cfg.get("re_appreciation_rate", 0.01)  # 1% real (RE historically tracks inflation + ~1%)
        primary_property_purchase_price = proj_cfg.get("primary_property_purchase_price", 0)  # for dynamic sale calc
        primary_property_agent_fee_pct = proj_cfg.get("primary_property_agent_fee_pct", 0.06)  # 6% agent fees
        primary_property_mortgage_pi = proj_cfg.get("primary_property_mortgage_pi", 0)  # P&I portion of primary-property cost
        primary_property_cost_basis = proj_cfg.get("primary_property_cost_basis", 0)  # cost basis for the LTCG calc
        primary_property_ltcg_rate = proj_cfg.get("primary_property_ltcg_rate", 0.15)  # 15% federal LTCG rate
        # Event-label matchers (configurable; consumed when cashflow events fire)
        sell_event_label_match = proj_cfg.get("sell_event_label_match", None)  # substring marking the secondary-property sale event; None = disabled
        illiquid_vest_event_match = proj_cfg.get("illiquid_vest_event_match", ["vest"])  # substrings that reduce the illiquid pool
        # Social Security — ONE source of truth: config.social_security_monthly is the
        # benefit payable at config.social_security_start_age (same reading as
        # project_lifetime, Monte Carlo, readiness and compute_fire_number). The legacy
        # projection.ss_claim_age / ss_early_reduction keys are ignored (fire-master#20):
        # they re-reduced an amount already entered for its claiming age and let this
        # engine disagree with every other one.
        ss_claim_age = int(config.social_security_start_age or 67)
        # Spending phases (Blanchett 2013)
        spending_phase_slow = proj_cfg.get("spending_phase_slow", 0.85)  # age 70-80 multiplier
        spending_phase_floor = proj_cfg.get("spending_phase_floor", 0.75)  # age 80+ multiplier
        spending_phase_slow_age = proj_cfg.get("spending_phase_slow_age", 70)  # when slow-go starts
        spending_phase_floor_age = proj_cfg.get("spending_phase_floor_age", 80)  # when no-go starts
        # IRA-B draw behavior
        ira_b_draw_threshold_months = proj_cfg.get("ira_b_draw_threshold_months", 12)  # draw when cash < N months of gap
        # Cash cushion (opt-in, Oct 2026). Setting cash_cushion_months switches the
        # waterfall to "keep cash at N months of the REGULAR shortfall, never less
        # than cash_cushion_floor dollars; refill it from required withdrawals, then
        # the brokerage, then IRA-B after 59½, then the Roth". The shortfall leaves
        # cashflow events and one-off lumps out, so a windfall month can't zero the
        # cushion. invest_cash_above_cushion also moves cash above the cushion into
        # the brokerage each month. Unset = the legacy threshold rule above, byte
        # for byte (tests/test_wealth_pools_golden.py).
        _cushion_months = proj_cfg.get("cash_cushion_months")
        cushion_on = _cushion_months is not None
        cushion_months = max(0.0, float(_cushion_months or 0))
        cushion_floor = max(0.0, float(proj_cfg.get("cash_cushion_floor") or 0)) if cushion_on else 0.0
        invest_above_cushion = cushion_on and bool(proj_cfg.get("invest_cash_above_cushion", False))
        # Open every IRA after 59½ (opt-in, Oct 2026). Unset, only IRA-B is drawn
        # by choice and a cash hole is repaired from the brokerage and the Roth
        # alone, byte for byte (tests/test_wealth_pools_golden.py). Set, the 72(t)
        # account (IRA-A) pays too once it opens — after IRA-B, before the Roth,
        # in both cash modes — and in threshold mode the IRAs also repair a cash
        # hole from 59½. When it opens: see ira_a_open_month below.
        open_all_iras = bool(proj_cfg.get("open_all_iras_after_59_5", False))
        # Required minimum distributions (fire-master#14). From config.rmd_start_age
        # the IRS Uniform Lifetime minimum is forced out of the tax-deferred IRAs
        # (IRA-A + IRA-B aggregate, as the IRS aggregates traditional IRAs) whenever
        # the month's voluntary draws fall short. Same mechanics as the tax
        # engine's withdrawal planner. Opt out with projection.enforce_rmd = false.
        # Limitation: the divisor keys off config.date_of_birth — a two-owner
        # household has one date to give; keying it to the younger owner starts
        # RMDs later and divides by a larger factor, understating them.
        enforce_rmd = bool(proj_cfg.get("enforce_rmd", True))
        rmd_start_age = int(config.rmd_start_age or 73)

        # LEGACY ("mortgage_recast") — superseded by property_sales; retained for author
        # back-compat; do not use in new configs. Partial paydown → lower P&I.
        recast_cfg = (config.custom_assumptions or {}).get("mortgage_recast", {})
        recast_enabled = recast_cfg.get("enabled", False)
        recast_month = recast_cfg.get("month", 0)
        recast_paydown = recast_cfg.get("paydown_amount", 0)
        recast_new_pi = recast_cfg.get("new_monthly_pi", primary_property_mortgage_pi)
        mortgage_recast_done = False

        # Healthcare costs (pre-Medicare)
        healthcare_monthly = _cents_to_dollars(config.healthcare_monthly_cost or 0)
        medicare_age = config.medicare_start_age or 65

        # Rental occupancy rate — multiplier on rental income from DB sources.
        # 1.0 = 100% occupancy (default). 0.7 = 70% (30% vacancy).
        rental_occupancy_rate = (config.custom_assumptions or {}).get(
            "rental_occupancy_rate", 1.0
        )
        # Which rental sources the occupancy haircut applies to (name substrings).
        # Empty (default) = every rental source.
        occupancy_source_match = (config.custom_assumptions or {}).get(
            "occupancy_source_match", []
        )

        # Pool starting balances (dollars)
        cash = breakdown.liquid
        ira_a = float(ira_a_start)
        ira_b = float(ira_b_start)
        rrsp_remaining = float(rrsp_total_available)

        # --- Taxable brokerage pool + generic property sales (additive, opt-in) ---
        # When custom_assumptions["property_sales"] is present, the engine uses ONE
        # generic, config-driven sale path for every property (any date, dynamic value,
        # cap-gains incl. §121 + state tax, mortgage payoff via amortization, proceeds
        # routed to a chosen pool). This SUPERSEDES the legacy single-property
        # sale blocks (gated below) so existing scenarios — which have no
        # "property_sales" key — keep byte-for-byte behavior.
        taxable_cfg = (config.custom_assumptions or {}).get("taxable_pool", {})
        taxable = float(taxable_cfg.get("starting_balance", 0) or 0)
        taxable_rate_m = (taxable_cfg.get("return_rate", 0.065) or 0.0) / 12  # real annual → monthly
        if growth is not None:
            taxable_rate_m = growth / 12
        # balance_from_roles on an entry: its value and loan come from the accounts.
        property_sales = live_sale_entries(
            (config.custom_assumptions or {}).get("property_sales", []) or [], nw_accounts)
        # use_generic_sales gates ONLY the property-sale mechanics (legacy-vs-generic
        # sale paths, burn deltas, event suppression, markers). It does NOT gate the
        # drawdown waterfall: a pool is drawable whenever it holds money, however it
        # was funded (fire-master#12 — it used to, leaving a configured brokerage
        # unspendable without a property sale).
        use_generic_sales = bool(property_sales)

        # --- Roth / tax-free pool (additive, opt-in; fire-master#13) ---
        # Same opt-in shape as taxable_pool: custom_assumptions["roth_pool"] =
        # {starting_balance, return_rate}. This is the only door tax-free money
        # enters the projection through — tax_free_reserve account balances feed net
        # worth, not this engine (same as retirement-role accounts vs the SEPP block).
        # Grows at its own REAL rate (default = the IRA growth rate: same index,
        # never taxed on the way out). Drawn LAST in the waterfall — a tax-free
        # dollar is worth more than any other dollar, so it is the last one spent.
        # No age gate: contribution basis is withdrawable at any age, earnings are
        # not, and the engine cannot tell them apart — the user decides what balance
        # to expose here. No RMDs (owner Roth IRAs have none).
        roth_cfg = (config.custom_assumptions or {}).get("roth_pool", {}) or {}
        live_roth = live_pool_balance(roth_cfg, nw_accounts)
        roth = float(roth_cfg.get("starting_balance", 0) or 0) if live_roth is None else live_roth
        roth_start = roth
        _roth_rate = roth_cfg.get("return_rate")
        roth_rate_m = (ira_growth_rate if _roth_rate is None else float(_roth_rate)) / 12  # real annual → monthly
        if growth is not None:
            roth_rate_m = growth / 12

        # --- Income tax on withdrawals (opt-in, Dec 2026) ---
        # projection.withdrawal_taxes: each calendar year's withdrawals, taxed Social
        # Security, brokerage profits and interest are added up, and the tax on them
        # (engines/withdrawal_tax.py) is paid the following April as a bill, out of
        # the same waterfall as any other — so paying it can cause a withdrawal that
        # is itself taxed the year after. Unset = no tax, byte for byte
        # (tests/test_wealth_pools_golden.py).
        #   - RRSP/RRIF draws are net of what the other country withholds
        #     (rrsp.withholding_rate): the gross is income here, the withheld part a credit.
        #   - The brokerage's cost basis is tracked, so only profit is taxed. Basis and
        #     cash don't grow with inflation while the tax counts nominal profit and
        #     interest: in today's dollars the basis shrinks and interest is topped up.
        #   - A home sale's own tax is taken from its proceeds (property_sale_net_proceeds)
        #     and does not stack on the year's other income. Rent is left out: depreciation
        #     and costs usually absorb it. Cashflow events are taken as after-tax money.
        taxes_on = bool(proj_cfg.get("withdrawal_taxes", False)) if taxes is None else taxes
        tax_cfg = (config.custom_assumptions or {}).get("tax") or {}
        tax_status = tax_cfg.get("filing_status", "single")
        tax_state = tax_cfg.get("state")
        inflation = float(config.expected_inflation_rate or 0) / 100
        withheld = min(0.99, float(rrsp_cfg.get("withholding_rate") or 0))
        brokerage_basis = taxable * float(tax_cfg.get("cost_basis_pct", 0.6))
        income_by_year: dict[int, YearIncome] = {}
        # Profit on homes sold, by year. Its tax is inside the sale's proceeds, so it
        # never enters year_tax; it is still income that year for a health-cover limit.
        sale_gain_by_year: dict[int, float] = {}
        tax_years: list[ProjectionTaxYear] = []

        def _tax_for(year: int) -> ProjectionTaxYear:
            inc = income_by_year[year]
            t = year_tax(
                inc, status=tax_status, state=tax_state,
                flat_state_rate=float(tax_cfg.get("state_tax_rate") or 0),
                over_65=year - dob.year >= 65, years_ahead=year - today.year, inflation=inflation,
            )
            home = sale_gain_by_year.get(year, 0.0)
            return ProjectionTaxYear(
                year=year, federal=round(t.federal), state=round(t.state), total=round(t.total),
                pretax_withdrawals=round(inc.pretax), rrif=round(inc.foreign_pension),
                social_security=round(inc.social_security), gains=round(inc.gains),
                interest=round(inc.interest), other=round(inc.other),
                taxed_social_security=round(t.taxable_social_security),
                foreign_tax_credit=round(t.foreign_credit), home_sale_gains=round(home),
                counted_income=round(inc.pretax + inc.foreign_pension + inc.social_security
                                     + inc.gains + inc.interest + inc.other + home),
            )
        sales_by_month: dict[int, list[dict]] = {}
        generic_sold: dict[str, bool] = {}
        for _s in property_sales:
            generic_sold[_s.get("key", "")] = False
            _m = sale_offset(_s, today)
            if _m is not None:  # None = HELD: never sold, carry/rent continue
                sales_by_month.setdefault(_m, []).append(_s)
        # re_bucket tokens: primary | secondary | income. The property-name tokens
        # below are a LEGACY alias for author back-compat; do not use in new configs.
        legacy_re_buckets = {"miami": "primary", "park_city": "secondary", "sauvie": "income"}

        # Monthly burn from config
        monthly_burn = annual_spending_cents / 12.0 / 100.0  # dollars
        primary_sold = False
        income_prop_sold = False
        primary_mortgage_eliminated = False

        # Real estate equity tracking — partition by fire_role
        # sell_candidate + sell_with_property = secondary property (sold via cashflow event)
        # primary_residence + primary_mortgage = primary property
        # income_producing = income property
        re_secondary = 0
        re_primary = 0
        re_income_prop = 0
        for acct in nw_accounts:
            bal = acct.current_balance if acct.is_asset else -acct.current_balance
            role = (acct.fire_role or "").lower().strip()
            if role in ("sell_candidate", "sell_with_property"):
                re_secondary += bal
            elif role in ("primary_residence", "primary_mortgage"):
                re_primary += bal
            elif role == "income_producing":
                re_income_prop += bal
        re_secondary = _cents_to_dollars(re_secondary)
        re_primary = _cents_to_dollars(re_primary)
        re_income_prop = _cents_to_dollars(re_income_prop)
        re_equity = re_secondary + re_primary + re_income_prop
        re_primary_start, re_secondary_start, re_income_start = re_primary, re_secondary, re_income_prop
        secondary_sold = False
        illiquid = breakdown.illiquid_private

        # Key month offsets (from today)
        months_to_59_5 = max(0, int((dob + relativedelta(years=59, months=6) - today).days / 30.44))

        # First month the 72(t) account may take money beyond its payments (opt-in
        # only; None = never). A 72(t) series must run until the LATER of 59½ and
        # five years after its first payment: an extra withdrawal before then
        # "modifies" it, and the 10% penalty comes back on every payment so far,
        # with interest. The five years count from the FIRST payment, which may be
        # in the past, so it is resolved unclamped (sepp_start_month is clamped to
        # now). A series that starts at or after 59½ owes no penalty, so nothing
        # locks it. Without a series, IRA-A opens at 59½ like any IRA.
        ira_a_open_month = None
        if open_all_iras:
            ira_a_open_month = months_to_59_5
            if sepp_monthly and ira_a_start:
                first_payment = resolve_month_offset(
                    sepp_cfg, "start_date", "sepp_start_month", today, clamp=False)
                at_59_5 = int((dob + relativedelta(years=59, months=6) - today).days / 30.44)
                if first_payment < at_59_5:
                    ira_a_open_month = max(months_to_59_5, first_payment + 60)

        # SS from config — the entered amount IS the benefit at the entered start age
        ss_amount = _cents_to_dollars(config.social_security_monthly or 0)
        months_to_ss = max(0, int((dob + relativedelta(years=ss_claim_age) - today).days / 30.44))
        ss_start_month = months_to_ss

        total_months = int((end_age - current_age) * 12)
        ira_b_monthly_growth = ira_growth_rate / 12

        # Load cashflow events for injection into projection.
        # A generic property sale "owns" its property: suppress any legacy
        # cashflow event it replaces (e.g. a planned "… Sale Proceeds" event)
        # so proceeds aren't double-counted AND no phantom event label/marker
        # renders for money that never lands. Opt-in per sale via
        # "suppress_cashflow_match"; only active when generic sales are on.
        cashflow_events = await self._get_cashflow_events()

        def _sale_suppresses(cf: CashflowEvent) -> bool:
            return use_generic_sales and sale_event_suppressed(cf, property_sales)

        # cf_by_month drives income/expense math for every month an event fires;
        # cf_labels_by_month tags label-worthy occurrences only (see helper).
        cf_by_month, cf_labels_by_month = build_cashflow_schedule(
            cashflow_events, today, total_months, skip=_sale_suppresses,
        )
        # The one-off subset of the same schedule (same rules, same skip): what the
        # Retirement page shows as one-time money. Reporting only — the math above
        # already holds these amounts.
        one_off_by_month, _ = build_cashflow_schedule(
            [cf for cf in cashflow_events if not cf.is_recurring], today, total_months,
            skip=_sale_suppresses,
        )

        def _cash_interest(cash_open: float, expenses_m: float, m: int) -> float:
            """Tiered interest on the OPENING balance: the reserve (N months of
            expenses) earns the savings rate, anything above it the surplus rate."""
            savings_rate = cash_savings_rate_early if m < cash_savings_cutover_month else cash_savings_rate_late
            reserve_threshold = max(0, expenses_m) * cash_reserve_months
            if cash_open > reserve_threshold and cash_open > 0:
                reserve_interest = reserve_threshold * (savings_rate / 12)
                surplus = cash_open - reserve_threshold
                surplus_interest = surplus * (surplus_investment_rate / 12)
                return reserve_interest + surplus_interest
            return max(0, cash_open) * (savings_rate / 12)

        # Build income source schedule (non-salary, by month offset from today)
        def _source_income_at_month(m: int) -> float:
            """Monthly non-salary income from active sources at month offset m."""
            target = today + relativedelta(months=m)
            total = 0.0
            for src in sources:
                if src.income_type.value in ("salary", "bonus", "side_hustle"):
                    continue
                if src.start_date and target < src.start_date:
                    continue
                if src.end_date and target > src.end_date:
                    continue
                monthly = src.annual_amount / 12.0 / 100.0  # cents to dollars/mo
                # Apply occupancy haircut to matched rental sources (every rental
                # source when occupancy_source_match is empty)
                if (src.income_type.value == "rental"
                        and rental_occupancy_rate < 1.0
                        and (not occupancy_source_match
                             or any(t.lower() in (src.name or "").lower()
                                    for t in occupancy_source_match))):
                    monthly *= rental_occupancy_rate
                total += monthly
            return total

        def _taxed_source_income(m: int) -> float:
            """The part of _source_income_at_month that is taxed: anything but rent."""
            target = today + relativedelta(months=m)
            return sum(
                src.annual_amount / 12.0 / 100.0 for src in sources
                if src.is_taxable
                and src.income_type.value not in ("salary", "bonus", "side_hustle", "rental")
                and not (src.start_date and target < src.start_date)
                and not (src.end_date and target > src.end_date)
            )

        points: list[WealthPoolPoint] = []
        chart_events: list[dict] = []
        cash_zero_month = None
        sepp_depletes_age = None
        money_runs_out_month = None
        rrsp_runs_out_month = None
        sale_moments: list[ProjectionMilestone] = []
        starting_cash = cash

        for m in range(total_months):
            age = current_age + m / 12.0
            dt = today + relativedelta(months=m)

            # --- Income (non-IRA) ---
            income = _source_income_at_month(m)
            # Reporting split of `income` (never feeds the default math): Social
            # Security, cashflow events, and one-off lumps that land in cash
            # outside the event table (legacy sale proceeds, a recast paydown).
            ss_inc = ev_in = ev_out = lump_in = lump_out = sepp_part = 0.0
            cushion_val = cash_invested = 0.0
            cash_open, to_brokerage, tax_paid = cash, 0.0, 0.0

            # Last year's income tax falls due in April: a one-off bill, so it never
            # sizes the cash cushion.
            if taxes_on and dt.month == 4 and (dt.year - 1) in income_by_year:
                tax_years.append(_tax_for(dt.year - 1))
                tax_paid = tax_years[-1].total
                income -= tax_paid
                lump_out += tax_paid

            # Social Security
            if m >= ss_start_month:
                income += ss_amount
                ss_inc = ss_amount

            # RRSP/RRIF drawdown — tracked as visible pool, not lumped into income
            rrsp_draw = 0.0
            if rrsp_rate_m and rrsp_remaining > 0:
                rrsp_remaining *= (1 + rrsp_rate_m)
            if m >= rrsp_start_month and rrsp_remaining > 0:
                rrsp_draw = min(rrsp_monthly_net, rrsp_remaining)
                rrsp_remaining -= rrsp_draw
                if rrsp_remaining <= 0 and rrsp_runs_out_month is None:
                    rrsp_runs_out_month = m

            # Cashflow events: accumulate money every month an event fires.
            # (Sale-suppressed events were filtered out at construction, so
            # neither their money nor their labels/markers ever appear here.)
            if m in cf_by_month:
                for label, amount in cf_by_month[m]:
                    income += amount
                    if amount > 0:
                        ev_in += amount
                    else:
                        ev_out -= amount
                    # Both matchers below convert an asset into cash, so only an
                    # INCOME event (amount > 0) can trigger them — the same rule as
                    # sale_event_suppressed and _single_pool_event_skip. An expense
                    # carrying the label ("Mountain House Special Assessment") is real
                    # money out; it once zeroed the secondary property's equity.
                    if amount <= 0:
                        continue
                    # Drop secondary-property RE equity when its (non-suppressed) sale
                    # event fires — matched via projection.sell_event_label_match.
                    # When the generic path owns the property, its event was
                    # suppressed at construction, so this never runs.
                    if (sell_event_label_match and not secondary_sold
                            and sell_event_label_match.lower() in label.lower()):
                        re_equity -= re_secondary
                        re_secondary = 0
                        secondary_sold = True
                    # Drop illiquid when private investments vest — matched via
                    # projection.illiquid_vest_event_match substrings
                    if illiquid > 0 and any(t.lower() in label.lower() for t in illiquid_vest_event_match):
                        illiquid = max(0, illiquid - amount)

            # Chart marker: only label-worthy occurrences (one-offs + start of recurrings)
            event_label = "; ".join(cf_labels_by_month[m]) if m in cf_labels_by_month else None

            # --- LEGACY income-property sale ("sauvie_sale"); superseded by property_sales ---
            if not use_generic_sales and sauvie_sale_enabled and m == sauvie_sale_month and not income_prop_sold:
                income_prop_sold = True
                # Net proceeds go to cash (after mortgage paydown allocation)
                cash_from_sale = sauvie_net_proceeds - sauvie_miami_mortgage_paydown - sauvie_pc_loan_paydown
                income += max(0, cash_from_sale)
                lump_in += max(0, cash_from_sale)
                sale_moments.append(ProjectionMilestone(
                    month=m, age=round(age, 1), kind="sale", label="Income property sold",
                    amount=round(max(0, cash_from_sale), 0), destination="cash"))
                # Remove the income property from RE equity
                re_equity -= re_income_prop
                re_income_prop = 0
                # Primary mortgage is eliminated — adjust monthly costs
                primary_mortgage_eliminated = True
                event_label = f"Sell Sauvie (+${sauvie_net_proceeds:,.0f}), pay off Miami mortgage"

            # --- LEGACY STR income overlay ("str_income"); superseded by property_sales ---
            if str_enabled and m >= str_start_month:
                # Primary-property STR income replaces the historical DB rental source
                if not primary_sold:
                    income += str_miami_monthly
                    income -= miami_rental_income_lost  # offset DB source that STR replaces
                # Secondary-property STR income (while owned and not sold)
                if not secondary_sold:
                    income += str_pc_monthly

            # --- LEGACY mortgage recast ("mortgage_recast"); superseded by property_sales ---
            if recast_enabled and m == recast_month and not mortgage_recast_done:
                mortgage_recast_done = True
                income -= recast_paydown  # cash outflow for principal paydown
                lump_out += recast_paydown
                # Reduce ongoing burn by P&I savings (monthly_burn includes the original cost)
                pi_savings = primary_property_mortgage_pi - recast_new_pi
                monthly_burn -= pi_savings
                # Update primary-property tracking — both drop by the same amount so sale math stays correct
                primary_property_mortgage_pi = recast_new_pi
                miami_monthly_cost -= pi_savings
                if event_label:
                    event_label += f" + mortgage recast (-${recast_paydown:,.0f}, saves ${pi_savings:,.0f}/mo)"
                else:
                    event_label = f"Mortgage recast (-${recast_paydown:,.0f}, saves ${pi_savings:,.0f}/mo)"

            # --- Debt paydown: car loan (scenario-driven) ---
            if debt_car_payoff_month is not None and m == debt_car_payoff_month:
                # Car paid off — reduce monthly burn going forward
                monthly_burn -= debt_car_payment
                if event_label:
                    event_label += f" + car loan paid off"
                else:
                    event_label = f"Car loan paid off (-${debt_car_payment}/mo)"

            # --- LEGACY primary-property sale ("miami_sale"); superseded by property_sales ---
            if not use_generic_sales and miami_sale_month and m == miami_sale_month and not primary_sold:
                primary_sold = True
                # Always compute sale price dynamically from appreciation
                primary_value_at_sale = primary_property_purchase_price * (1 + re_appreciation_rate) ** (miami_sale_month / 12)
                gross_after_fees = primary_value_at_sale * (1 - primary_property_agent_fee_pct)
                taxable_gain = max(0, gross_after_fees - primary_property_cost_basis)
                cap_gains_tax = taxable_gain * primary_property_ltcg_rate
                net_after_tax = gross_after_fees - cap_gains_tax
                # Subtract remaining mortgage unless already paid off
                if primary_mortgage_eliminated:
                    actual_proceeds = net_after_tax
                elif miami_mortgage_balance_at_sale is not None:
                    actual_proceeds = net_after_tax - miami_mortgage_balance_at_sale
                elif miami_sale_proceeds_fixed is not None:
                    actual_proceeds = miami_sale_proceeds_fixed  # legacy fallback
                else:
                    actual_proceeds = net_after_tax  # no mortgage info — assume paid off
                income += actual_proceeds
                if actual_proceeds >= 0:
                    lump_in += actual_proceeds
                else:
                    lump_out -= actual_proceeds
                sale_moments.append(ProjectionMilestone(
                    month=m, age=round(age, 1), kind="sale", label="Primary home sold",
                    amount=round(actual_proceeds, 0), destination="cash"))
                re_equity -= re_primary  # primary-property equity moves to cash
                re_primary = 0
                event_label = f"Sell Miami (+${actual_proceeds:,.0f})"

            # --- Generic property sales (scenario-driven; supersedes legacy blocks) ---
            if use_generic_sales and m in sales_by_month:
                for s in sales_by_month[m]:
                    key = s.get("key", "")
                    if generic_sold.get(key):
                        continue
                    generic_sold[key] = True
                    # A CLOSED sale's proceeds are already in the balances.
                    net_proceeds = 0.0 if is_closed(s) else property_sale_net_proceeds(s, m, re_appreciation_rate)
                    if s.get("proceeds_to", "taxable") == "cash":
                        income += net_proceeds
                        if net_proceeds >= 0:
                            lump_in += net_proceeds
                        else:
                            lump_out -= net_proceeds
                    else:
                        taxable += net_proceeds
                        to_brokerage += net_proceeds
                    if taxes_on and not is_closed(s):
                        sale_gain_by_year[dt.year] = (
                            sale_gain_by_year.get(dt.year, 0.0) + property_sale_gain(s, m, re_appreciation_rate))
                    if not is_closed(s):  # a closed sale already happened: no moment ahead
                        sale_moments.append(ProjectionMilestone(
                            month=m, age=round(age, 1), kind="sale",
                            label=f"{key.replace('_', ' ').title()} sold",
                            amount=round(net_proceeds, 0),
                            destination="cash" if s.get("proceeds_to", "taxable") == "cash" else "brokerage"))
                    # Move the matching RE bucket out of equity (also keeps the property
                    # flags coherent for the LEGACY STR/recast/marker paths)
                    bucket = s.get("re_bucket")
                    bucket = legacy_re_buckets.get(bucket, bucket)
                    if bucket == "primary":
                        re_equity -= re_primary; re_primary = 0
                        primary_sold = True
                    elif bucket == "secondary":
                        re_equity -= re_secondary; re_secondary = 0
                        secondary_sold = True
                    elif bucket == "income":
                        re_equity -= re_income_prop; re_income_prop = 0
                        income_prop_sold = True
                    _dest = s.get("proceeds_to", "taxable")
                    _lbl = (f"{key.replace('_', ' ').title()} sold (proceeds in balances)" if is_closed(s)
                            else f"Sell {key.replace('_', ' ').title()} (+${net_proceeds:,.0f}→{_dest})")
                    event_label = (event_label + "; " + _lbl) if event_label else _lbl

            # --- Expenses ---
            # Base burn adjusted for property sales and mortgage paydown
            base_expenses = monthly_burn

            if use_generic_sales:
                # Generic per-sale burn/income. Carrying cost is added while a property
                # is HELD only if it's NOT already inside the base burn (in_base_burn: false);
                # at sale, costs that ARE in the base burn are removed and any post-sale
                # rent is added. A property's rental keeps flowing from DB income_sources
                # (those rows have no sale-aware end_date), so it's CANCELLED at sale via
                # monthly_income (×occupancy when occupancy_adjusted).
                for s in property_sales:
                    sold = generic_sold.get(s.get("key", ""), False)
                    in_burn = s.get("in_base_burn", True)
                    if sold:
                        if in_burn:
                            base_expenses -= s.get("monthly_cost", 0)
                        base_expenses += s.get("post_sale_rent", 0)
                        occ = rental_occupancy_rate if s.get("occupancy_adjusted") else 1.0
                        income -= s.get("monthly_income", 0) * occ
                    elif not in_burn:
                        # Held and not in base burn → add its carrying cost honestly
                        base_expenses += s.get("monthly_cost", 0)
            else:
                # LEGACY single-property burn adjustments (miami_sale / sauvie_sale blocks)
                if primary_sold:
                    # Primary property sold: remove ALL its costs, add rent.
                    # If the mortgage was already eliminated (income-property sale), the
                    # all-in cost was already partially removed — but here we remove it
                    # completely and replace with rent, which is correct regardless of
                    # mortgage state.
                    base_expenses = base_expenses - miami_monthly_cost + miami_post_sale_rent
                    income -= miami_rental_income_lost  # lost rental offset
                elif primary_mortgage_eliminated:
                    # Income property sold to pay off the primary mortgage: remove P&I
                    # but keep HOA + insurance + utilities
                    base_expenses = base_expenses - miami_monthly_cost + (miami_monthly_cost - primary_property_mortgage_pi)

                # Note: the legacy park_city.monthly_cost is NOT subtracted here — the
                # legacy model assumes target_annual_spending was set with that
                # property's carrying cost already outside the budget.

                if income_prop_sold:
                    # Income-property costs eliminated from burn
                    base_expenses -= sauvie_monthly_cost_saved
                    # Offset its rental that still flows from DB income sources
                    # (adjusted by occupancy rate — only lose what we were actually earning)
                    income -= sauvie_monthly_income_lost * rental_occupancy_rate

            # Spending phases (Blanchett 2013): go-go / slow-go / no-go
            if age >= spending_phase_floor_age:
                spending_mult = spending_phase_floor   # no-go: 75% default
            elif age >= spending_phase_slow_age:
                spending_mult = spending_phase_slow    # slow-go: 85% default
            else:
                spending_mult = 1.0                    # go-go: 100%
            expenses = base_expenses * spending_mult

            # Healthcare costs (pre-Medicare only, not in base spending)
            if healthcare_monthly > 0 and age < medicare_age:
                expenses += healthcare_monthly

            # --- IRA-A: grows + SEPP draws ---
            # IRA-A is invested (same growth rate as IRA-B) but has fixed SEPP withdrawals
            if ira_a > 0:
                ira_a *= (1 + ira_b_monthly_growth)
            ira_draw = 0.0
            if m >= sepp_start_month and ira_a > 0:
                draw = min(sepp_monthly, ira_a)
                ira_a -= draw
                ira_draw += draw
                sepp_part = draw
                if ira_a <= 0 and sepp_depletes_age is None:
                    sepp_depletes_age = age

            # --- IRA-B: grows, accessible after 59½ ---
            ira_b *= (1 + ira_b_monthly_growth)

            # --- Taxable brokerage: grows at its own (market) real rate ---
            if taxable > 0:
                taxable *= (1 + taxable_rate_m)

            # --- Roth: grows tax-free at its own real rate ---
            if roth > 0:
                roth *= (1 + roth_rate_m)

            taxable_draw = 0.0
            rmd_redeposit = 0.0
            roth_draw = 0.0
            if not cushion_on:
                # --- Drawdown waterfall ---
                # Order: taxable brokerage → IRA-B (after 59½) → forced RMDs → Roth.
                # Each step sees only the gap the previous ones left, and a pool is
                # drawable whenever it holds money — configured starting balance, sale
                # proceeds, or RMD redeposits alike (no flag gates this block; see
                # use_generic_sales above, fire-master#12).
                #
                # Taxable brokerage is penalty-free at any age → draw it FIRST when cash
                # is thin (this gap credits RRSP income). IRA-B is drawn only after 59½,
                # on the residual gap, using the SAME formula as the pre-taxable engine
                # (it does NOT credit rrsp_draw) so legacy baselines are unaffected.
                # This is what lets the projection answer "is 72(t)/SEPP still needed?":
                # with sepp_monthly=0, if taxable covers every pre-59½ gap (cash never
                # hits zero), it isn't.
                gap_t = expenses - income - ira_draw - rrsp_draw
                if gap_t > 0 and cash < gap_t * ira_b_draw_threshold_months and taxable > 0:
                    taxable_draw = min(gap_t, taxable)
                    taxable -= taxable_draw
                if m >= months_to_59_5 and ira_b > 0:
                    gap_b = expenses - income - ira_draw - taxable_draw
                    if gap_b > 0 and cash < gap_b * ira_b_draw_threshold_months:
                        b_draw = min(gap_b, ira_b)
                        ira_b -= b_draw
                        ira_draw += b_draw
                # Opt-in: the 72(t) account once open, on whatever gap IRA-B left
                # (the same gap and threshold test as IRA-B).
                if ira_a_open_month is not None and m >= ira_a_open_month and ira_a > 0:
                    gap_a = expenses - income - ira_draw - taxable_draw
                    if gap_a > 0 and cash < gap_a * ira_b_draw_threshold_months:
                        a_draw = min(gap_a, ira_a)
                        ira_a -= a_draw
                        ira_draw += a_draw
                        if ira_a <= 0 and sepp_monthly and sepp_depletes_age is None and m >= sepp_start_month:
                            sepp_depletes_age = age

                # --- Required minimum distributions (fire-master#14) ---
                # From rmd_start_age the IRS forces (aggregate traditional IRA balance /
                # Uniform Lifetime divisor) out per year, whether or not it is needed.
                # Monthly approximation: balance / divisor / 12, mirroring the tax
                # engine's planner. When the month's voluntary draws (SEPP + IRA-B gap
                # draw) already meet it nothing changes; otherwise the shortfall is
                # forced out of IRA-B first, then IRA-A. Forced money is cash in hand:
                # it covers whatever gap is still open this month, and the surplus is
                # NOT spending — it is redeposited (gross) into the taxable brokerage,
                # where next month's waterfall can draw it. The redeposit rides inside
                # ira_draw for reporting (it IS a taxable distribution) but is carried
                # separately as rmd_redeposit so the cash line never counts it.
                if enforce_rmd and age >= rmd_start_age:
                    deferred = max(0.0, ira_a) + max(0.0, ira_b)
                    if deferred > 0:
                        rmd_monthly = deferred / _get_rmd_divisor(int(age)) / 12
                        if rmd_monthly > ira_draw:
                            excess = min(rmd_monthly - ira_draw, deferred)
                            from_b = min(excess, max(0.0, ira_b))
                            ira_b -= from_b
                            ira_a -= excess - from_b
                            if ira_a <= 0 and sepp_monthly and sepp_depletes_age is None and m >= sepp_start_month:
                                sepp_depletes_age = age  # RMDs finished off IRA-A
                            gap_open = max(0.0, expenses - income - ira_draw - rrsp_draw - taxable_draw)
                            ira_draw += excess
                            rmd_redeposit = max(0.0, excess - gap_open)
                            taxable += rmd_redeposit

                # --- Roth: last resort on whatever gap survives (fire-master#13) ---
                if roth > 0:
                    gap_r = expenses - income - (ira_draw - rmd_redeposit) - rrsp_draw - taxable_draw
                    if gap_r > 0 and cash < gap_r * ira_b_draw_threshold_months:
                        roth_draw = min(gap_r, roth)
                        roth -= roth_draw

                # Cash repair: negative cash is genuine bridge stress only while
                # no drawable pool exists — nobody runs checking negative for
                # years beside a funded brokerage. Once a penalty-free pool has
                # money (taxable first, then Roth), sell enough extra to bring cash
                # back to zero. Pre-rescue dips (no pool yet) still show, and
                # cash == 0 still trips cash_zero_month, so the stress signal survives.
                # (The repair reaches cash through the net line below, via *_draw.)
                # The shortfall is measured AFTER this month's flows (interest aside:
                # it accrues on the opening balance). Measuring the OPENING balance
                # sold a month's deficit out of the pool even when the month's own
                # inflow — a payout, a sale — already covered it, stranding the money
                # in cash; and it let a month that starts positive but ends negative
                # wait a month for its repair.
                cash_after_flows = cash + (income + ira_draw - rmd_redeposit + rrsp_draw
                                           + taxable_draw + roth_draw - expenses)
                deficit = -cash_after_flows if cash_after_flows < 0 else 0.0
                if deficit > 0 and taxable > 0:
                    repair = min(deficit, taxable)
                    taxable -= repair
                    taxable_draw += repair
                    deficit -= repair
                # Opt-in: from 59½ the IRAs close the hole too, IRA-B first, then
                # the 72(t) account once open; the Roth stays last.
                if deficit > 0 and open_all_iras and m >= months_to_59_5 and ira_b > 0:
                    repair = min(deficit, ira_b)
                    ira_b -= repair
                    ira_draw += repair
                    deficit -= repair
                if deficit > 0 and ira_a_open_month is not None and m >= ira_a_open_month and ira_a > 0:
                    repair = min(deficit, ira_a)
                    ira_a -= repair
                    ira_draw += repair
                    deficit -= repair
                    if ira_a <= 0 and sepp_monthly and sepp_depletes_age is None and m >= sepp_start_month:
                        sepp_depletes_age = age
                if deficit > 0 and roth > 0:
                    repair = min(deficit, roth)
                    roth -= repair
                    roth_draw += repair
                    deficit -= repair

            else:
                # --- Cash cushion waterfall (opt-in; see cushion_on above) ---
                # Interest first (it accrues on the opening balance either way) so the
                # refill lands cash exactly on the cushion. The cushion is sized on the
                # REGULAR shortfall: spending minus income sources, Social Security,
                # 72(t) and RRIF. Events and lumps stay out of it (a windfall month once
                # set it to $0); they still move cash through `income`, so cash above the
                # cushion pays first and a lump that drains cash triggers a refill.
                cash_interest = _cash_interest(cash, expenses, m)
                regular_income = income - (ev_in - ev_out) - (lump_in - lump_out)
                shortfall = expenses - regular_income - ira_draw - rrsp_draw  # ira_draw is the 72(t) payment so far
                cushion_val = max(cushion_floor, cushion_months * max(0.0, shortfall))
                cash_after = cash + income + ira_draw + rrsp_draw + cash_interest - expenses
                need = max(0.0, cushion_val - cash_after)
                # 1. Required withdrawals leave the IRAs whether needed or not, so they
                #    fill the need before anything is sold; the rest is redeposited.
                if enforce_rmd and age >= rmd_start_age:
                    deferred = max(0.0, ira_a) + max(0.0, ira_b)
                    if deferred > 0:
                        rmd_monthly = deferred / _get_rmd_divisor(int(age)) / 12
                        if rmd_monthly > ira_draw:
                            excess = min(rmd_monthly - ira_draw, deferred)
                            from_b = min(excess, max(0.0, ira_b))
                            ira_b -= from_b
                            ira_a -= excess - from_b
                            if ira_a <= 0 and sepp_monthly and sepp_depletes_age is None and m >= sepp_start_month:
                                sepp_depletes_age = age  # RMDs finished off IRA-A
                            used = min(excess, need)
                            need -= used
                            ira_draw += excess
                            rmd_redeposit = excess - used
                            taxable += rmd_redeposit
                # 2. The brokerage (penalty-free at any age).
                if need > 0 and taxable > 0:
                    taxable_draw = min(need, taxable)
                    taxable -= taxable_draw
                    need -= taxable_draw
                # 3. IRA-B, from 59½.
                if need > 0 and m >= months_to_59_5 and ira_b > 0:
                    b_draw = min(need, ira_b)
                    ira_b -= b_draw
                    ira_draw += b_draw
                    need -= b_draw
                # 3b. Opt-in: the 72(t) account, once open.
                if need > 0 and ira_a_open_month is not None and m >= ira_a_open_month and ira_a > 0:
                    a_draw = min(need, ira_a)
                    ira_a -= a_draw
                    ira_draw += a_draw
                    need -= a_draw
                    if ira_a <= 0 and sepp_monthly and sepp_depletes_age is None and m >= sepp_start_month:
                        sepp_depletes_age = age
                # 4. The Roth, last (fire-master#13).
                if need > 0 and roth > 0:
                    roth_draw = min(need, roth)
                    roth -= roth_draw
                    need -= roth_draw
                # No separate repair: the cushion is >= $0, so meeting the need already
                # covers any negative balance while a pool has money.

            # --- Net cash flow ---
            # Cash earns tiered returns:
            # - Reserve (N months of expenses): savings rate (4% yr 1-5, 2% after)
            # - Surplus above reserve: investment rate (default 6%)
            if not cushion_on:
                cash_interest = _cash_interest(cash, expenses, m)
            # ira_draw includes any RMD redeposit, which went to taxable, not cash.
            net = (income + ira_draw - rmd_redeposit + rrsp_draw + taxable_draw
                   + roth_draw + cash_interest - expenses)
            cash += net
            # Invest cash above the cushion (opt-in): it moves to the brokerage at
            # month end, so cash rests on the cushion and the brokerage pays the bills.
            if invest_above_cushion and cash > cushion_val:
                cash_invested = cash - cushion_val
                taxable += cash_invested
                cash = cushion_val

            if cash <= 0 and cash_zero_month is None:
                cash_zero_month = m

            if taxes_on:
                year_inc = income_by_year.setdefault(dt.year, YearIncome())
                # Basis: eroded by inflation, raised by money coming in, used up by sales.
                brokerage_basis = brokerage_basis * (1 - inflation / 12) + to_brokerage + rmd_redeposit
                before_sales = taxable - cash_invested + taxable_draw
                cost = (taxable_draw * min(1.0, brokerage_basis / before_sales)
                        if before_sales > 0 else taxable_draw)
                brokerage_basis += cash_invested - cost
                year_inc.gains += taxable_draw - cost
                year_inc.pretax += ira_draw
                year_inc.foreign_pension += rrsp_draw / (1 - withheld)
                year_inc.foreign_withheld += rrsp_draw / (1 - withheld) * withheld
                year_inc.social_security += ss_inc
                year_inc.interest += cash_interest + max(0.0, cash_open) * inflation / 12
                year_inc.other += _taxed_source_income(m)

            # RE appreciation (configurable via projection.re_appreciation_rate)
            re_monthly_appr = re_appreciation_rate / 12
            re_income_prop *= (1 + re_monthly_appr)
            re_primary *= (1 + re_monthly_appr)
            re_secondary *= (1 + re_monthly_appr)
            re_equity = re_income_prop + re_primary + re_secondary

            # Record points: monthly for bridge period, yearly after. No terminal
            # extra point (unless the run is shorter than a year): the chart's
            # categorical axis gives every point a full-width slot, so a point 1
            # month after the last yearly one renders as a duplicate-age flat
            # segment at the right edge.
            if m < bridge_months or m % 12 == 0 or (m == total_months - 1 and total_months < 12):
                re_val = round(max(0, re_equity), 0)
                ill_val = round(max(0, illiquid), 0)
                rrsp_val = round(max(0, rrsp_remaining), 0)
                tax_val = round(max(0, taxable), 0)
                roth_val = round(max(0, roth), 0)
                points.append(WealthPoolPoint(
                    date=dt.isoformat(),
                    age=round(age, 1),
                    cash=round(cash, 0),  # raw value — frontend clamps for stacked chart
                    ira_sepp=round(max(0, ira_a), 0),
                    ira_growth=round(max(0, ira_b), 0),
                    rrsp=rrsp_val,
                    real_estate=re_val,
                    illiquid=ill_val,
                    taxable=tax_val,
                    taxable_draw=round(taxable_draw, 0),
                    roth=roth_val,
                    roth_draw=round(roth_draw, 0),
                    total=round(cash + max(0, ira_a) + max(0, ira_b) + rrsp_val + re_val + ill_val + tax_val + roth_val, 0),
                    income=round(income, 0),
                    expenses=round(expenses, 0),
                    ira_draw=round(ira_draw, 0),
                    rmd_redeposit=round(rmd_redeposit, 0),
                    rrsp_draw=round(rrsp_draw, 0),
                    cash_interest=round(cash_interest, 0),
                    month=m,
                    event=event_label,
                    ss_income=round(ss_inc, 0),
                    event_income=round(ev_in + lump_in, 0),
                    event_expense=round(ev_out + lump_out, 0),
                    one_time_income=round(
                        sum(a for _, a in one_off_by_month.get(m, ()) if a > 0) + lump_in, 0),
                    sepp_draw=round(sepp_part, 0),
                    cash_cushion=round(cushion_val, 0),
                    cash_invested=round(cash_invested, 0),
                    tax_paid=round(tax_paid, 0),
                ))

            if cash <= 0 and ira_b <= 0 and ira_a <= 0 and taxable <= 0 and roth <= 0:
                money_runs_out_month = m
                break

        # Key events for chart markers
        chart_events = []
        if use_generic_sales:
            for s in property_sales:
                sm = sale_offset(s, today)
                if sm is None:
                    continue  # held — no sale to mark
                _name = s.get('key', '').replace('_', ' ').title()
                chart_events.append(
                    {"month": sm, "age": round(current_age + sm / 12, 1),
                     "label": f"{_name} sold" if is_closed(s) else f"Sell {_name}", "color": "#ff4d6a"},
                )
        else:
            # LEGACY markers for the single-property sale blocks
            if sauvie_sale_enabled:
                chart_events.append(
                    {"month": sauvie_sale_month, "age": round(current_age + sauvie_sale_month / 12, 1),
                     "label": "Sell Sauvie", "color": "#ffc04d"},
                )
            if miami_sale_month:
                chart_events.append(
                    {"month": miami_sale_month, "age": round(current_age + miami_sale_month / 12, 1),
                     "label": "Sell Miami", "color": "#ff4d6a"},
                )
        if sepp_monthly:
            chart_events.append(
                {"month": sepp_start_month, "age": round(current_age + sepp_start_month / 12, 1),
                 "label": "SEPP starts", "color": "#4d8eff"},
            )
        if rrsp_monthly_net and rrsp_total_available:
            chart_events.append(
                {"month": rrsp_start_month, "age": round(current_age + rrsp_start_month / 12, 1),
                 "label": "RRIF starts", "color": "#9e4a7a"},
            )
        chart_events.extend([
            {"month": months_to_59_5, "age": 59.5, "label": "59\u00BD", "color": "#4d8eff"},
            {"month": months_to_ss, "age": float(ss_claim_age), "label": f"SS at {ss_claim_age}", "color": "#00d4aa"},
        ])
        if enforce_rmd and (ira_a_start or ira_b_start) and current_age < rmd_start_age < end_age:
            months_to_rmd = max(0, int((dob + relativedelta(years=rmd_start_age) - today).days / 30.44))
            chart_events.append(
                {"month": months_to_rmd, "age": float(rmd_start_age), "label": f"RMDs at {rmd_start_age}", "color": "#4d8eff"},
            )

        # --- Plan moments, in plain words (Retirement page milestones) ---
        moments: list[ProjectionMilestone] = list(sale_moments)

        def _moment(month, kind, label, amount=None):
            if month is not None and 0 < month < total_months:
                moments.append(ProjectionMilestone(
                    month=month, age=round(current_age + month / 12, 1), kind=kind,
                    label=label, amount=None if amount is None else round(amount, 0)))

        def _first_month_at(age_mark: float):
            """First month the engine treats as `age >= age_mark` (same test as the loop)."""
            m0 = math.ceil((age_mark - current_age) * 12 - 1e-9)
            return m0 if 0 <= m0 < total_months else None

        has_iras = bool(ira_a_start or ira_b_start)
        if sepp_monthly and ira_a_start:
            _moment(sepp_start_month, "draw", "72(t) payments start", sepp_monthly)
        if rrsp_monthly_net and rrsp_total_available:
            _moment(rrsp_start_month, "draw", "RRIF payments start", rrsp_monthly_net)
            _moment(rrsp_runs_out_month, "draw", "RRIF money runs out")
        if has_iras and current_age < 59.5:
            _moment(months_to_59_5, "age", "Age 59½")
        if ira_a_open_month is not None and ira_a_start and ira_a_open_month != months_to_59_5:
            _moment(ira_a_open_month, "draw", "72(t) account opens")
        if ss_amount > 0:
            _moment(ss_start_month, "age", "Social Security starts", ss_amount)
        if healthcare_monthly > 0 and current_age < medicare_age:
            _moment(_first_month_at(medicare_age), "age", f"Medicare at {medicare_age:g}", -healthcare_monthly)
        if spending_phase_slow != 1 and current_age < spending_phase_slow_age:
            _moment(_first_month_at(spending_phase_slow_age), "age",
                    f"Spending steps to {_fmt_pct(spending_phase_slow)}")
        if spending_phase_floor != 1 and current_age < spending_phase_floor_age:
            _moment(_first_month_at(spending_phase_floor_age), "age",
                    f"Spending steps to {_fmt_pct(spending_phase_floor)}")
        if enforce_rmd and has_iras and current_age < rmd_start_age:
            _moment(_first_month_at(rmd_start_age), "age", "Required IRA withdrawals start")
        for _m, _entries in one_off_by_month.items():
            for _label, _amount in _entries:
                if abs(_amount) >= 5_000:
                    _moment(_m, "money", _label, _amount)
        if money_runs_out_month is not None:
            # The plan ends here: later moments have no chart to land on.
            moments = [x for x in moments if x.month <= money_runs_out_month]
            moments.append(ProjectionMilestone(
                month=money_runs_out_month, age=round(current_age + money_runs_out_month / 12, 1),
                kind="warning", label="Money runs out"))
        moments.sort(key=lambda x: (x.month, x.kind != "sale"))

        cash_rule = CashRule(
            mode="cushion" if cushion_on else "threshold",
            cushion_months=cushion_months if cushion_on else None,
            cushion_floor=cushion_floor,
            invest_above_cushion=invest_above_cushion,
            threshold_months=float(ira_b_draw_threshold_months),
            open_all_iras=open_all_iras,
            age_59_5_month=months_to_59_5,
            ira_a_open_month=ira_a_open_month if ira_a_start else None,
        )
        assumptions = build_projection_assumptions(config, {
            "open_all_iras": open_all_iras,
            "past_59_5": current_age >= 59.5,
            "age_59_5": today + relativedelta(months=months_to_59_5),
            "ira_a_opens_later": (today + relativedelta(months=ira_a_open_month)
                                  if ira_a_open_month is not None and ira_a_start
                                  and ira_a_open_month > months_to_59_5 else None),
            "today": today,
            "cash_rule": cash_rule,
            "current_age": current_age,
            "has_iras": has_iras,
            "has_ira_a": bool(ira_a_start),
            "has_ira_b": bool(ira_b_start),
            "has_roth": roth_start > 0,
            "live_iras": live_iras,
            "live_rrsp": rrsp_total_available if live_rrsp is not None else None,
            "live_roth": live_roth,
            "has_rrsp": bool(rrsp_monthly_net and rrsp_total_available),
            "rrsp_rate": rrsp_rate_m * 12,
            "enforce_rmd": enforce_rmd,
            "rmd_age": rmd_start_age,
            "has_brokerage": bool(taxable_cfg.get("starting_balance")) or any(p.taxable > 0 for p in points),
            "sales_to_brokerage": any(x.kind == "sale" and x.destination == "brokerage" for x in sale_moments),
            "taxable_rate": taxable_rate_m * 12,
            "ira_rate": ira_growth_rate,
            "cash_rate_early": cash_savings_rate_early,
            "cash_rate_late": cash_savings_rate_late,
            "cash_cutover": today + relativedelta(months=cash_savings_cutover_month),
            "cash_reserve_months": cash_reserve_months,
            "surplus_rate": surplus_investment_rate,
            "has_real_estate": (re_primary_start + re_secondary_start + re_income_start) > 0,
            "has_sales": bool(sales_by_month) or bool(miami_sale_month) or sauvie_sale_enabled,
            "re_rate": re_appreciation_rate,
            "spending_slow": spending_phase_slow,
            "spending_floor": spending_phase_floor,
            "spending_slow_age": spending_phase_slow_age,
            "spending_floor_age": spending_phase_floor_age,
            "healthcare_monthly": healthcare_monthly,
            "medicare_age": medicare_age,
            "ss_monthly": ss_amount,
            "ss_age": ss_claim_age,
            "has_rental": any(src.income_type.value == "rental" for src in sources),
            "occupancy": rental_occupancy_rate,
            "has_events": bool(cf_by_month),
            "taxes_on": taxes_on,
            "tax_status": tax_status,
            "tax_state": tax_state,
            "tax_flat_state": float(tax_cfg.get("state_tax_rate") or 0),
            "withheld": withheld,
        })

        return WealthPoolProjection(
            points=points,
            events=chart_events,
            cash_zero_month=cash_zero_month,
            total_at_end=round(cash + max(0, ira_a) + max(0, ira_b) + max(0, rrsp_remaining) + max(0, re_equity) + max(0, illiquid) + max(0, taxable) + max(0, roth), 0),
            sepp_monthly=sepp_monthly,
            sepp_depletes_age=round(sepp_depletes_age, 1) if sepp_depletes_age else None,
            demo_persona=bool((config.custom_assumptions or {}).get("demo_persona")),
            starting_cash=round(starting_cash, 0),
            end_age=end_age,
            money_runs_out_month=money_runs_out_month,
            cash_rule=cash_rule,
            milestones=moments,
            assumptions=assumptions,
            taxes_on=taxes_on,
            tax_years=tax_years,
            health_cover=self._health_cover(config, tax_cfg, tax_status, tax_state, healthcare_monthly, medicare_age),
        )

    @staticmethod
    def _health_cover(
        config: FireConfig, tax_cfg: dict, status: str, state: str | None,
        monthly_cost: float, medicare_age: float,
    ) -> HealthCover:
        """The income limits for free health cover that apply to this household
        (engines/health_cover.py), and when Medicare ends the question."""
        household = health_cover.household_size(tax_cfg, status)
        dob = config.date_of_birth
        medicare = dob + relativedelta(months=round(medicare_age * 12)) if dob else None
        return HealthCover(
            household=household,
            guideline=health_cover.poverty_guideline(household),
            guideline_year=health_cover.GUIDELINE_YEAR,
            state=health_cover.known_state(state),
            limits=[HealthCoverLimit(**lim) for lim in health_cover.cover_limits(state, household)],
            medicare_from=medicare.strftime("%Y-%m") if medicare else None,
            monthly_cost=monthly_cost,
        )

    async def projection_inputs(
        self,
        scenario_id: uuid_mod.UUID | None = None,
        base_only: bool = False,
    ) -> list[ProjectionInput]:
        """The dollar figures project_wealth_pools starts from, each marked live (read
        from the synced accounts, with the day it last changed) or typed (in the plan)."""
        config = (await self.get_effective_config(scenario_id=scenario_id, base_only=True)
                  if base_only else await self.get_effective_config(scenario_id=scenario_id))
        ca = config.custom_assumptions or {}
        today = date.today()
        accounts = list((await self.db.execute(
            select(Account).where(Account.include_in_net_worth == True)
        )).scalars().all())
        changed = await balance_changed_on(self.db, [a.id for a in accounts])
        out: list[ProjectionInput] = []

        def in_roles(roles) -> list[Account]:
            return [a for a in accounts if (a.fire_role or "").lower().strip() in roles]

        def live(key: str, label: str, accts: list[Account], value: float, detail: str = "") -> None:
            on = latest(changed.get(a.id) for a in accts)
            out.append(ProjectionInput(key=key, label=label, value=round(value), source="live", detail=detail,
                                       accounts=[a.name for a in accts], changed_on=on.isoformat() if on else None))

        def typed(key: str, label: str, value: float, detail: str = "", unit: str = "") -> None:
            out.append(ProjectionInput(key=key, label=label, value=round(value), source="typed", detail=detail, unit=unit))

        cash = in_roles(LIQUID_ROLES)
        live("cash", "Cash", cash, (await self._compute_net_worth_breakdown()).liquid)
        brokerage = float((ca.get("taxable_pool") or {}).get("starting_balance") or 0)
        if brokerage:
            typed("brokerage", "Brokerage", brokerage)

        sepp, rrsp, roth = (ca.get(k) or {} for k in ("sepp", "rrsp", "roth_pool"))
        for key, label, cfg, typed_value, keep, note in (
            ("iras", "IRAs and 401(k)", sepp,
             float(sepp.get("ira_a_balance") or 0) + float(sepp.get("ira_b_balance") or 0), 1.0, ""),
            ("rrif", "RRSP, paid out as a RRIF", rrsp, float(rrsp.get("total_available") or 0),
             1 - float(rrsp.get("withholding_rate") or 0), "After the tax withheld on the way out."),
            ("roth", "Roth IRA", roth, float(roth.get("starting_balance") or 0), 1.0, ""),
        ):
            balance = live_pool_balance(cfg, accounts)
            if balance is not None:
                live(key, label, in_roles(roles_of(cfg)), balance * keep, note if keep != 1 else "")
            elif typed_value:
                typed(key, label, typed_value)

        sales = [s for s in ca.get("property_sales") or [] if isinstance(s, dict)]
        resolved = live_sale_entries(sales, accounts)
        for stored, s in zip(sales, resolved):
            if is_closed(s):
                continue
            name = str(s.get("key", "home")).replace("_", " ").title()
            homes = [a for a in in_roles(roles_of(stored)) if a.is_asset]
            loans = [a for a in in_roles(roles_of(stored)) if not a.is_asset]
            loan = float(s.get("current_mortgage_balance") or 0)
            for key, label, accts, value in (
                ("home", f"{name}, value", homes, float(s.get("value") or 0)),
                ("loan", f"{name}, loan", loans, loan),
            ):
                if accts:
                    live(f"{key}_{s.get('key')}", label, accts, value)
                elif value:
                    typed(f"{key}_{s.get('key')}", label, value)
        if private := in_roles(ILLIQUID_ROLES):
            live("private", "Private investments", private,
                 sum(a.current_balance if a.is_asset else -a.current_balance for a in private) / 100,
                 "Can't be spent until an event below pays out.")

        budget = _cents_to_dollars(await self._get_annual_spending(config)) / 12
        if config.target_annual_spending:
            typed("budget", "Monthly budget", budget, unit="month")
        else:
            out.append(ProjectionInput(key="budget", label="Monthly budget", value=round(budget), source="live",
                                       detail="Your average over the last 12 months.", unit="month"))
        for s in resolved:
            if not is_closed(s) and not s.get("in_base_burn", True) and s.get("monthly_cost"):
                typed(f"carry_{s.get('key')}", f"{str(s.get('key', 'home')).replace('_', ' ').title()}, on top of the budget",
                      float(s["monthly_cost"]), unit="month")
        if config.healthcare_monthly_cost:
            typed("health", "Health insurance", _cents_to_dollars(config.healthcare_monthly_cost), unit="month")
        if config.social_security_monthly:
            typed("social_security", "Social Security", _cents_to_dollars(config.social_security_monthly),
                  f"From {config.social_security_start_age or 67:g}.", unit="month")
        for cf in sorted(await self._get_cashflow_events(), key=lambda e: e.date):
            if sale_event_suppressed(cf, resolved) or not event_occurrence_dates(cf, today, date(today.year + 60, 1, 1)):
                continue
            odds = cf.probability if cf.probability is not None else 1.0
            sign = 1 if cf.event_type == "income" else -1
            detail = f"{'From' if cf.is_recurring else 'In'} {_fmt_month(max(cf.date, today))}"
            if odds < 1:
                detail += f", counted at {odds:.0%} of {_fmt_usd(event_amount_cents(cf) / 100)}"
            value = sign * odds * event_amount_cents(cf) / 100
            unit = {"quarterly": "quarter", "annual": "year"}.get(cf.recurrence or "", "month") if cf.is_recurring else ""
            linked = [a for a in accounts if follows_account(cf) and a.id == cf.linked_account_id]
            if linked:
                live(f"event_{cf.id}", cf.name, linked, value, detail + ".")
            else:
                typed(f"event_{cf.id}", cf.name, value, detail + ".", unit=unit)
        return out

    async def paid_until(
        self,
        scenario_id: uuid_mod.UUID | None = None,
        spending_override_cents: int | None = None,
        base_only: bool = False,
        taxes: bool | None = None,
    ) -> PaidUntil:
        """The age the plan's bills are paid until, with savings growing at a cautious
        rate every year (projection.cautious_growth, default 3.5% after inflation: about
        what the worst 36 years since 1928 gave 70% US stocks and 30% bonds).

        The same engine, run to PAID_UNTIL_HORIZON at that one rate. Paid means cash
        never ends a month below zero from there on for good: a stretch before 59½ that
        recovers is counted in `short_months`, not taken as the end.
        """
        config = (await self.get_effective_config(scenario_id=scenario_id, base_only=True)
                  if base_only else await self.get_effective_config(scenario_id=scenario_id))
        rate = ((config.custom_assumptions or {}).get("projection") or {}).get("cautious_growth")
        rate = DEFAULT_CAUTIOUS_GROWTH if rate is None else float(rate)
        run = await self.project_wealth_pools(
            end_age=PAID_UNTIL_HORIZON, bridge_months=12 * PAID_UNTIL_HORIZON, scenario_id=scenario_id,
            spending_override_cents=spending_override_cents, base_only=base_only,
            taxes=taxes, growth=rate,
        )
        if not run.points:
            return PaidUntil(growth=rate, taxes_on=run.taxes_on)
        short = [p.month for p in run.points if p.cash < -1]
        # The stretch still open when the run stops is where the bills stop being paid.
        last = run.points[-1].month
        end = last if short and short[-1] == last else None
        while end is not None and end - 1 in set(short):
            end -= 1
        if end is None:
            end = run.money_runs_out_month
        by_month = {p.month: p for p in run.points}
        at = by_month.get(end) if end is not None else None
        return PaidUntil(
            age=at.age if at else None, date=at.date[:7] if at else None,
            horizon_age=PAID_UNTIL_HORIZON, growth=rate, taxes_on=run.taxes_on,
            short_months=sum(1 for m in short if end is None or m < end),
        )

    async def project_wealth_pools_for_scenario(
        self, scenario_id: uuid_mod.UUID, end_age: int = 82, bridge_months: int = 0
    ) -> WealthPoolProjection:
        """Run wealth pool projection with a specific scenario (without activating it)."""
        return await self.project_wealth_pools(
            end_age=end_age, bridge_months=bridge_months, scenario_id=scenario_id,
        )

    async def compute_bridge_status(self) -> BridgeStatus:
        """Compute bridge period cash flow: income vs burn, runway, upcoming events."""
        config = await self.get_effective_config()
        breakdown = await self._compute_net_worth_breakdown()
        sources = await self._get_income_sources()
        cashflow_events = await self._get_cashflow_events()
        annual_spending_cents = await self._get_annual_spending(config)
        today = date.today()

        monthly_burn = annual_spending_cents / 12.0 / 100.0

        # Recurring cashflow events active THIS month are part of the "now"
        # snapshot (fire-master#17): income events join the streams (temp when
        # they carry an end_date), expense events add to burn — same layering
        # the Runway page applies on top of trailing burn. One-offs stay in
        # upcoming_events; a flat runway division has no place for a lump.
        active_recurring = [
            (cf, amt) for cf, amt in self._recurring_events_active_now(cashflow_events, today)
        ]
        for cf, amt in active_recurring:
            if amt < 0:
                monthly_burn += -amt

        # Same month-0 outflow as project_wealth_pools: pre-Medicare healthcare,
        # and the carrying cost of held properties that sit OUTSIDE the budget
        # (property_sales in_base_burn: false). Without them this card disagreed
        # with the engine's own chart by exactly those lines.
        ca = config.custom_assumptions or {}
        if config.healthcare_monthly_cost and self._compute_age(config, today) < (config.medicare_start_age or 65):
            monthly_burn += _cents_to_dollars(config.healthcare_monthly_cost)
        # One rule with the pool engine and the FIRE number (plan_property_lines): a
        # home carried on top adds its cost while held; a home ALREADY sold (closed, or
        # its sale month reached) takes its in-budget cost off and puts any rent on.
        # This card used to keep charging for a sold home.
        property_sales = [s for s in (ca.get("property_sales") or []) if isinstance(s, dict)]
        prop_spend_now, _prop_income_now = plan_property_lines(
            property_sales, 0, today, ca.get("rental_occupancy_rate", 1.0))
        monthly_burn += prop_spend_now

        # SEPP/RRSP from config (inactive unless configured)
        sepp_cfg = (config.custom_assumptions or {}).get("sepp", {})
        rrsp_cfg = (config.custom_assumptions or {}).get("rrsp", {})
        # LEGACY ("miami_sale") — superseded by property_sales; read for author back-compat.
        miami_cfg = (config.custom_assumptions or {}).get("miami_sale", {})
        sepp_monthly = sepp_cfg.get("sepp_monthly", 0)
        sepp_start_month = resolve_month_offset(sepp_cfg, "start_date", "sepp_start_month", today)
        rrsp_monthly = rrsp_cfg.get("monthly_net", 0)
        rrsp_start_month = resolve_month_offset(rrsp_cfg, "start_date", "start_month", today)

        miami_monthly_cost = miami_cfg.get("monthly_cost", 0)
        miami_post_rent = miami_cfg.get("post_sale_rent", 0)
        miami_rental_lost = miami_cfg.get("rental_income_lost", 0)
        # Generic path: the primary property's own property_sales entry.
        primary_sale = next(
            (s for s in property_sales
             if s.get("re_bucket") in ("primary", "miami")),  # "miami" = legacy alias
            None,
        )
        if primary_sale is not None:
            miami_monthly_cost = float(primary_sale.get("monthly_cost", 0) or 0)
            miami_post_rent = float(primary_sale.get("post_sale_rent", 0) or 0)
            occ = (ca.get("rental_occupancy_rate", 1.0) if primary_sale.get("occupancy_adjusted") else 1.0)
            miami_rental_lost = float(primary_sale.get("monthly_income", 0) or 0) * occ

        # Income streams — split ongoing vs temporary
        streams: list[IncomeStream] = []
        ongoing_income = 0.0
        temp_income = 0.0
        colors = ["#00d4aa", "#06b6d4", "#ffc04d", "#f97316", "#ec4899"]
        ci = 0
        for src in sources:
            if src.income_type.value in ("salary", "bonus", "side_hustle"):
                continue
            if src.start_date and today < src.start_date:
                continue
            if src.end_date and today > src.end_date:
                continue
            mo = src.annual_amount / 12.0 / 100.0
            is_temp = src.end_date is not None
            label = f"{src.name} (temp)" if is_temp else src.name
            streams.append(IncomeStream(label=label, monthly=round(mo, 0), color=colors[ci % len(colors)]))
            if is_temp:
                temp_income += mo
            else:
                ongoing_income += mo
            ci += 1
        for cf, amt in active_recurring:
            if amt <= 0:
                continue
            is_temp = cf.end_date is not None
            label = f"{cf.name} (temp)" if is_temp else cf.name
            streams.append(IncomeStream(label=label, monthly=round(amt, 0), color=colors[ci % len(colors)]))
            if is_temp:
                temp_income += amt
            else:
                ongoing_income += amt
            ci += 1

        # IRA streams (if started)
        ira_total = 0.0
        months_elapsed = 0  # from model start — approximate as 0 for "now"
        if sepp_monthly and sepp_start_month <= months_elapsed:
            ira_total += sepp_monthly
            streams.append(IncomeStream(label="72(t) SEPP", monthly=sepp_monthly, color="#8b5cf6"))
        if rrsp_monthly and rrsp_start_month <= months_elapsed:
            ira_total += rrsp_monthly
            streams.append(IncomeStream(label="RRSP drawdown", monthly=rrsp_monthly, color="#4d8eff"))

        # Runway uses only ongoing income — temporary sources end soon
        income_total = ongoing_income + temp_income
        deficit = monthly_burn - ongoing_income - ira_total
        cash = breakdown.liquid
        runway = int(cash / deficit) if deficit > 0 else None

        # Post-sale comparison (LEGACY single-property model: burn after selling the
        # primary property and switching to rent, with SEPP/RRSP draws running)
        # Only meaningful while a primary-property sale is still AHEAD. Sold already
        # (or never planned): the burn above is the after-sale burn, so nothing more
        # comes off and the page drops the comparison.
        if primary_sale is not None:
            _offset = sale_offset(primary_sale, today)
            primary_sale_ahead = _offset is not None and _offset > 0
        else:
            primary_sale_ahead = bool(miami_cfg)
        if primary_sale_ahead:
            post_sale_burn = monthly_burn - miami_monthly_cost + miami_post_rent
            post_sale_income = income_total - miami_rental_lost + sepp_monthly + rrsp_monthly
        else:
            post_sale_burn = monthly_burn
            post_sale_income = income_total + sepp_monthly + rrsp_monthly
        post_sale_deficit = post_sale_burn - post_sale_income

        # Upcoming cashflow events
        cf_result = await self.db.execute(
            select(CashflowEvent).where(
                CashflowEvent.status.in_(["planned", "confirmed"]),
                CashflowEvent.date >= today,
                CashflowEvent.is_recurring == False,
            ).order_by(CashflowEvent.date).limit(6)
        )
        upcoming = []
        upcoming_events = list(cf_result.scalars().all())
        await attach_live_event_amounts(self.db, upcoming_events)
        for cf in upcoming_events:
            amt = event_amount_cents(cf) / 100.0 * cf.probability
            if cf.event_type == "expense":
                amt = -amt
            upcoming.append(UpcomingEvent(
                name=cf.name,
                date=cf.date.isoformat(),
                amount=round(amt, 0),
                event_type=cf.event_type,
            ))

        return BridgeStatus(
            cash_balance=round(cash, 0),
            monthly_burn=round(monthly_burn, 0),
            monthly_income_total=round(income_total, 0),
            monthly_ira_total=round(ira_total, 0),
            monthly_deficit=round(deficit, 0),
            cash_runway_months=runway,
            income_streams=streams,
            post_sale_burn=round(post_sale_burn, 0),
            post_sale_income_total=round(post_sale_income, 0),
            post_sale_deficit=round(post_sale_deficit, 0),
            primary_sale_ahead=primary_sale_ahead,
            upcoming_events=upcoming,
        )
