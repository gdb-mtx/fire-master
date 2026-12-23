export interface FireConfig {
  id: string;
  date_of_birth: string | null;
  target_retirement_age: number | null;
  target_retirement_date: string | null;
  life_expectancy: number;
  fire_variant: string;
  safe_withdrawal_rate: number;
  expected_annual_return: number;
  expected_inflation_rate: number;
  target_annual_spending: number | null;
  social_security_monthly: number | null;
  social_security_start_age: number;
  pension_monthly: number | null;
  pension_start_age: number | null;
  healthcare_monthly_cost: number | null;
  medicare_start_age: number;
  rmd_start_age: number;
  state_tax_rate: number | null;
  federal_marginal_rate: number | null;
  notes: string | null;
  custom_assumptions: Record<string, unknown> | null;
  updated_at: string | null;
}

export interface IncomeSource {
  id: string;
  name: string;
  income_type: string;
  annual_amount_cents: number;
  annual_amount: number;
  monthly_amount: number;
  frequency: string;
  start_date: string | null;
  end_date: string | null;
  growth_rate: number | null;
  is_taxable: boolean;
  tax_treatment: string | null;
  is_active: boolean;
  linked_account_id: string | null;
  notes: string | null;
  custom_data: Record<string, unknown> | null;
}

export interface IncomeSummary {
  sources: IncomeSource[];
  total_annual_cents: number;
  total_annual: number;
  total_monthly_cents: number;
  by_type: Record<string, number>;
}

export interface Goal {
  id: string;
  name: string;
  goal_type: string;
  target_value: number | null;
  target_percentage: number | null;
  target_date: string | null;
  current_value: number | null;
  current_percentage: number | null;
  progress_pct: number | null;
  status: string;
  metric_query: Record<string, unknown> | null;
  notes: string | null;
}

export interface NetWorthBreakdown {
  liquid: number;
  retirement: number;
  real_estate_equity: number;
  illiquid_private: number;
  other: number;
}

export interface FireNumber {
  fire_number: number;
  annual_spending: number;
  safe_withdrawal_rate: number;
  current_net_worth: number;
  gap: number;
  progress_pct: number;
  accessible_net_worth: number | null;
  accessible_progress_pct: number | null;
  net_worth_breakdown: NetWorthBreakdown | null;
  /** How it was built: shortfalls from from_age to horizon_age, discounted at this real rate. */
  discount_rate_pct?: number | null;
  horizon_age?: number | null;
  from_age?: number | null;
}

export interface ProjectionPoint {
  date: string;
  age: number;
  net_worth: number;
  income: number;
  spending: number;
  savings: number;
  phase: "accumulation" | "retirement";
}

export interface LifetimeProjection {
  points: ProjectionPoint[];
  scenario: string;
  retirement_date: string | null;
  retirement_age: number | null;
  net_worth_at_retirement: number;
  net_worth_at_end: number;
  lowest_net_worth: number;
  money_lasts: boolean;
}

export interface RetirementTimeline {
  conservative: LifetimeProjection;
  moderate: LifetimeProjection;
  optimistic: LifetimeProjection;
  projected_retirement_date: string | null;
  months_remaining: number | null;
  on_track: boolean;
}

export interface SpendingSensitivityPoint {
  monthly_spending: number;
  total_at_end: number;
  cash_zero_month: number | null;
  paid_until?: PaidUntil | null;
}

export interface PropertyCostLine {
  label: string;
  monthly_cost: number;
  mortgage_pi: number;
  /** true: inside target spending (removed at sale); false: added on top while held */
  in_budget: boolean;
  post_sale_rent: number;
  /** no sale date: kept for good, its carrying cost never ends */
  held?: boolean;
  /** already sold: its cost is off (and any rent on) from today */
  closed?: boolean;
}

export interface SpendingBreakdown {
  primary_property_all_in: number;
  primary_property_pi: number;
  income_property_cost: number;
  secondary_property_cost: number;
  non_housing: number;
  post_sale_rent: number;
  /** property_sales configs: one line per property; empty for legacy configs */
  properties?: PropertyCostLine[];
  outside_budget_monthly?: number;
  /** closed sales: minus each sold home's in-budget cost, plus its rent after */
  sold_adjustment_monthly?: number;
}

