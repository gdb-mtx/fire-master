# Gotchas, by area

The detail behind [CLAUDE.md](../CLAUDE.md): how each part really behaves, and the bugs that taught us.
Read the matching section before you change that area. `fire-master#N` is a GitHub issue.

## Database, seeds and settings

- All monetary values: BIGINT cents in PostgreSQL

- **Enum columns in raw SQL expressions** (`case()`, on-conflict `set_`): never pass a bare enum member as a literal — it binds the lowercase `.value`, but the PG enum labels are member NAMES, and one bad bind aborts the whole transaction (the Aug 4 sync outage). Route through `stmt.excluded.<col>` or an explicitly typed bind, and cover the path in `tests/integration/` — mock tests structurally cannot catch this class.

- `get_settings()` uses `@lru_cache` — restart backend after .env changes

- Uses `bcrypt` directly (not `passlib` — incompatible with bcrypt 5.x)

- Seed scripts upsert (update existing, don't duplicate).

- Demo-seed rows (`scripts/seed_demo.py`) are `source=MANUAL`, `external_id=NULL`, marked `custom_data.demo_seed=true` — invisible to sync/reconcile; `--remove` deletes exactly those

## Monarch sync and accounts

- Use `displayBalance` (not `currentBalance`) for account balances

- Account enrichment fields survive Monarch sync (not overwritten)

- **Accounts Monarch stops returning are orphaned, never deleted** (Oct 24 2026: a re-link left the old rows counted, +~$1.2M net worth). After each `sync_accounts`, every `source=MONARCH` row whose `external_id` is absent from Monarch's live set (deactivated counts as absent; **hidden stays live** — it still exists in Monarch, it just isn't upserted) gets `include_in_net_worth=false` + `custom_data.monarch_orphaned_at` (`_orphan_accounts_stmt`); transactions and enrichment stay, no today-snapshot is written for it. Reappearing clears the flag and `include_in_net_worth` follows Monarch again. Only unflagged rows are touched, so hand re-including an orphan sticks. Guards: MANUAL never matches; `fire_role == "system"` never matches (NULL-safe); a failed fetch raises first; an empty/all-deactivated list skips the pass. `GET /api/accounts` exposes `monarch_orphaned_at`.

- **A Monarch 401 is terminal, never retried.** The session token is an opaque server-side key with no client-readable expiry, so a revocation is only detectable by calling. `MonarchClient.connect()` therefore probes with `get_subscription_details` (cheapest authenticated query) and `_typed_errors` maps 401 -> `MonarchAuthError` / 429 -> `MonarchRateLimitError` on every client method. `run_full_sync` re-raises `MonarchAuthError` past its per-step handlers, `sync_balance_snapshots` stops its per-account loop (partial rows still upserted), and the Celery task skips its retry. This is the Sept 2026 outage: a token revoked ~Sept 6 reported itself as **429 Too Many Requests** because a dead session was swallowed by every handler, fanned out to ~30 rejected calls per pass, and retried 3x — we manufactured our own rate limit and it hid the real 401. Never let an auth failure re-enter the retry path.

- **Reconnecting: `RequireMFAException` does not mean what it says.** `monarchmoney`'s `_multi_factor_authenticate` raises `RequireMFAException("Multi-Factor Auth Required")` for *any* HTTP 403 and swallows body-parse failures (`except Exception: pass`), so a stale TOTP, a CAPTCHA wall (`error_code: CAPTCHA_REQUIRED`, recoverable via the lib's `login_with_cookies()`), and a blocked client all produce the identical message. Try a fresh code on a new 30-second cycle first — that was the fix on Sept 15 2026. To see the real cause, POST to `https://api.monarch.com/auth/login/` directly and print the status + body. Note `monarch_login.py` now uses `getpass`, so password and MFA entry do not echo — it is not frozen.

- Incremental sync look-back = `INCREMENTAL_SYNC_DAYS` (45 days) in `monarch_sync.py`, used by both `sync_transactions` and `reconcile_transactions`. Was 7 days, which silently + permanently dropped any txn that posted >7 days after its date or fell in a >7-day sync gap (no incremental pass ever looks back further). If the stack is offline >45 days, run a backfill (`run_full_sync(full_history=True)`, or `sync_transactions(start_date=...)` for a pure upsert with no delete). Reconcile-delete is scoped to `source=MONARCH` rows only — never touches manual entries.

