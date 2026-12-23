"""Tax-planning behavior tests: MAGI, ACA, Roth conversion ladder, withdrawal
sequencing.

These cover the higher-order planners that sit above the bracket primitives
(which test_tax_engine.py already covers). All DB access is mocked; balances
are given in DOLLARS in the helper for readability and converted to cents on
the account mocks.

Documented simplifications (asserted here as intended behavior, not bugs):
- ACA below 100% FPL still gets max subsidy (no Medicaid-gap modeling), and
  cliff_warning only fires on the *approaching* side of the 400% FPL cliff.
- The withdrawal sequencer runs in REAL terms: spending flat, balances at
  the real return ((1.07/1.03)−1 for the persona), brackets frozen at
  today's levels (≈ IRS inflation indexing). Taxes are reported but not
  deducted from balances. Shortfalls draw through the waterfall
  pre-retirement too.
- total_withdrawn excludes cash draws (cash is already-taxed money).
  average_effective_rate = total tax / total GROSS income (income sources +
  all draws), matching each year's effective_rate — fire-master#4 killed the
  old withdrawals-only denominator that could exceed 100%. Per-year
  total_income/after_tax_income DO include cash draws.
"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.engines.tax_engine import (
    DEFAULT_STANDARD_DEDUCTION,
    AccountsByTaxTreatment,
    TaxEngine,
)
from app.models.account import Account
from app.models.enums import AccountType, DataSource, IncomeType

from .conftest import FROZEN_TODAY, _make_fire_config

STD_DED = DEFAULT_STANDARD_DEDUCTION["single"]  # 16,100
CEILING_22 = 105_700  # single-filer 22% bracket ceiling (tax year 2026)
STATE_RATE = 4.4  # persona tax config (CO)
HEALTH = 7_200  # persona health insurance, $600 a month: on top of spending once retired, until Medicare


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def frozen_today_tax():
    """Patch date.today() in the tax engine to 2026-04-14."""
    with patch("app.engines.tax_engine.date") as mock_date:
        mock_date.today.return_value = FROZEN_TODAY
        mock_date.side_effect = lambda *a, **kw: date(*a, **kw)
        yield mock_date


def _acct(dollars: float) -> MagicMock:
    a = MagicMock()
    a.current_balance = round(dollars * 100)
    return a


def _income_source(name: str, itype: IncomeType, annual_dollars: float,
                   start=None, end=None, taxable=True) -> MagicMock:
    s = MagicMock()
    s.name = name
    s.income_type = itype
    s.annual_amount = round(annual_dollars * 100)
    s.start_date = start
    s.end_date = end
    s.is_active = True
    s.growth_rate = None
    s.is_taxable = taxable
    return s


def _make_planning_engine(
    *, deferred=0.0, roth=0.0, taxable=0.0, cash=0.0, income_sources=(),
) -> TaxEngine:
    """TaxEngine with all DB access mocked (balances in DOLLARS)."""
    engine = TaxEngine(db=None)
    grouped = AccountsByTaxTreatment(
        tax_deferred=[_acct(deferred)] if deferred else [],
        tax_free=[_acct(roth)] if roth else [],
        taxable=[_acct(taxable)] if taxable else [],
        already_taxed=[_acct(cash)] if cash else [],
    )
    engine.get_accounts_by_tax_treatment = AsyncMock(return_value=grouped)
    engine._get_active_income_sources = AsyncMock(return_value=list(income_sources))
    return engine


def _patch_config(config):
    """TaxEngine constructs a FireProjectionsEngine internally for config.

    Patches get_effective_config — the engine layer reads the scenario-merged
    config (fire-master#5 follow-up), not the base one.
    """
    return patch(
        "app.engines.fire_projections.FireProjectionsEngine.get_effective_config",
        AsyncMock(return_value=config),
    )


# ---------------------------------------------------------------------------
# MAGI
# ---------------------------------------------------------------------------

class TestComputeMagi:
    def test_sums_all_components(self, tax_engine):
        magi = tax_engine.compute_magi(
            earned_income=50_000, pension=10_000, deferred_withdrawals=20_000,
            roth_conversions=30_000, capital_gains=5_000, rental_income=12_000,
            dividend_income=3_000,
        )
        assert magi == 130_000

    def test_ss_85pct_haircut(self, tax_engine):
        assert tax_engine.compute_magi(social_security=40_000) == pytest.approx(34_000)

    def test_zero_inputs_zero(self, tax_engine):
        assert tax_engine.compute_magi() == 0


# ---------------------------------------------------------------------------
# ACA subsidy eligibility
# ---------------------------------------------------------------------------

class TestACAEligibility:
    def test_household_size_scales_fpl(self, tax_engine):
        # FPL = 15,960 + 5,680 × (n − 1), HHS 2026
        assert tax_engine.compute_aca_eligibility(30_000, household_size=1).fpl == 15_960
        assert tax_engine.compute_aca_eligibility(30_000, household_size=4).fpl == 33_000

    def test_below_150_fpl_max_subsidy(self, tax_engine):
        r = tax_engine.compute_aca_eligibility(20_000, household_size=1, age=55)
        assert r.fpl_percentage < 150
        assert r.estimated_monthly_subsidy == pytest.approx(r.estimated_monthly_premium * 0.95)

    def test_subsidy_tiers_slide(self, tax_engine):
        # Same premium (fixed age), rising MAGI → monotonically non-increasing subsidy
        fpl = 15_960
        subsidies = [
            tax_engine.compute_aca_eligibility(fpl * pct / 100, household_size=1, age=55)
            .estimated_monthly_subsidy
            for pct in (140, 190, 240, 290, 390, 450)
        ]
        assert subsidies == sorted(subsidies, reverse=True)
        assert subsidies[-1] == 0  # above 400% FPL

    def test_at_400_fpl_still_eligible(self, tax_engine):
        r = tax_engine.compute_aca_eligibility(15_960 * 4, household_size=1)
        assert r.subsidy_eligible is True

    def test_above_400_fpl_not_eligible(self, tax_engine):
        r = tax_engine.compute_aca_eligibility(15_960 * 4 + 1, household_size=1)
        assert r.subsidy_eligible is False
        assert r.estimated_monthly_subsidy == 0

    def test_cliff_warning_approaching_side_only(self, tax_engine):
        cliff = 15_960 * 4
        # Just under the cliff → warn
        assert tax_engine.compute_aca_eligibility(cliff - 3_000).cliff_warning is True
        # Over the cliff → no warning (already fallen off)
        assert tax_engine.compute_aca_eligibility(cliff + 1_000).cliff_warning is False
        # Far below → no warning
        assert tax_engine.compute_aca_eligibility(20_000).cliff_warning is False

    def test_premium_age_clamps(self, tax_engine):
        assert tax_engine.compute_aca_eligibility(30_000, age=10).estimated_monthly_premium == 300
        assert tax_engine.compute_aca_eligibility(30_000, age=110).estimated_monthly_premium == 1_200


# ---------------------------------------------------------------------------
# Roth conversion ladder
# ---------------------------------------------------------------------------

class TestRothConversionPlan:
    async def test_no_dob_returns_empty_plan(self, frozen_today_tax):
        config = _make_fire_config(date_of_birth=None)
        engine = _make_planning_engine(deferred=500_000)
        with _patch_config(config):
            plan = await engine.plan_roth_conversions()
        assert plan.years == []
        assert plan.total_converted == 0
        assert "N/A" in plan.conversion_window

    async def test_window_closed_after_ss_start(self, frozen_today_tax):
        # DOB 1953 → SS start (67) was 2020, long before the frozen today.
        config = _make_fire_config(date_of_birth=date(1953, 6, 1))
        engine = _make_planning_engine(deferred=500_000)
        with _patch_config(config):
            plan = await engine.plan_roth_conversions()
        assert plan.years == []
        assert "No conversion window" in plan.conversion_window

    async def test_fills_to_bracket_ceiling(self, base_fire_config, frozen_today_tax):
        """With zero baseline income the conversion absorbs the unused standard
        deduction: converted = ceiling + std_ded, post-deduction taxable lands
        exactly at the 22% ceiling."""
        engine = _make_planning_engine(deferred=2_000_000)
        with _patch_config(base_fire_config):
            plan = await engine.plan_roth_conversions(target_bracket_rate=0.22)
        # Window: retirement (2026-07) → SS start (2040-07) = 14 annual rungs
        assert len(plan.years) == 14
        first = plan.years[0]
        assert first.conversion_amount == pytest.approx(CEILING_22 + STD_DED)
        assert first.total_taxable_income == pytest.approx(CEILING_22)

    async def test_respects_deferred_balance(self, base_fire_config, frozen_today_tax):
        engine = _make_planning_engine(deferred=150_000)
        with _patch_config(base_fire_config):
            plan = await engine.plan_roth_conversions()
        assert plan.total_converted == pytest.approx(150_000)
        assert len(plan.years) == 2  # 121,800 then the 28,200 remainder

    async def test_zero_room_years_skipped(self, base_fire_config, frozen_today_tax):
        # Baseline (rental) income above ceiling + deduction → no room, ever.
        big_rental = _income_source("Rental", IncomeType.RENTAL, 150_000)
        engine = _make_planning_engine(deferred=500_000, income_sources=[big_rental])
        with _patch_config(base_fire_config):
            plan = await engine.plan_roth_conversions(target_bracket_rate=0.22)
        assert plan.years == []
        assert plan.total_converted == 0

    async def test_per_year_tax_is_marginal_delta(self, base_fire_config, frozen_today_tax, tax_engine):
        """Year tax = federal(baseline+conversion−ded) − federal(baseline−ded)
        + state on the conversion, recomputed via the tested primitives."""
        rental = _income_source("Rental", IncomeType.RENTAL, 30_000)
        engine = _make_planning_engine(deferred=2_000_000, income_sources=[rental])
        with _patch_config(base_fire_config):
            plan = await engine.plan_roth_conversions(target_bracket_rate=0.22)
        yr = plan.years[0]
        assert yr.conversion_amount == pytest.approx(CEILING_22 + STD_DED - 30_000)
        fed_with = tax_engine.compute_federal_tax(max(0, 30_000 + yr.conversion_amount - STD_DED)).total_federal_tax
        fed_without = tax_engine.compute_federal_tax(max(0, 30_000 - STD_DED)).total_federal_tax
        expected = fed_with - fed_without + tax_engine.compute_state_tax(yr.conversion_amount, STATE_RATE)
        assert yr.tax_on_conversion == pytest.approx(expected, abs=0.01)

    async def test_savings_uses_config_rmd_rate(self, frozen_today_tax):
        config = _make_fire_config()
        config.custom_assumptions["tax"] = {
            **config.custom_assumptions["tax"],
            "assumed_rmd_marginal_rate": 0.32,
        }
        engine = _make_planning_engine(deferred=300_000)
        with _patch_config(config):
            plan = await engine.plan_roth_conversions()
        assert plan.assumed_rmd_marginal_rate == 0.32
        expected = round(max(0, plan.total_converted * 0.32 - plan.total_tax_paid), 2)
        assert plan.estimated_tax_saved == pytest.approx(expected, abs=0.02)


# ---------------------------------------------------------------------------
# Withdrawal sequencing
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# What the plan draws on: the grouping of accounts by tax treatment, run for real
# ---------------------------------------------------------------------------

def _owned(name, account_type, dollars, role=None, custom_data=None, is_asset=True) -> Account:
    """A real Account row, attached to no session. The grouping reads its type,
    fire_role and custom_data; a bare mock would answer anything."""
    return Account(
        name=name, account_type=account_type, current_balance=round(dollars * 100),
        fire_role=role, custom_data=custom_data, is_asset=is_asset,
        include_in_net_worth=True, source=DataSource.MANUAL,
    )


def _engine_over_accounts(accounts, income_sources=()) -> TaxEngine:
    """TaxEngine whose account query answers with real rows, so the grouping by tax
    treatment runs (every other test in this file replaces it with a ready-made
    grouping). The fake applies the query's own WHERE: assets that count in net worth."""
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [
        a for a in accounts if a.is_asset and a.include_in_net_worth]
    db = AsyncMock()
    db.execute.return_value = rows
    engine = TaxEngine(db=db)
    engine._get_active_income_sources = AsyncMock(return_value=list(income_sources))
    return engine


def _household(roles=True, extra=()) -> list[Account]:
    """A home with a loan, a private holding, savings and a 401(k). No brokerage
    account. roles=False is an install where no fire_role has been set yet."""
    def r(role):
        return role if roles else None
    return [
        _owned("Home", AccountType.REAL_ESTATE, 600_000, r("primary_residence")),
        _owned("Home loan", AccountType.REAL_ESTATE, 250_000, r("primary_mortgage"), is_asset=False),
        _owned("Startup shares", AccountType.PRIVATE, 80_000, r("illiquid_private")),
        _owned("Savings", AccountType.SAVINGS, 120_000, r("cash_reserve")),
        _owned("401(k)", AccountType.FOUR_OH_ONE_K, 500_000, r("retirement_core")),
        *extra,
    ]


def _sixty_a_year():
    """$60,000 a year, nothing else: no health insurance on top, no Social Security yet."""
    return _make_fire_config(target_annual_spending=6_000_000, healthcare_monthly_cost=None)


class TestWhatThePlanDrawsOn:
    @staticmethod
    async def _names(accounts) -> dict[str, list[str]]:
        g = await _engine_over_accounts(accounts).get_accounts_by_tax_treatment()
        return {k: [a.name for a in getattr(g, k)]
                for k in ("tax_deferred", "tax_free", "taxable", "already_taxed", "not_drawn")}

    @pytest.mark.parametrize("roles", [True, False], ids=["roles set", "no roles yet"])
    async def test_a_home_is_not_brokerage_money(self, roles):
        """A home and a private holding were filed as taxable money, to be sold first
        with 40% of each sale taxed as a gain. They are owned, not drawn on."""
        g = await self._names(_household(roles=roles))
        assert g["taxable"] == []
        assert g["not_drawn"] == ["Home", "Startup shares"]
        assert (g["tax_deferred"], g["already_taxed"]) == (["401(k)"], ["Savings"])

    async def test_a_brokerage_account_is_the_only_taxable_money(self):
        g = await self._names(_household(extra=[_owned("Brokerage", AccountType.TAXABLE, 50_000)]))
        assert g["taxable"] == ["Brokerage"]

    @pytest.mark.parametrize("role", ["depreciating", None], ids=["role set", "no role yet"])
    async def test_a_vehicle_is_not_cash(self, role):
        g = await self._names([_owned("Savings", AccountType.SAVINGS, 30_000, "cash_reserve"),
                               _owned("Truck", AccountType.VEHICLE, 40_000, role)])
        assert (g["already_taxed"], g["not_drawn"]) == (["Savings"], ["Truck"])

    async def test_speculative_money_is_not_drawn_but_unmarked_crypto_is_taxable(self):
        """Crypto marked speculative is left alone, as the Retirement projection and the
        Runway leave it. Crypto nobody has marked can be sold any day, so it stays taxable."""
        g = await self._names([_owned("Marked", AccountType.CRYPTO, 200_000, "speculative"),
                               _owned("Unmarked", AccountType.CRYPTO, 200_000)])
        assert (g["not_drawn"], g["taxable"]) == (["Marked"], ["Unmarked"])

    async def test_the_account_override_still_decides(self):
        """custom_data.tax_treatment wins over both the type and the role."""
        g = await self._names([
            _owned("Bond fund", AccountType.TAXABLE, 300_000, custom_data={"tax_treatment": "already_taxed"}),
            _owned("Locked shares", AccountType.TAXABLE, 300_000, custom_data={"tax_treatment": "not_drawn"}),
            _owned("Sellable home", AccountType.REAL_ESTATE, 300_000, "primary_residence", custom_data={"tax_treatment": "taxable"}),
        ])
        assert (g["already_taxed"], g["not_drawn"], g["taxable"]) == (["Bond fund"], ["Locked shares"], ["Sellable home"])


    async def test_bracket_analysis_names_what_is_left_out(self, frozen_today_tax):
        """The taxable group holds brokerage money only. The home (at its value, the
        loan is a debt and was never in any group) and the private holding are
        listed as not drawn, so nothing owned goes missing from the answer."""
        engine = _engine_over_accounts(_household())
        with _patch_config(_sixty_a_year()):
            balances = (await engine.analyze_brackets())["account_balances"]
        assert (balances["taxable"], balances["taxable_accounts"]) == (0, [])
        assert balances["not_drawn"] == pytest.approx(680_000)
        assert [a["name"] for a in balances["not_drawn_accounts"]] == ["Home", "Startup shares"]
        assert balances["tax_deferred"] == pytest.approx(500_000)
        assert balances["already_taxed"] == pytest.approx(120_000)

    async def test_a_bookkeeping_row_is_not_listed_as_owned(self, frozen_today_tax):
        """A "system" row (imported history, say) is no one's asset: it stays out of
        the not-drawn list and its total, and is still never drawn."""
        engine = _engine_over_accounts(_household() + [_owned("History", AccountType.OTHER, 900_000, role="system")])
        with _patch_config(_sixty_a_year()):
            balances = (await engine.analyze_brackets())["account_balances"]
        assert balances["not_drawn"] == pytest.approx(680_000)
        assert "History" not in [a["name"] for a in balances["not_drawn_accounts"]]
        assert balances["already_taxed"] == pytest.approx(120_000)


# ---------------------------------------------------------------------------
# Scenario awareness (fire-master#5 follow-up: the tax planners read the
# EFFECTIVE config and forward an explicit scenario_id, like monte-carlo)
# ---------------------------------------------------------------------------

class TestScenarioAwareness:

    async def test_roth_plan_forwards_scenario_id(self, base_fire_config, frozen_today_tax):
        import uuid

        sid = uuid.uuid4()
        engine = _make_planning_engine(deferred=100_000)
        with _patch_config(base_fire_config) as eff:
            await engine.plan_roth_conversions(scenario_id=sid)
        eff.assert_awaited_once_with(sid)

# ---------------------------------------------------------------------------
# is_taxable gating (fire-master#4)
# ---------------------------------------------------------------------------

class TestIsTaxable:
    """Regression tests for fire-master#4: IncomeSource.is_taxable was
    stored and echoed by the API but never read by the engine layer — every
    active source was taxed by income_type alone."""

    async def test_bracket_analysis_excludes_non_taxable(
        self, base_fire_config, frozen_today_tax,
    ):
        """analyze_brackets had the same hole: non-taxable sources inflated
        gross income, federal tax, FICA, and MAGI."""
        salary = _income_source("Salary (net)", IncomeType.SALARY, 100_000,
                                taxable=False)
        rental = _income_source("Rental", IncomeType.RENTAL, 36_000, taxable=True)
        engine = _make_planning_engine(
            deferred=50_000, income_sources=[salary, rental])
        with _patch_config(base_fire_config):
            result = await engine.analyze_brackets()
        assert result["gross_income"] == pytest.approx(36_000)
        assert result["fica_tax"] == 0
        assert result["aca"]["magi"] == pytest.approx(36_000)


# ---------------------------------------------------------------------------
# Bracket analysis (current-year income proration + MAGI)
# ---------------------------------------------------------------------------

class TestBracketAnalysis:
    async def test_prorates_ended_and_future_sources(self, base_fire_config, frozen_today_tax):
        """Calendar-year day-proration: a salary that ended Mar 31 contributes
        90/365 of its annual amount (not the full year — the old behavior
        overstated headline income); a source starting Nov 1 contributes
        61/365; a dateless source counts in full. MAGI now includes
        NON-earned income too (previously earned-only)."""
        salary = _income_source("Salary (ended)", IncomeType.SALARY, 120_000,
                                end=date(2026, 3, 31))
        rental = _income_source("Rental", IncomeType.RENTAL, 12_000)
        consulting = _income_source("Consulting (starts Nov)", IncomeType.SALARY, 120_000,
                                    start=date(2026, 11, 1))
        engine = _make_planning_engine(
            deferred=100_000, income_sources=[salary, rental, consulting])
        with _patch_config(base_fire_config):
            result = await engine.analyze_brackets()

        expected_salary = 120_000 * 90 / 365   # Jan 1 – Mar 31
        expected_consulting = 120_000 * 61 / 365  # Nov 1 – Dec 31
        expected_gross = expected_salary + 12_000 + expected_consulting
        assert result["gross_income"] == pytest.approx(expected_gross, abs=0.5)
        # FICA only on the prorated EARNED income
        expected_fica = engine.compute_fica(expected_salary + expected_consulting)
        assert result["fica_tax"] == pytest.approx(expected_fica, abs=1.0)
        # MAGI includes the rental (non-earned) income
        assert result["aca"]["magi"] == pytest.approx(expected_gross, abs=0.5)

    async def test_dateless_sources_count_in_full(self, base_fire_config, frozen_today_tax):
        rental = _income_source("Rental", IncomeType.RENTAL, 36_000)
        engine = _make_planning_engine(deferred=50_000, income_sources=[rental])
        with _patch_config(base_fire_config):
            result = await engine.analyze_brackets()
        assert result["gross_income"] == pytest.approx(36_000)
        assert result["fica_tax"] == 0  # nothing earned
