"""Income limits for free health cover before Medicare.

Pure functions, no database. A limit is a percentage of the federal poverty
guideline for the household's size. The guideline is the one Tax Planning uses
(tax_engine), so the two can't drift apart.

Everything is in today's dollars. The guidelines rise with prices every year, so
today's limits are the right real-terms ones for every later year.

Sources:
- Guidelines: HHS, 91 FR 1797 (Jan 15 2026), the 48 contiguous states and DC.
- Medicaid for adults: 133% of the guideline plus a 5-point disregard, 138% in all,
  checked against the current month's income (42 CFR 435.603(h)). Not every state
  covers adults up to it.
- Oregon: Oregon Health Plan to 138%, by the month; OHP Bridge to 200%, by the year
  (Oregon Health Authority, chart HIM-5063, valid Nov 2026 to Feb 2027).

Left out, on purpose: Alaska's and Hawaii's higher guidelines, the tax credits on a
private plan above these limits, and every state's own programme but Oregon's.
"""

from dataclasses import dataclass

from app.engines.tax_engine import FPL_BASE, FPL_PER_PERSON
from app.engines.withdrawal_tax import JOINT

GUIDELINE_YEAR = 2026


@dataclass(frozen=True)
class CoverLimit:
    """One programme's income limit, as a share of the poverty guideline."""
    key: str  # "medicaid" | "bridge"
    name: str
    percent: float
    tested: str  # the income it looks at: one "month" or the whole "year"


MEDICAID = CoverLimit("medicaid", "Medicaid", 138.0, "month")

# States with their own names or a second, higher limit. Lowest limit first.
STATES: dict[str, tuple[CoverLimit, ...]] = {
    "OR": (
        CoverLimit("medicaid", "Oregon Health Plan", 138.0, "month"),
        CoverLimit("bridge", "OHP Bridge", 200.0, "year"),
    ),
}


def poverty_guideline(household: int) -> float:
    """The federal poverty guideline for a household of that size, dollars a year."""
    return float(FPL_BASE + FPL_PER_PERSON * (max(1, int(household)) - 1))


def household_size(tax_cfg: dict, status: str) -> int:
    """People the limits are for: `tax.household_size`, and never fewer than the two
    on a joint return (the setting's default of 1 predates this)."""
    typed = int(tax_cfg.get("household_size") or 1)
    return max(typed, 2 if status == JOINT else 1)


def known_state(state: str | None) -> str | None:
    """The state code when it has its own limits here; None for the general one."""
    code = (state or "").upper()
    return code if code in STATES else None


def cover_limits(state: str | None, household: int) -> list[dict]:
    """Each limit in dollars for this household, lowest first: a year and a month."""
    base = poverty_guideline(household)
    return [
        {
            "key": lim.key, "name": lim.name, "percent": lim.percent, "tested": lim.tested,
            "yearly": float(round(base * lim.percent / 100)),
            "monthly": float(round(base * lim.percent / 100 / 12)),
        }
        for lim in STATES.get((state or "").upper(), (MEDICAID,))
    ]