export interface SpendingSensitivity {
  current_monthly: number;
  base_monthly: number;
  healthcare_monthly: number;
  breakdown: SpendingBreakdown;
  points: SpendingSensitivityPoint[];
}

export interface ReadinessBreakdown {
  savings_progress: number;
  savings_rate: number;
  income_stability: number;
  expense_stability: number;
  healthcare_plan: number;
  emergency_fund: number;
  goal_progress: number;
}

export interface Readiness {
  score: number;
  breakdown: ReadinessBreakdown;
  fire_number: number;
  current_net_worth: number;
  progress_pct: number;
}

export interface ScenarioInput {
  savings_rate_change?: number;
  income_change?: number;
  spending_change?: number;
  spending_category_changes?: Record<string, number>;
  return_rate_override?: number;
  one_time_windfall?: number;
  one_time_expense?: number;
  retirement_age_override?: number;
  life_expectancy_override?: number;
  swr_override?: number;
}

export interface ScenarioComparison {
  base: LifetimeProjection;
  scenario: LifetimeProjection;
  retirement_date_delta_days: number | null;
  net_worth_at_retirement_delta: number;
  net_worth_at_end_delta: number;
  money_lasts_change: "unchanged" | "now_lasts" | "no_longer_lasts";
}

export interface WealthPoolPoint {
  date: string;
  age: number;
  cash: number;
  ira_sepp: number;
  ira_growth: number;
  rrsp: number;
  real_estate: number;
  illiquid: number;
  taxable: number;
  taxable_draw?: number;
  roth?: number; // Roth / tax-free pool (custom_assumptions.roth_pool), drawn last
  roth_draw?: number;
  total: number;
  income: number;
  expenses: number;
  ira_draw: number; // SEPP + IRA-B gap draw + any forced RMD
  rmd_redeposit?: number; // part of ira_draw redeposited to taxable by an RMD (never reaches cash)
  rrsp_draw: number;
  cash_interest: number;
  month: number | null;
  event: string | null;
  // Reporting split of the month (Oct 2026 redesign). Display identity:
  // expenses + event_expense + Δcash + cash_invested = regular income + recurring
  // events + cash_interest + ss_income + one_time_income + withdrawals.
  ss_income?: number;
  event_income?: number; // positive events + one-off lumps into cash (inside `income`)
  event_expense?: number; // negative events + lumps out of cash, as a positive number
  one_time_income?: number; // the non-recurring part of event_income
  sepp_draw?: number; // the 72(t) payment inside ira_draw
  cash_cushion?: number; // cash target this month; 0 when no cushion is set
  cash_invested?: number; // cash above the cushion moved to the brokerage
  tax_paid?: number; // last year's income tax, paid this month (April); inside event_expense
}

/** One calendar year's income tax and what it was on. Paid the April after. */
export interface ProjectionTaxYear {
  year: number;
  federal: number;
  state: number;
  total: number;
  pretax_withdrawals: number;
  rrif: number;
  social_security: number;
  gains: number;
  interest: number;
  // For the health-cover section (Dec 2026)
  other?: number; // other taxed income (a pension, an annuity); never rent
  taxed_social_security?: number;
  foreign_tax_credit?: number; // tax withheld abroad that came off the federal bill
  home_sale_gains?: number; // profit on a home sold this year
  counted_income?: number; // what a health programme counts for the year
}

/** One programme's income limit for this household, in today's dollars. */
export interface HealthCoverLimit {
  key: string; // "medicaid" | "bridge"
  name: string;
  percent: number; // of the federal poverty guideline
  yearly: number;
  monthly: number;
  tested: "month" | "year"; // the income it looks at
}