- Monarch assigns a NEW `external_id` when a pending txn posts (and often refines the merchant name), so the pending row becomes an orphan. `reconcile_transactions` deletes orphans (DB MONARCH rows absent from Monarch's current set for the window) — that's how pending/posted dups get cleaned. **A pure-upsert backfill leaves orphans behind**, so always follow `sync_transactions(start_date=...)` with `reconcile_transactions(start_date=...)`. NB: external_id uniqueness does NOT prevent these dups (two IDs, one real charge); to detect, diff our `external_id`s against Monarch's current set, not by merchant name (spelling drifts).

- Category `is_income`/`is_transfer` derive from Monarch's parent group first (`classify_flags()` in `category_sync.py`), hardcoded name sets are the fallback only — custom-named income categories ("Alice - Paycheck") must count as income (fire-master#11). "Investment" is a transfer by exact name: Monarch files some brokerage buys there under its Financial (spending) group (fire-master#26). Readiness uses the window-AVERAGE savings rate, clamped 0-100; never a single month's point.

- Expense reconciliation vs Monarch intentionally runs higher: tax refunds are not netted against spending (conservative burn rate)

- Uses `monarchmoneycommunity` fork (original `monarchmoney` unmaintained, domain rebrand broke it)

- Celery worker needs `-I app.tasks.sync_tasks` for task autodiscovery

## Properties, the ledger and Monarch tags

How classification works, for users: [PROPERTY_MODULE.md](PROPERTY_MODULE.md).

- Transactions are classified to a property by DB-stored merchant rules (`property_rules`), stamped onto `transactions.property_id/property_category/property_source` by `PropertyPnLEngine.reclassify()` (runs post-sync + on `POST /api/properties/reclassify`).

- `property_source='manual'` = user override; reclassify NEVER touches those (clobber guard). Like account enrichment, the property_* columns survive Monarch re-sync.

- **Rental income can't land on a credit card.** A positive Airbnb-style amount on a credit-card account is a *guest refund* (a trip the owner booked), NOT a host payout — host payouts hit checking. `classify_transaction(..., is_credit_card=)` skips the income branch for credit-card rows; `reclassify`/`clear_override` join `accounts` to supply it. The guard is income-only — property expenses on a credit card still classify.

- P2P payments (Venmo/Zelle) never get auto-rules — the merchant carries no property signal. Classify per-transaction (manual override or Monarch tag).

- Per-month P&L figures (`monthly_cost`, rent a month, `net_per_year`, `rental_potential`) divide by CALENDAR months — from the later of the period start and the property's first transaction ever, through this month (`months_in_period`, returned as `totals.months` / `first_month`). Never by months that had a transaction: that read a quarterly bill as a monthly cost (fire-master#25).

- Tracker excludes any `property_id IS NOT NULL` row (one predicate in `_tracker_base_query()`); Runway/FIRE burn deliberately do NOT — they still count property spend.

- Manual/off-Monarch entries are `Transaction(source=MANUAL)` on the synthetic "Manual / Off-Monarch" account, `external_id=NULL` so the reconciler ignores them.

- Seed/refresh from config: `cd backend && uv run python ../scripts/seed_properties.py` (imports `config/properties.json` → `properties` + `property_rules`, then reclassifies). Start from `config/properties.example.json`.

- Monarch-like browser over ALL transactions (`GET /api/transactions`, filters: `q`/`type`/`classification`/`property_id`/`account_id`/dates, paginated). Read-only; classify actions reuse the Property override endpoints.

- Exists because the Tracker is expense-only and Properties only lists already-assigned rows — so unclassified **income** (e.g. a P2P rental deposit) had no UI surface anywhere. The ledger is the general classification surface; inline "assign to property" reuses `set_override`.

- Property classification is two-way with Monarch via **tags** (NOT categories — a tag is multi-valued/orthogonal, so "which property" rides alongside the existing category; categories would force a combinatorial explosion). Tag name = property name, color = `Property.color`.

- **Outbound** (our classification → Monarch tag): `scripts/monarch_tag_writeback.py` — dry-run default, `--live`, `--undo`, `--property`. Merge-don't-clobber (`set_transaction_tags` REPLACES, so it reads current tags and writes the union), paginated reads, throttled writes, idempotent. Write key = `transactions.external_id` (the Monarch txn id).

- **Inbound** (Monarch tag → our P&L): `reclassify()` maps a tag back to its property via `match_tag_to_property()` + `resolve_with_tag()`. **Precedence: manual override > Monarch tag (`property_source='monarch_tag'`) > merchant rule.** A tag agreeing with a matched rule keeps `'rule'` (no churn); a disagreeing/gap-filling tag wins as `'monarch_tag'` with category defaulted (income→Rental Income, expense→`_fallback_category`). Removing the tag in Monarch un-assigns on next reclassify. So `property_source` ∈ {`rule`, `manual`, `monarch_tag`, NULL}; ledger shows a green "tag" badge. **Tag guards** (`resolve_with_tag`): a tag on a LOAN account is ignored (the lender-side principal line mirrors a payment already booked as Mortgage — tagged, it used to land as Rental Income); a tagged positive on a CREDIT CARD is a refund, booked as a contra-expense, never income (unless Monarch's category is exactly Rental Income).

- Celery runs `reclassify` post-sync but does NOT hot-reload — **restart the worker after engine edits** or the auto path runs stale code (the API/`POST /api/properties/reclassify` is current via uvicorn `--reload`).

## Plan dates, home sales and events

- `custom_assumptions.property_sales` is the ONE documented property-sale mechanism: generic, per-property entries (dynamic value, cap gains incl. §121 + state tax, mortgage payoff via amortization, proceeds routed to a `taxable_pool` drawn before IRA-B). **Full mechanism + config keys: ARCHITECTURE.md (Projection Engine).**

- **Plan months are calendar months — nothing stored drifts.** `property_sales[].sale_date`, `sepp.start_date`, `rrsp.start_date`, `projection.cash_savings_cutover_date`, `debt_paydown.car_loan_payoff_date` ("YYYY-MM"). The older offset keys (`sale_month`, `sepp_start_month`, `start_month`, `cash_savings_cutover_month`, `car_loan_payoff_month`) counted from TODAY and slid every month. `engines/plan_months.py`: `resolve_month_offset()` reads (pin wins); `pin_plan_months()` runs on EVERY write — config PATCH (as a merge patch: the offset key is sent null), scenario create/update, both history restores, the seed scripts — converting an offset to the month it points to that day. Migration c3d4e5f6a7b8 pinned everything already stored. A UI field must edit the DATE, never an offset (re-saving an offset would re-pin it to today + N). Legacy single-property blocks are not covered (not extended). A `property_sales` entry with NO date is HELD (`plan_months.is_held` / `sale_offset` → None): never sold, carry + rent continue — it used to resolve to month 0 and sell immediately. The Runway reads the ACTIVE plan's pinned `property_sales` (`CashflowEngine._get_plan_sales`): proceeds land in the sale month via the same `property_sale_net_proceeds()` the pool engine uses, carrying cost/rental income stop from then on, and the entry's `suppress_cashflow_match` drops the hand-made income event it replaces (suppression is INCOME-only everywhere — `sale_event_suppressed()`). Unpinned legacy offsets stay Retirement-only. A sale that has HAPPENED gets `closed: true` (`plan_months.is_closed`): sold from month 0 in every engine, zero proceeds (already in the balances), carry/rent/income deltas apply, its hand-made event stays suppressed. Never leave a past `sale_date` un-closed — it resolves to "now" and re-lands the proceeds every month (Runway + pool engine).

- LEGACY blocks (one per old property sale, plus `str_income` and `mortgage_recast`; all named in CLAUDE.md, "Projection engine") are retained for author back-compat only and are clearly banner-marked in the engine — do not use them in new configs, do not extend them. `property_sales` supersedes them whenever present.

- `re_bucket` tokens: `primary | secondary | income` (legacy property-name tokens still alias for back-compat).

- Mortgage recast (legacy): the old primary-home sale block's `monthly_cost` must be the ORIGINAL pre-recast value (engine adjusts it). Key names: ARCHITECTURE.md, "Generic Property Sales".

- Configurable matchers (all under `custom_assumptions`): `occupancy_source_match` (top-level; rental-source name substrings the occupancy haircut applies to; empty = all rentals), `projection.sell_event_label_match` (cashflow-event substring that drops secondary-property equity; None = disabled), `projection.illiquid_vest_event_match` (substrings that reduce the illiquid pool; default `["vest"]`). Both fire on INCOME events only, like every other name matcher — an expense "… Special Assessment" carrying the label once zeroed the secondary property's equity.

- One-off cashflow events dated before today are dropped (not clamped to month 0).

- **Cashflow events reach EVERY forward engine** via `build_cashflow_schedule()` in `fire_projections.py` — `project_wealth_pools`, `project_lifetime` (→ `/timeline` `on_track`), and Monte Carlo all consume it; `compute_bridge_status`/`compute_readiness` use `_recurring_events_active_now()` for the "now" snapshot (fire-master#16/#17: three of those paths were event-blind and simulated a zero-income household for an event-based plan). Never expand events inline in an engine again. Rules: calendar-month offsets, monthly/quarterly/annual recurrence in phase with the start date, end_date month inclusive, probability-weighted. Single-pool engines (`project_lifetime`, MC) SKIP conversion INCOME events (sale proceeds / vests matched by `sell_event_label_match`, `illiquid_vest_event_match`, `property_sales[].suppress_cashflow_match`) — their net worth already holds the asset at book value. `project_lifetime` falls back to trailing-12-month transaction income ONLY when neither income sources nor income events exist.

## Retirement engine

The full mechanics are in [ARCHITECTURE.md](../ARCHITECTURE.md), "Projection Engine".

- EVERYTHING is real-terms as of Jul 2026 — `project_lifetime()` (single-pool, drives `/timeline` + scenario what-ifs) and `project_wealth_pools()` (pool-aware, the trusted engine) now share the frame; they differ in STRUCTURE. Do NOT copy mechanics between them, and never inflate a flow with `(1+i)**yr`.

- `project_wealth_pools()` is the trusted model. All rates REAL (after-inflation). Spending flat = constant purchasing power. SS flat = COLA offsets inflation.

- IRA-A earns its configured real growth rate; SEPP payments follow the IRS amortization calc — different things (investment return vs tax calc). Don't change financial assumptions without solid reasoning.

- ALL rates in `custom_assumptions.projection` — zero hardcoded values. Engine defaults are neutral (zero/disabled); everything meaningful comes from config.

- Drawdown waterfall order: taxable → IRA-B (after 59½) → forced RMDs → Roth. A pool is drawable whenever it holds money — `property_sales` gates ONLY sale mechanics, never the waterfall (fire-master#12). `custom_assumptions.roth_pool` = `{starting_balance, return_rate}` is the ONLY door tax-free money enters the projection (`tax_free_reserve` accounts feed net worth only); drawn last, no age gate, no RMDs (fire-master#13). RMDs: from `config.rmd_start_age` the IRS Uniform Lifetime minimum is forced from IRA-A+IRA-B (same `_get_rmd_divisor` as the tax engine); the excess beyond the open gap is redeposited to taxable, carried in `WealthPoolPoint.rmd_redeposit` inside `ira_draw` — never add it to cash. `projection.enforce_rmd: false` opts out (fire-master#14). Full mechanics: ARCHITECTURE.md.

- Cash can go negative ONLY while no drawable pool exists (pre-rescue bridge stress; frontend clamps display at 0). Once the taxable (then Roth) pool is funded, a repair draw tops cash back to exactly $0 (with `open_all_iras_after_59_5`, the IRAs too from 59½) — a resting-at-zero cash line means "living off pool draws, no buffer", and the Retirement page must always say what pays then (the cash chart labels the $0 stretch with the monthly draw; readouts name every source). The repair measures the shortfall AFTER the month's flows (a payout landing in the month covers the hole itself; measuring the opening balance sold pool money into idle cash). Above zero, cash is held at up to `ira_b_draw_threshold_months` × the monthly gap: the pool pays the gap while cash is below that, so cash plateaus at whatever it held when pool draws began. **Opt-in cash cushion** (`projection.cash_cushion_months`, + `cash_cushion_floor` $, + `invest_cash_above_cushion`): cash is kept at N months of the REGULAR shortfall (spending − income sources − SS − 72(t) − RRIF; events and lumps never size it), refilled each month from required IRA withdrawals first, then taxable, then IRA-B after 59½, then Roth; the sweep moves cash above the cushion into taxable. Unset = the threshold rule, byte for byte (`tests/test_wealth_pools_golden.py`, every month and field of 7 configs — re-record only for an intended default-path change).

- **Opt-in `projection.open_all_iras_after_59_5`** (Oct 2026): the 72(t) account (IRA-A) joins the waterfall once it opens — after IRA-B, before the Roth, in both cash modes — and in threshold mode the repair draws IRA-B, then the open IRA-A, after taxable from 59½. It opens at the LATER of 59½ and five years after the series' FIRST payment (an earlier extra draw modifies the series: 10% back on every payment, with interest). The first payment is read with `resolve_month_offset(..., clamp=False)` — the default clamp turns a past start into "now" and would restart a running series' clock. No series, or one starting at/after 59½: opens at 59½. `cash_rule` carries `open_all_iras` / `age_59_5_month` / `ira_a_open_month`. Unset = byte-identical (golden). Before narrating a before/after: today's engine lets cash sit below $0 at no cost while locked IRAs keep growing, so opening them can LOWER wealth at 82 — same income and spending, less growth on money that should have paid bills.

- **Retirement balances are typed unless `balance_from_roles` is set** (opt-in on `sepp`, `rrsp`, `roth_pool`; `live_pool_balance`): then the pool starts from the live accounts. IRA-A keeps its typed size, IRA-B is the rest; `rrsp.withholding_rate` nets the RRSP. `rrsp.return_rate` (opt-in, real) grows the RRSP; unset, it never grows, which made putting the RRIF off look far too expensive. `property_sales[].recapture_tax` = dollars of tax on depreciation, off the proceeds (pool engine and Runway).

- **Earned income has ONE cutoff rule** (fire-master#27): `engines/earned_income.stops_at_retirement()`. Undated salary/bonus/side_hustle that started before the retirement date stops there; earned income starting on or after it runs to its own `end_date`, or for life; an explicit `end_date` always wins. Read by `_income_at_month` (timeline, Monte Carlo), the Runway's lockstep duplicate, the Roth ladder, and `compute_fire_number`. `project_wealth_pools` stays outside it on purpose: no working phase, it skips earned income of every kind (the Retirement page says "This assumes you've stopped working"); counting dated work income there is its own queued item.

- **Social Security has ONE setting** (fire-master#20, Sept 16 2026): `social_security_monthly` is the benefit payable at `social_security_start_age`, read identically by `project_wealth_pools`, `project_lifetime`, Monte Carlo, readiness and `compute_fire_number`. The legacy `projection.ss_claim_age` / `ss_early_reduction` keys are ignored by the engine and deleted by the config page on save (explicit `null`); they re-reduced an amount already entered for its claiming age and let the pool engine disagree with every other one. To model early claiming, enter the reduced amount and the early age in the main fields.

- **The FIRE number reads the plan's RECURRING life** (Nov 2026; it was target spending − undated income − SS and read a third of a real plan's need): budget with each `property_sales` entry as the pool engine treats it (`plan_property_lines()`, also the Monthly Cash Flow card's month-0 burn — never re-derive those rules), × spending phase; + health insurance until Medicare; − continuing sources (rentals at the plan's occupancy), SS/pension, recurring cashflow events. One-time money (sale proceeds, payouts, vests) is NOT subtracted. Not yet retired: years from the retirement age. Already retired: years still ahead, from today. A plan with none of those lines and a future retirement date gives the old closed form to the dollar (`tests/test_fire_number_plan.py`). Since Dec 2026 `project_lifetime` and Monte Carlo add the same property lines and health insurance (the bare budget made Monte Carlo's success rate describe a cheaper life than the plan's).

- **Income tax on withdrawals is opt-in** (`projection.withdrawal_taxes`, Dec 2026; `?taxes=true|false` previews it unsaved). `engines/withdrawal_tax.py` is the one calculator (2026 federal tables shared with `tax_engine`, Oregon's own schedule in `STATES`, any other state a flat rate). `project_wealth_pools` adds up each calendar year (IRA draws, RRSP/RRIF gross with a credit for what was withheld, Social Security, brokerage PROFIT with its basis tracked, interest) and pays the bill the next April as a one-off (`WealthPoolPoint.tax_paid`, inside `event_expense`, so it never sizes the cushion). A home sale's tax stays in its proceeds; rent and events aren't taxed. Monte Carlo, the timeline and the FIRE number are before tax and say so. Unset = byte-identical (golden).

- **"Paid until"** (`FireProjectionsEngine.paid_until`): the same engine run to 95 with ONE cautious real rate for every account (`projection.cautious_growth`, default 3.5%), reporting the age the bills stop being paid. A short stretch that recovers is `short_months`, not the end.

- **Live figures** (`engines/live_inputs.py`, opt-in each): `property_sales[].balance_from_roles` reads the home's value (assets) and loan (debts) in those roles, for the pool engine AND the Runway; a cashflow event with a linked account and `amount_from_account` follows that balance. Read an event's amount with `event_amount_cents(cf)`, never `cf.amount_cents`, in anything that projects. `projection_inputs()` lists every starting figure as live or typed, with the day a live one last moved: linked accounts can still be kept by hand.

- **Health-cover limits** (`engines/health_cover.py`, Dec 2026): the Retirement page holds each year's `tax_years[].counted_income` against the limits in `health_cover` (Medicaid 138% of the poverty guideline, by the month; Oregon adds OHP Bridge, 200%, by the year; a joint return is at least two people). Counted income = every taxed line with ALL of Social Security + `home_sale_gains`; never rent, work income or dividends. It is a reading only: it never changes what the plan spends on health insurance. It needs `tax_years`, so tax on withdrawals must be on (or previewed).

- **The withdrawal plan is gone** (Dec 2026: `optimize_withdrawal_sequence`, `/api/tax/withdrawal-plan`, `plan_year_bills`, `tax.cash_yield_rate`). It drew one fixed order with no 59½ rule and never read the plan. Year-by-year withdrawals and tax come from `tax_years` on the wealth projection. Accounts filed `TaxTreatment.NOT_DRAWN` (`classify_account`: homes, private holdings, vehicles, speculative, system rows) are kept out of the taxable group on Tax Planning.

## Monte Carlo

- Monte Carlo (`monte_carlo.py`) shares the real-terms frame: lognormal nominal returns + correlated stochastic inflation (ρ=−0.25) → real return per year; spending/income/SS flat real. Vol/correlation overrides live in `custom_assumptions.monte_carlo`. **Opt-in** `monte_carlo.simulation_method: "historical_blocks"` swaps the iid draw for overlapping 7-year blocks of joint (S&P, 10y Treasury, CPI) 1928-2025 observations (`app/data/historical_market_returns.py`, Damodaran, cited), log-recentered to the configured return/inflation so only the sequences are historical; `historical_block_years`, `stock_weight` tune it. Default stays parametric — never flip it for everyone. Do NOT reintroduce nominal `(1+i)**yr` multipliers on flows — that was the pre-Jul-2026 double-count bug. Known limit: ONE undifferentiated portfolio (no 59½ gate / taxable-first waterfall / SEPP), so it cannot measure sequence risk inside a bridge — a pool-aware MC is separate work.

## Runway

- **Runway burn:** default = trailing 90-day outflows MINUS payments matched to cashflow expense events (`engines/event_matching.py`, shared with the Tracker's Adjusted mode): a paid special-assessment installment is the event, not recurring spend. Matching reads planned, confirmed AND completed events (`CashflowEngine.get_active_events`); only planned/confirmed project forward — marking a paid installment completed must never put it back into the burn (it did until Oct 2026). Unmatched one-offs stay in — add a (past) event to exclude one. Saved overrides live in `custom_assumptions.runway` ("Save as default" on the page); no fallback to target spending. The burn is ALL-IN as of today (every home still owned, health insurance, everything); the projection changes it only for a FUTURE plan sale (cost off from its month) and dated events. A CLOSED sale never comes off a typed/saved burn (a saved 13,000 once ran as 7,114), and comes off the trailing burn only by `closed_sale_window_share()`: the part of the 90-day window the home was still paid for, zero after 90 days. The Retirement budget is NOT all-in (health + `in_base_burn: false` carry are added on top), so the two numbers differ by those lines.

## Tracker and Dashboard

- **The Tracker's target comes from the plan** (`SpendingEngine.get_plan_tracker_target`): budget − homes inside it, + health insurance until Medicare in Raw. Never hard-code it again (it was $5,000). **Adjusted (the page's default) leaves out health premiums and payments that paid a planned event** (`_get_adjusted_exclusions`, API flag `exclude_planned`); every view and the target must use the same set, and the summary lists it in both modes. Health premiums match by category + parent: "Insurance" alone is also car and boat. Tracker rows are expenses positive, refunds negative: the "→ property" menu always files under "Other", never rent.

- **The Dashboard lists only accounts net worth counts** (`include_in_net_worth`, not `fire_role == "system"`), so the rows add up to the headline. Sold homes, their loans and the imported-history account stay in the database.

## Config and scenarios

- FIRE config is single-row table. Config page saves to BASE config, not active scenario overrides.

- Scenarios store overrides-only JSONB, deep-merged via `get_effective_config(scenario_id)`. It ALWAYS returns a detached copy (never the session row) and raises `ScenarioNotFoundError` for an unknown explicit id — mapped to 404 by the app-level handler in `main.py`, never a silent fallback to the base plan.

- Scenario overrides are validated on WRITE (`schemas/fire.py::_validate_scenario_overrides`: top-level keys must be fire_config columns, `custom_assumptions` must be an object, date columns ISO) and read TOLERANTLY (`_apply_overrides` skips a bad entry with a warning — psql, seeds and history restores bypass the API). Lists replace wholesale.

- Config PATCH uses `flag_modified` + `db.refresh` for JSONB dirty-tracking.

- `PATCH /api/fire/config` merges `custom_assumptions` server-side as an RFC 7386 JSON Merge Patch (`app/core/merge.py`): omitted keys survive, dicts merge recursively, arrays/scalars replace, explicit `null` DELETES a key (fire-master#9). Clients (config page, tax planner, Claude Code) send ONLY the keys they manage — never resend a full spread (a stale spread clobbers concurrent edits), and clear a field by sending `null`, not by omitting it. Scenario `_apply_overrides` keeps its own one-level merge — different contract, do NOT unify them.

- Every `fire_config` AND `fire_scenarios` UPDATE/DELETE is archived to `fire_config_history` / `fire_scenario_history` by Postgres triggers (fire-master#10 pattern; DDL in the respective `app/models/*_history.py`, shared by the migrations and the PG integration tests). `GET /api/fire/config/history` + `POST /api/fire/config/history/{id}/restore` (restore replaces `custom_assumptions` wholesale, is itself archived); `GET /api/fire/scenarios/history` + `POST /api/fire/scenarios/history/{id}/restore` (restores content only — `is_active` is a selection pointer, untouched on update-restore, False on delete-resurrect). Triggers fire on ALL write paths incl. seed scripts and psql — don't add app-level history code.

## Frontend

- Theme: warm-cream light UI (#f0ebe0 bg) with dark sidebar; accents `--green` #2e8b6e family — CSS vars in `index.css :root`

- Native fetch wrapper (no axios).

- Advisor bubble disabled in Layout.tsx.

- Event state comes from STATUS, never the date alone: completed = received/paid, cancelled = ignored, a past planned/confirmed event is "date passed" (projections stopped counting it, the money may not have moved). The Runway list used to call any past-dated event "realized".

- Retirement page files, in `frontend/src/components/retirement/`: `model.ts` computes every sentence from `/api/fire/wealth-projection` (per-point flows, `milestones`, `assumptions`); `story.ts` tells the plan in chapters and words the live/typed `inputs`; `cover.ts` holds each year's income against the health-cover limits. Templates filled from the response, no AI, no fixed text about a plan.

## Running one piece at a time

`./scripts/start.sh` starts everything, and first stops whatever is using ports 8000 and 5173 and any
running Celery. To start one piece by hand:

```bash
# from backend/
uv sync                                                  # install Python packages
uv run uvicorn app.main:app --reload                     # API on :8000
uv run celery -A app.tasks.celery_app worker --loglevel=info -I app.tasks.sync_tasks
uv run celery -A app.tasks.celery_app beat --loglevel=info
uv run python ../scripts/report_expense_scrub.py [YEAR]  # yearly expense report

# from frontend/
npm install && npm run dev                               # pages on :5173
```
