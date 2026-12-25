# FIREMaster

A personal financial-independence planner. Monarch Money supplies accounts and
transactions; the backend turns them into spending, net worth, property and
retirement projections. **The backend APIs are the real product:** Claude Code,
pointed at them, does the analysis, and the web pages are the cockpit.
[ARCHITECTURE.md](ARCHITECTURE.md) explains the design.

- **`CLAUDE.local.md`**, if it exists, holds the owner's own notes. Read it too;
  it is never committed.
- **Just updated this checkout?** Read the newest section of
  [docs/UPGRADING.md](docs/UPGRADING.md) and run `scripts/upgrade_check.py` with
  the user before trusting any projection. It lists what changed in their data
  and what needs their decision.
- **The repo is public, and every commit reaches users.** No one's balances,
  bills or account names in code, comments, tests or docs.

## Commands

```bash
./scripts/start.sh                                # everything: database, API :8000, Celery, pages :5173
cd backend && uv run pytest -q                    # run after any engine, config, tax or scenario change
cd frontend && npx tsc -b                         # type check
cd backend && uv run alembic upgrade head         # apply database migrations
cd backend && uv run python ../scripts/monarch_login.py   # connect Monarch (typing doesn't echo)
```

Always `uv` for Python, never pip. The Postgres tests in
`backend/tests/integration/` are skipped unless `TEST_DATABASE_URL` points at a
scratch database; CI runs them.

**Seed scripts write to the database**, so check whose it is first:
`seed_demo.py` (a full demo household; refuses on a Monarch database, `--remove`
clears it), `seed_config.py` (a starter plan), `seed_scenarios.py` (examples),
`seed_properties.py` (from `config/properties.json`).

**Restart after changes:** the Celery worker after any engine edit (it keeps
running the old code), the backend after an `.env` edit. To start one piece by
hand, use the commands at the end of [docs/GOTCHAS.md](docs/GOTCHAS.md).

## Before you change an area, read its notes

[docs/GOTCHAS.md](docs/GOTCHAS.md) has a section for each: database · Monarch
sync · properties and tags · plan dates, home sales and events · retirement
engine · Monte Carlo · Runway · Tracker and Dashboard · config and scenarios ·
frontend. Most entries are there because something broke. The rules below are
the ones that apply almost every time.

## Rules everywhere

- **Money is whole cents.** Projections are in today's dollars: rates are after
  inflation, and a cash flow is never multiplied by `(1+i)**yr`.
- **Rates and assumptions come from `custom_assumptions`, never from code.**
  Don't change a financial assumption without solid reasoning.
- **New behavior goes behind a setting that is off by default,** so existing
  plans keep their numbers. `tests/test_wealth_pools_golden.py` checks this
  month by month; re-record it only when the default is meant to change.
- **Store calendar months ("2027-03"), never "N months from today".** Offsets
  slide a month later every month. A form field edits the date.
- **Saving config: send only the keys you're changing.** Leaving a key out keeps
  it, `null` deletes it, and a list replaces the whole list.
- **Never put a bare enum member in a raw SQL expression** (`case()`, the `set_`
  of an upsert). It sends the wrong label and aborts the whole transaction. Use
  `stmt.excluded.<col>`, and test it in `tests/integration/`: mocks can't catch it.

**One rule, one function.** Several engines share each of these. Call the
function; never write the logic again.

| For | Use |
|---|---|
| Dated income and expense events | `build_cashflow_schedule()` in `engines/fire_projections.py` |
| An event's amount | `event_amount_cents()` in `engines/live_inputs.py`, never `cf.amount_cents` |
| Reading or saving a plan month | `resolve_month_offset()`, `pin_plan_months()` in `engines/plan_months.py` |
| What a home costs the plan, and what its sale brings | `plan_property_lines()`, `property_sale_net_proceeds()` in `engines/fire_projections.py` |
| When pay stops at retirement | `stops_at_retirement()` in `engines/earned_income.py` |
| Income tax on withdrawals | `engines/withdrawal_tax.py` |
| The plan with a scenario applied | `get_effective_config()` |

## Projection engine