/** Income limits for free health cover before Medicare. */
export interface HealthCover {
  household: number;
  guideline: number; // the federal poverty guideline for that household, a year
  guideline_year: number;
  state: string | null; // a state with its own limits; null = the general Medicaid limit
  limits: HealthCoverLimit[]; // lowest first
  medicare_from: string | null; // "YYYY-MM"
  monthly_cost: number; // what the plan budgets for health insurance a month until then
}

/** One dollar figure the projection starts from, and where it came from. */
export interface ProjectionInput {
  key: string;
  label: string;
  value: number;
  source: "live" | "typed";
  unit: string; // "" = once or a balance; else per "month" | "quarter" | "year"
  detail: string;
  accounts: string[];
  changed_on: string | null; // live: the day the balance last moved
}

/** The age the bills are paid until, at one cautious growth rate for everything. */
export interface PaidUntil {
  age: number | null; // null = past horizon_age
  date: string | null;
  horizon_age: number;
  growth: number;
  taxes_on: boolean;
  short_months: number;
}

export interface ProjectionMilestone {
  month: number;
  age: number;
  kind: "sale" | "draw" | "age" | "money" | "warning";
  label: string;
  amount: number | null;
  destination: "brokerage" | "cash" | null;
}

export interface ProjectionAssumption {
  key: string;
  label: string;
  detail: string;
  value: string;
  kind: "setting" | "rule" | "limit";
  is_default: boolean;
}

export interface CashRule {
  mode: "cushion" | "threshold";
  cushion_months: number | null;
  cushion_floor: number;
  invest_above_cushion: boolean;
  threshold_months: number;
  // Which IRA money can refill cash (projection.open_all_iras_after_59_5)
  open_all_iras?: boolean;
  age_59_5_month?: number; // month offset of 59½ (0 once past)
  ira_a_open_month?: number | null; // the 72(t) account takes extra withdrawals from here; null = never
}

export interface WealthPoolProjection {
  points: WealthPoolPoint[];
  events: { month: number; age: number; label: string; color: string }[];
  cash_zero_month: number | null;
  total_at_end: number;
  sepp_monthly: number;
  sepp_depletes_age: number | null;
  demo_persona?: boolean;
  starting_cash?: number;
  end_age?: number | null;
  money_runs_out_month?: number | null;
  cash_rule?: CashRule | null;
  milestones?: ProjectionMilestone[];
  assumptions?: ProjectionAssumption[];
  taxes_on?: boolean; // income tax on withdrawals (projection.withdrawal_taxes)
  tax_years?: ProjectionTaxYear[];
  health_cover?: HealthCover | null;
  paid_until?: PaidUntil | null;
  inputs?: ProjectionInput[];
}

export interface Milestone {
  age: number;
  date: string;
  label: string;
  description: string;
  financial_impact: string;
  status: "past" | "upcoming" | "distant";
}

export interface MilestonesResponse {
  milestones: Milestone[];
  current_age: number;
  bridge_end_age: number;
  bridge_months_remaining: number;
}

export interface IncomeStream {
  label: string;
  monthly: number;
  color: string;
}

export interface UpcomingEvent {
  name: string;
  date: string;
  amount: number;
  event_type: "income" | "expense";
}

export interface BridgeStatus {
  cash_balance: number;
  monthly_burn: number;
  monthly_income_total: number;
  monthly_ira_total: number;
  monthly_deficit: number;
  cash_runway_months: number | null;
  income_streams: IncomeStream[];
  post_sale_burn: number;
  post_sale_income_total: number;
  post_sale_deficit: number;
  /** false once the primary property is sold or no sale is planned: nothing to compare */
  primary_sale_ahead?: boolean;
  upcoming_events: UpcomingEvent[];
}

export interface FireMetrics {
  fire_number: FireNumber;
  readiness: Readiness;
  timeline: RetirementTimeline | null;
  income_summary: IncomeSummary;
  savings_rate_current: number | null;
  savings_rate_average: number | null;
  net_worth_growth_30d: number | null;
  net_worth_growth_1y: number | null;
  goals: Goal[];
}

export interface FireScenario {
  id: string;
  name: string;
  description: string | null;
  is_active: boolean;
  overrides: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}
