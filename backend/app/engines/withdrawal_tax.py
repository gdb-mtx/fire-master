"""Income tax on one year of retirement: what the pool engine pays each April.

Pure functions, no database. One year's withdrawals, Social Security, gains and
interest go in; federal and state tax come out. The federal tables are the ones
Tax Planning uses (tax_engine), so the two can't drift apart.

Everything is in today's dollars. Brackets and deductions are indexed to
inflation, so today's tables are the right real-terms ones for every later year.
The Social Security thresholds are NOT indexed (they have stood at $32,000 and
$44,000 since 1993), so they shrink in real terms: `years_ahead` and `inflation`
do that.

Sources, tax year 2026:
- Federal brackets and standard deduction: IRS IR-2025-103. Long-term gain limits
  (§3.03) and the over-65 deduction (§4.14): Rev. Proc. 2025-32.
- Oregon brackets, deduction, federal-tax subtraction and exemption credit:
  Publication OR-ESTIMATE 2026 (150-101-026). Oregon doesn't tax Social Security.

Left out, on purpose: the 3.8% investment tax (from $250,000 of income), dividends
inside the brokerage, itemized deductions, the phase-out of Oregon's federal-tax
subtraction (from $250,000), and any state but Oregon beyond a flat rate.
"""

from dataclasses import dataclass

from app.engines.tax_engine import DEFAULT_BRACKETS, DEFAULT_STANDARD_DEDUCTION, LTCG_BRACKETS

JOINT = "married_filing_jointly"

# Extra standard deduction from 65, per person (the engine knows one birth date).
OVER_65 = {JOINT: 1_650.0, "single": 2_050.0}

# Share of Social Security that is taxed: 50% above the first line, 85% above the second.
SS_LINES = {JOINT: (32_000.0, 44_000.0), "single": (25_000.0, 34_000.0)}


@dataclass(frozen=True)
class StateRules:
    """A state with its own schedule: rates up to each line, on income without Social Security."""
    brackets: dict[str, tuple[tuple[float, float], ...]]
    deduction: dict[str, float]
    federal_subtraction: float  # federal tax you may subtract, at most
    credit_per_person: float


STATES: dict[str, StateRules] = {
    "OR": StateRules(
        brackets={
            JOINT: ((9_100, 0.0475), (22_800, 0.0675), (250_000, 0.0875), (float("inf"), 0.099)),
            "single": ((4_550, 0.0475), (11_400, 0.0675), (125_000, 0.0875), (float("inf"), 0.099)),
        },
        deduction={JOINT: 5_800.0, "single": 2_900.0},
        federal_subtraction=8_750.0,
        credit_per_person=260.0,
    ),
}


@dataclass
class YearIncome:
    """One calendar year of taxable flows, in dollars."""
    pretax: float = 0.0  # out of the 401(k) and IRAs, 72(t) and required withdrawals included
    foreign_pension: float = 0.0  # RRSP/RRIF, before what the other country withholds
    foreign_withheld: float = 0.0
    social_security: float = 0.0
    gains: float = 0.0  # the profit part of what was sold from the brokerage
    interest: float = 0.0
    other: float = 0.0  # taxable income sources other than rent


@dataclass(frozen=True)
class YearTax:
    federal: float
    state: float
    taxable_social_security: float
    foreign_credit: float = 0.0  # tax withheld abroad that came off the federal bill

    @property
    def total(self) -> float:
        return self.federal + self.state


def _by_bracket(amount: float, brackets) -> float:
    """Tax on `amount` through (line, rate) steps."""
    tax = floor = 0.0
    for line, rate in brackets:
        if amount <= floor:
            break
        tax += (min(amount, line) - floor) * rate
        floor = line
    return tax


def _steps(table: list[dict]):
    return tuple((b["up_to"], b["rate"]) for b in table)


def taxable_social_security(benefit: float, other_income: float, status: str, deflator: float = 1.0) -> float:
    """How much of the benefit is taxed: none, up to half, or up to 85% (IRC §86)."""
    low, high = (x * deflator for x in SS_LINES.get(status, SS_LINES["single"]))
    provisional = other_income + benefit / 2
    if provisional <= low:
        return 0.0
    if provisional <= high:
        return min(0.5 * (provisional - low), 0.5 * benefit)
    return min(0.85 * benefit, 0.85 * (provisional - high) + min(0.5 * (high - low), 0.5 * benefit))


def scheduled_state_tax(income: float, federal: float, status: str, state: str | None) -> float | None:
    """Tax by a state with its own schedule in STATES; None for every other state.
    `income` is what the state counts (no Social Security), before its deduction."""
    rules = STATES.get((state or "").upper())
    if rules is None:
        return None
    status = status if status in rules.deduction else "single"
    base = income - rules.deduction[status] - min(max(0.0, federal), rules.federal_subtraction)
    people = 2 if status == JOINT else 1
    return max(0.0, _by_bracket(max(0.0, base), rules.brackets[status]) - people * rules.credit_per_person)


def year_tax(
    inc: YearIncome,
    *,
    status: str = "single",
    state: str | None = None,
    flat_state_rate: float = 0.0,
    over_65: bool = False,
    years_ahead: int = 0,
    inflation: float = 0.0,
) -> YearTax:
    """Federal and state income tax on one year.

    `state` with its own schedule in STATES uses it; any other state pays
    `flat_state_rate` (a percent, as in Settings) on federal taxable income.
    """
    status = status if status in DEFAULT_BRACKETS else "single"
    deflator = (1 + inflation) ** -max(0, years_ahead)

    without_ss = inc.pretax + inc.foreign_pension + inc.interest + inc.other
    taxed_ss = taxable_social_security(inc.social_security, without_ss + inc.gains, status, deflator)
    ordinary = without_ss + taxed_ss

    deduction = DEFAULT_STANDARD_DEDUCTION[status] + (OVER_65[status] if over_65 else 0.0)
    taxable = max(0.0, ordinary - deduction)
    taxable_gains = max(0.0, inc.gains - max(0.0, deduction - ordinary))

    federal = _by_bracket(taxable, _steps(DEFAULT_BRACKETS[status]))
    # Credit for tax withheld abroad: at most the US tax on that same income. It
    # never touches the tax on gains.
    foreign_credit = 0.0
    if inc.foreign_withheld > 0 and ordinary > 0:
        foreign_credit = min(inc.foreign_withheld, federal * inc.foreign_pension / ordinary)
        federal -= foreign_credit
    # Gains sit on top of ordinary income in their own brackets.
    gain_steps = _steps(LTCG_BRACKETS[status])
    federal += _by_bracket(taxable + taxable_gains, gain_steps) - _by_bracket(taxable, gain_steps)
    federal = max(0.0, federal)

    state_tax = scheduled_state_tax(without_ss + inc.gains, federal, status, state)
    if state_tax is None:
        state_tax = (taxable + taxable_gains) * max(0.0, flat_state_rate) / 100

    return YearTax(federal=federal, state=state_tax, taxable_social_security=taxed_ss,
                   foreign_credit=foreign_credit)


def state_name(state: str | None) -> str | None:
    """The name of a state with its own schedule here; None for the flat-rate ones."""
    return {"OR": "Oregon"}.get((state or "").upper())