- **`project_wealth_pools()` is the engine to trust;** it draws the
  Retirement page's charts and scenarios. `project_lifetime()` (the timeline) and Monte Carlo
  treat all money as one pot, so they can't show the risk of the years before
  59½. Don't copy mechanics between them.
- **Money is drawn in this order:** brokerage, IRA-B from 59½, required
  withdrawals, Roth. Any pool that holds money can be drawn, home sale or not.
  Cash goes below zero only in months when no pool can be drawn yet.
- **Retirement account balances don't reach the plan by themselves.** They are
  typed in the config unless `balance_from_roles` is set.
- **Home sales live in `property_sales`.** No date means the home is kept. Once a
  sale has happened, mark it `closed: true`, or its proceeds land again every
  month. The older blocks (`miami_sale`, `sauvie_sale`, `str_income`,
  `mortgage_recast`, `park_city`) stay for old configs only.
- **Settings that match events by name act on income only,** never on expenses.
- **Social Security is one amount, already right for its starting age.** Never
  reduce it again for claiming early.
- **Off unless switched on:** tax on withdrawals, the cash cushion, opening every
  IRA after 59½. Monte Carlo, the timeline and the FIRE number are before tax.
- **The Runway's spending and the Retirement budget differ on purpose.** The
  Runway counts everything paid today; Retirement adds health insurance, and any
  home left out of the budget, on top.

## Monarch and properties

- **A 401 from Monarch is final: never retry it.** Retrying once turned a dead
  login into a rate limit that hid the cause. Wrap every new client method in
  `@_typed_errors`.
- **"Multi-Factor Auth Required" can mean any refusal,** not just a bad code. Try
  a fresh code first, then see the notes.
- **After a backfill with `sync_transactions(start_date=...)`, run
  `reconcile_transactions` from the same date,** or pending charges stay as
  duplicates.
- **Sync never overwrites what a person entered:** account roles and notes,
  manual transactions, and any row with `property_source='manual'`.
- **A property is decided by hand first, then by Monarch tag, then by merchant
  rule.** Never write a merchant rule for Venmo or Zelle. Money in on a credit
  card is a refund, not rent.
- Use `displayBalance`, not `currentBalance`.

## Pages

- Every sentence on the Retirement page is computed from the API response: no AI,
  and no fixed text about someone's plan.
- An event's state comes from its status, not its date. A past planned event is
  "date passed", not "received".
- Colors are CSS variables in `index.css`. Requests use the built-in fetch
  wrapper, not axios.

## Where things are

Backend paths are under `backend/app/`, page code under `frontend/src/`.

| Part | Start at |
|---|---|
| Monarch sync, net worth | `ingestion/monarch_sync.py`, `engines/net_worth.py` |
| Retirement projections, scenarios | `engines/fire_projections.py`; page: `components/retirement/` (`model.ts` the numbers, `story.ts` the chapters, `cover.ts` health cover) |
| Runway | `engines/cashflow.py`, `engines/event_matching.py` |
| Tax, Monte Carlo | `engines/tax_engine.py`, `engines/withdrawal_tax.py`, `engines/monte_carlo.py` |
| Health-cover limits, live figures | `engines/health_cover.py`, `engines/live_inputs.py` |
| Spending, Tracker | `engines/spending.py`, `/api/spending/tracker` |
| Properties | `engines/property_pnl.py`; read [docs/PROPERTY_MODULE.md](docs/PROPERTY_MODULE.md) first |
| Transactions ledger | `api/transactions.py` |
| Monarch tags | out: `scripts/monarch_tag_writeback.py`; in: `reclassify()` |
| Account notes and roles | `engines/asset_hub.py` |
| In-app advisor (Claude Code is preferred) | `advisor/manager.py` |
| API guide with example questions | [docs/CLAUDE_CODE_USAGE.md](docs/CLAUDE_CODE_USAGE.md) |

Python 3.12, FastAPI, SQLAlchemy 2 (async), PostgreSQL 16, Celery with Redis;
React 18, TypeScript, Vite, Tailwind, TanStack Query; Docker Compose.

## Keeping this file short

A new lesson goes in `docs/GOTCHAS.md`. Add it here only if it applies to almost
every change.
