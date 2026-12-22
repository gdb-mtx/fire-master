"""One year's income tax (engines/withdrawal_tax.py), against figures worked by hand
from the published 2026 tables. Joint return unless a test says otherwise."""

import pytest

from app.engines.withdrawal_tax import JOINT, YearIncome, taxable_social_security, year_tax


def _tax(status=JOINT, state=None, **kw):
    options = {k: kw.pop(k) for k in ("flat_state_rate", "over_65", "years_ahead", "inflation") if k in kw}
    return year_tax(YearIncome(**kw), status=status, state=state, **options)


def test_nothing_in_nothing_out():
    t = _tax(state="OR")
    assert t.federal == t.state == t.total == 0


def test_ira_withdrawals_are_ordinary_income():
    # 100,000 − 32,200 = 67,800: 24,800 at 10% + 43,000 at 12%
    assert _tax(pretax=100_000).federal == pytest.approx(2_480 + 5_160)
    assert _tax(pretax=32_200).federal == 0  # all inside the deduction


def test_single_uses_its_own_tables():
    # 40,000 − 16,100 = 23,900: 12,400 at 10% + 11,500 at 12%
    assert _tax(status="single", pretax=40_000).federal == pytest.approx(1_240 + 1_380)


def test_over_65_deducts_more():
    assert _tax(pretax=100_000).federal - _tax(pretax=100_000, over_65=True).federal == pytest.approx(1_650 * 0.12)


# ── Gains ────────────────────────────────────────────────────────────────────

def test_gains_are_free_until_the_line():
    assert _tax(gains=100_000).federal == 0  # 67,800 after the deduction, under 98,900
    # 82,200 ordinary → 50,000 taxable; 60,000 of gains: 48,900 free, 11,100 at 15%
    t = _tax(pretax=82_200, gains=60_000)
    assert t.federal == pytest.approx(2_480 + 25_200 * 0.12 + 11_100 * 0.15)


# ── Social Security ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("benefit, other, taxed", [
    (24_000, 10_000, 0),           # 22,000 provisional, under 32,000
    (24_000, 24_000, 2_000),       # 36,000: half of the 4,000 over the first line
    (24_000, 100_000, 20_400),     # 85% of the benefit is the most
])
def test_how_much_social_security_is_taxed(benefit, other, taxed):
    assert taxable_social_security(benefit, other, JOINT) == pytest.approx(taxed)


def test_the_social_security_lines_shrink_with_inflation():
    # The brackets are indexed and stay put; the 32,000 line is not. At 3% for 20
    # years it is worth 17,718, so the same income taxes some of the benefit.
    now = _tax(social_security=24_000, pretax=15_000)
    later = _tax(social_security=24_000, pretax=15_000, years_ahead=20, inflation=0.03)
    assert now.taxable_social_security == 0
    assert later.taxable_social_security > 4_000


# ── Tax withheld abroad ──────────────────────────────────────────────────────

def test_foreign_tax_is_credited_up_to_the_us_tax_on_that_income():
    # 80,000 of ordinary income, 20,000 of it foreign: US tax 24,800×10% + 23,000×12% = 5,240,
    # a quarter of it (1,310) on the foreign part. 3,000 withheld buys 1,310, not 3,000.
    plain = _tax(pretax=80_000)
    credited = _tax(pretax=60_000, foreign_pension=20_000, foreign_withheld=3_000)
    assert plain.federal == pytest.approx(5_240)
    assert credited.federal == pytest.approx(5_240 - 1_310)
    # With no US tax there is nothing to credit against, and nothing comes back.
    assert _tax(foreign_pension=20_000, foreign_withheld=3_000).federal == 0


# ── States ───────────────────────────────────────────────────────────────────

def test_oregon_has_its_own_schedule():
    # Federal 7,640 is subtracted: 100,000 − 5,800 − 7,640 = 86,560.
    # 9,100×4.75% + 13,700×6.75% + 63,760×8.75% − two 260 credits
    t = _tax(state="OR", pretax=100_000)
    assert t.state == pytest.approx(432.25 + 924.75 + 5_579 - 520)


def test_the_published_oregon_example():
    # Publication OR-ESTIMATE 2026: tax on 68,000 of joint taxable income is 5,312.
    from app.engines.withdrawal_tax import STATES, _by_bracket
    assert round(_by_bracket(68_000, STATES["OR"].brackets[JOINT])) == 5_312


def test_oregon_leaves_social_security_alone_but_taxes_gains():
    assert _tax(state="OR", social_security=40_000).state == 0
    assert _tax(state="OR", gains=60_000).state > 3_000  # federal owes nothing on these


def test_any_other_state_pays_its_flat_rate():
    # 67,800 of federal taxable income at 4.5%
    assert _tax(state="UT", flat_state_rate=4.5, pretax=100_000).state == pytest.approx(3_051)
    assert _tax(state="FL", pretax=100_000).state == 0
