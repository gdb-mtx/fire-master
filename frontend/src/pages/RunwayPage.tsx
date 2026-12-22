import { useState, useMemo, useEffect, useRef } from "react";
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ReferenceLine,
  ResponsiveContainer,
  BarChart,
  Bar,
} from "recharts";
import Layout from "../components/Layout";
import {
  useRunway,
  useCashflowEvents,
  useCreateCashflowEvent,
  useDeleteCashflowEvent,
  useUpdateCashflowEvent,
  useFireConfig,
  useUpdateFireConfig,
} from "../api/queries";
import { formatCurrency, fmtAxis, fmtCompact } from "../utils/formatting";
import { TOOLTIP_STYLE } from "../utils/theme";
import { useEventMarkers } from "../components/charts/EventMarkers";
import type { EventMarkerGroup } from "../components/charts/EventMarkers";
import InfoTip from "../components/InfoTip";
import type { CashflowEvent, CashflowEventCreate, ScenarioSale } from "../types/cashflow";
import type { FireConfig } from "../types/fire";
import { fmtDate, fmtMonthYear, parseLocalDate, todayISO } from "../utils/dates";

/** Category-axis key of the chart's leading "today" point. */
const NOW = "now";

/* ------------------------------------------------------------------ */
/*  Stat Card                                                          */
/* ------------------------------------------------------------------ */
function StatCard({
  label,
  value,
  color,
  sub,
}: {
  label: string;
  value: string;
  color: string;
  sub?: string;
}) {
  return (
    <div className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4 flex flex-col gap-1">
      <span className="text-xs uppercase tracking-wider text-[var(--text-secondary)]">
        {label}
      </span>
      <span
        className="text-2xl font-bold font-mono tracking-tight"
        style={{ color }}
      >
        {value}
      </span>
      {sub && (
        <span className="text-xs text-[var(--text-secondary)]">{sub}</span>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Event Modal — handles both create and edit. Pass `initial` to edit. */
/* ------------------------------------------------------------------ */
function EventModal({
  initial,
  onClose,
  onSubmit,
}: {
  initial?: CashflowEvent;
  onClose: () => void;
  onSubmit: (data: CashflowEventCreate) => void;
}) {
  const isEdit = !!initial;
  const [form, setForm] = useState<CashflowEventCreate>(
    initial
      ? {
          name: initial.name,
          event_type: initial.event_type,
          amount: initial.amount,
          date: initial.date,
          is_recurring: initial.is_recurring,
          recurrence: initial.recurrence,
          end_date: initial.end_date,
          probability: initial.probability,
          status: initial.status,
          category: initial.category,
          notes: initial.notes,
        }
      : {
          name: "",
          event_type: "expense",
          amount: 0,
          date: todayISO(),
          is_recurring: false,
          recurrence: null,
          end_date: null,
          probability: 1.0,
          status: "planned",
          category: null,
          notes: null,
        },
  );

  // Probability is edited as raw text and parsed on save. Coercing on every
  // keystroke (`parseFloat(v) || 1`) snapped a blank field and a typed "0"
  // back to 1, so no value starting with 0 could ever be entered.
  const [probabilityDraft, setProbabilityDraft] = useState<string>(
    String(form.probability),
  );
  const submit = () => {
    const p = parseFloat(probabilityDraft);
    const probability = isNaN(p) ? 1 : Math.min(1, Math.max(0, p));
    onSubmit({ ...form, probability });
  };

  const inputCls =
    "w-full bg-[var(--bg-secondary)] border border-[var(--border)] rounded px-3 py-2 text-sm text-[var(--text-primary)] placeholder:text-[var(--text-secondary)] focus:outline-none focus:border-[var(--blue)] transition-colors";
  const labelCls =
    "block text-xs uppercase tracking-wider text-[var(--text-secondary)] mb-1.5";

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60"
      onClick={onClose}
    >
      <div
        className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-6 w-full max-w-md space-y-4"
        onClick={(e) => e.stopPropagation()}
      >
        <h3 className="text-lg font-semibold text-[var(--text-primary)]">
          {isEdit ? "Edit Cash Flow Event" : "Add Cash Flow Event"}
        </h3>

        <div>
          <label className={labelCls}>Name</label>
          <input
            className={inputCls}
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
            placeholder="e.g., Roof Replacement"
          />
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className={labelCls}>Type</label>
            <select
              className={inputCls}
              value={form.event_type}
              onChange={(e) =>
                setForm({
                  ...form,
                  event_type: e.target.value as "income" | "expense",
                })
              }
            >
              <option value="expense">Expense</option>
              <option value="income">Income</option>
            </select>
          </div>
          <div>
            <label className={labelCls}>Amount ($)</label>
            <input
              type="number"
              className={inputCls}
              min="0"
              value={form.amount || ""}
              onChange={(e) =>
                // Type (income/expense) sets the direction; the amount is a size.
                // A minus sign here used to flip an expense into income.
                setForm({ ...form, amount: Math.abs(parseFloat(e.target.value) || 0) })
              }
            />
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className={labelCls}>Date</label>
            <input
              type="date"
              className={inputCls}
              value={form.date}
              onChange={(e) => setForm({ ...form, date: e.target.value })}
            />
          </div>
          <div>
            <label className={labelCls}>Status</label>
            <select
              className={inputCls}
              value={form.status}
              onChange={(e) => setForm({ ...form, status: e.target.value })}
            >
              <option value="planned">Planned</option>
              <option value="confirmed">Confirmed</option>
              <option value="completed">Completed (received / paid)</option>
              <option value="cancelled">Cancelled</option>
            </select>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className={labelCls}>Recurring?</label>
            <select
              className={inputCls}
              value={form.is_recurring ? "yes" : "no"}
              onChange={(e) =>
                setForm({
                  ...form,
                  is_recurring: e.target.value === "yes",
                  recurrence:
                    e.target.value === "yes" ? "monthly" : null,
                })
              }
            >
              <option value="no">One-time</option>
              <option value="yes">Recurring</option>
            </select>
          </div>
          {form.is_recurring && (
            <div>
              <label className={labelCls}>Frequency</label>
              <select
                className={inputCls}
                value={form.recurrence || "monthly"}
                onChange={(e) =>
                  setForm({ ...form, recurrence: e.target.value })
                }
              >
                <option value="monthly">Monthly</option>
                <option value="quarterly">Quarterly</option>
                <option value="annual">Annual</option>
              </select>
            </div>
          )}
        </div>

        {form.is_recurring && (
          <div>
            <label className={labelCls}>End Date</label>
            <input
              type="date"
              className={inputCls}
              value={form.end_date || ""}
              onChange={(e) =>
                setForm({ ...form, end_date: e.target.value || null })
              }
            />
          </div>
        )}

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className={labelCls}>Probability (0-1)</label>
            <input
              type="number"
              step="0.1"
              min="0"
              max="1"
              className={inputCls}
              value={probabilityDraft}
              onChange={(e) => setProbabilityDraft(e.target.value)}
              placeholder="1.0"
            />
          </div>
          <div>
            <label className={labelCls}>Category</label>
            <input
              className={inputCls}
              value={form.category || ""}
              onChange={(e) =>
                setForm({ ...form, category: e.target.value || null })
              }
              placeholder="Optional"
            />
          </div>
        </div>

        <div>
          <label className={labelCls}>Notes</label>
          <input
            className={inputCls}
            value={form.notes || ""}
            onChange={(e) =>
              setForm({ ...form, notes: e.target.value || null })
            }
            placeholder="Optional"
          />
        </div>

        <div className="flex gap-3 pt-2">
          <button
            className="flex-1 px-4 py-2 text-sm rounded bg-[var(--green)] text-[#0a0a0f] font-medium hover:opacity-90 transition-opacity"
            onClick={submit}
          >
            {isEdit ? "Save Changes" : "Add Event"}
          </button>
          <button
            className="flex-1 px-4 py-2 text-sm rounded border border-[var(--border)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:border-[var(--text-secondary)] transition-colors"
            onClick={onClose}
          >
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Events List — splits into upcoming + past, dims the past block.    */
/* ------------------------------------------------------------------ */
function isDatePassed(evt: CashflowEvent, today: string): boolean {
  // Recurring events count as past only when their entire run has ended.
  // (No end_date = ongoing → never past.)
  if (evt.is_recurring) {
    return !!evt.end_date && evt.end_date < today;
  }
  return evt.date < today;
}

type EventState = "upcoming" | "done" | "cancelled" | "date-passed";

/** What the projection actually does with the event. A passed date does NOT mean
 *  the money moved: the engines simply stop counting a planned/confirmed event
 *  once its date is gone, so a late inflow drops out silently. Only the status
 *  says whether it happened. */
function eventState(evt: CashflowEvent, today: string): EventState {
  if (evt.status === "completed") return "done";
  if (evt.status === "cancelled") return "cancelled";
  return isDatePassed(evt, today) ? "date-passed" : "upcoming";
}

const STATE_CHIP: Record<Exclude<EventState, "upcoming">, { bg: string; fg: string; title: string }> = {
  done: {
    bg: "rgba(120,120,140,0.15)", fg: "var(--text-secondary)",
    title: "Marked completed: the money already moved and is in your balances.",
  },
  cancelled: {
    bg: "rgba(120,120,140,0.15)", fg: "var(--text-secondary)",
    title: "Cancelled: ignored everywhere.",
  },
  "date-passed": {
    bg: "rgba(255,192,77,0.15)", fg: "var(--amber, #c98a00)",
    title:
      "Its date has passed but it isn't marked completed, so projections no longer count it. " +
      "If it happened, set the status to Completed. If it slipped, move the date.",
  },
};

function EventRow({
  evt,
  state,
  onEdit,
  onDelete,
}: {
  evt: CashflowEvent;
  state: EventState;
  onEdit: (evt: CashflowEvent) => void;
  onDelete: (id: string) => void;
}) {
  const dim = state === "done" || state === "cancelled";
  const chip = state === "upcoming" ? null : STATE_CHIP[state];
  const chipLabel =
    state === "done" ? (evt.event_type === "income" ? "received" : "paid")
    : state === "date-passed" ? "date passed"
    : state === "cancelled" ? "cancelled"
    : evt.status;
  return (
    <div
      className="flex flex-wrap items-center justify-between gap-y-1.5 p-3 rounded border border-[rgba(42,42,62,0.3)] hover:bg-[rgba(255,255,255,0.02)] transition-colors"
      style={dim ? { opacity: 0.45, filter: "saturate(0.6)" } : undefined}
    >
      <div className="flex items-center gap-3 min-w-0 basis-full sm:basis-auto">
        <span
          className="inline-block px-2 py-0.5 rounded text-[10px] uppercase tracking-wider font-medium"
          style={{
            background:
              evt.event_type === "income"
                ? "rgba(0,212,170,0.15)"
                : "rgba(255,77,106,0.15)",
            color: evt.event_type === "income" ? "var(--green)" : "var(--red)",
          }}
        >
          {evt.event_type}
        </span>
        <div className="min-w-0">
          <div className="text-sm text-[var(--text-primary)] truncate">
            {evt.name}
          </div>
          <div className="text-[10px] text-[var(--text-secondary)]">
            {evt.date}
            {evt.is_recurring &&
              ` / ${evt.recurrence} → ${evt.end_date ?? "ongoing"}`}
            {evt.probability < 1 &&
              ` / ${(evt.probability * 100).toFixed(0)}% likely`}
          </div>
        </div>
      </div>
      <div className="flex items-center gap-3 ml-auto">
        <span
          className="font-mono text-sm font-bold"
          style={{
            color: evt.event_type === "income" ? "var(--green)" : "var(--red)",
          }}
        >
          {evt.event_type === "income" ? "+" : "-"}
          {formatCurrency(evt.amount)}
          {evt.live_amount_cents != null && (
            <span className="block text-[10px] font-normal text-[var(--text-secondary)]">today's balance</span>
          )}
        </span>
        <span
          className="inline-block px-1.5 py-0.5 rounded text-[9px] uppercase tracking-wider"
          title={chip?.title}
          style={{
            background: chip
              ? chip.bg
              : evt.status === "confirmed"
              ? "rgba(0,212,170,0.1)"
              : "rgba(77,142,255,0.1)",
            color: chip
              ? chip.fg
              : evt.status === "confirmed"
              ? "var(--green)"
              : "var(--blue)",
          }}
        >
          {chipLabel}
        </span>
        <button
          className="text-[var(--text-secondary)] hover:text-[var(--blue)] transition-colors text-sm"
          onClick={() => onEdit(evt)}
          title="Edit event"
        >
          ✎
        </button>
        <button
          className="text-[var(--text-secondary)] hover:text-[var(--red)] transition-colors text-xs"
          onClick={() => onDelete(evt.id)}
          title="Delete event"
        >
          x
        </button>
      </div>
    </div>
  );
}

function EventsList({
  events,
  onEdit,
  onDelete,
}: {
  events: CashflowEvent[];
  onEdit: (evt: CashflowEvent) => void;
  onDelete: (id: string) => void;
}) {
  const [showPast, setShowPast] = useState(false);

  const { upcoming, past } = useMemo(() => {
    const today = todayISO();
    const up: CashflowEvent[] = [];
    const ps: CashflowEvent[] = [];
    for (const evt of events) {
      (eventState(evt, today) === "upcoming" ? up : ps).push(evt);
    }
    // Upcoming sorted asc by date, past sorted desc (most recent first).
    up.sort((a, b) => a.date.localeCompare(b.date));
    ps.sort((a, b) => b.date.localeCompare(a.date));
    return { upcoming: up, past: ps };
  }, [events]);

  return (
    <div className="lg:col-span-3 bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-sm font-medium text-[var(--text-secondary)]">
          Cash Flow Events
        </h3>
        <span className="text-xs text-[var(--text-secondary)]">
          {upcoming.length} upcoming
          {past.length > 0 && ` / ${past.length} past`}
        </span>
      </div>

      <div className="space-y-2">
        {upcoming.map((evt) => (
          <EventRow
            key={evt.id}
            evt={evt}
            state="upcoming"
            onEdit={onEdit}
            onDelete={onDelete}
          />
        ))}
        {events.length === 0 && (
          <div className="text-center text-sm text-[var(--text-secondary)] py-6">
            No events yet. Add your first cash flow event.
          </div>
        )}
      </div>

      {past.length > 0 && (
        <div className="mt-4 pt-3 border-t border-[var(--border)]">
          <button
            className="text-[11px] uppercase tracking-wider text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition-colors mb-2"
            onClick={() => setShowPast((v) => !v)}
          >
            {showPast ? "▾" : "▸"} Past events ({past.length})
          </button>
          {showPast && (
            <div className="space-y-2">
              {past.map((evt) => (
                <EventRow
                  key={evt.id}
                  evt={evt}
                  state={eventState(evt, todayISO())}
                  onEdit={onEdit}
                  onDelete={onDelete}
                />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Main Page                                                          */
/* ------------------------------------------------------------------ */
/** One plan sale as the projection applies it: the cash it lands and what it does
 *  to monthly spending. A sale already closed lands nothing; it only still trims the
 *  90-day spending figure while that window remembers the home. */
function saleSummary(s: ScenarioSale): string {
  const name = s.key.replace(/_/g, " ");
  const perMonth = s.burn_change
    ? `spending ${s.burn_change < 0 ? "−" : "+"}${formatCurrency(Math.abs(s.burn_change))}/mo`
    : "";
  if (s.closed) return perMonth ? `${name} sold (${perMonth} off the 90-day figure)` : `${name} sold`;
  return `${name} ${fmtMonthYear(s.month)} (+${fmtCompact(s.net_proceeds)} → ${s.proceeds_to}${perMonth ? `, then ${perMonth}` : ""})`;
}

export default function RunwayPage() {
  const { data: fireConfig } = useFireConfig();

  // Committed overrides — these drive the API query. Undefined = let the
  // backend derive income/burn from actual transaction data.
  const [incomeOverride, setIncomeOverride] = useState<number | undefined>(
    undefined,
  );
  const [burnOverride, setBurnOverride] = useState<number | undefined>(
    undefined,
  );
  // Draft text in the input fields — only committed on blur/Enter
  const [incomeDraft, setIncomeDraft] = useState<string>("");
  const [burnDraft, setBurnDraft] = useState<string>("");

  // Seed income/burn once from the SAVED defaults (custom_assumptions.runway,
  // written by "Save as default"). Nothing saved → no override: income comes
  // from declared sources, burn from the trailing 90 days with planned-event
  // payments excluded (the backend defaults). The old fallback seeded the burn
  // from target spending, so the page showed a plan number as if it were actuals.
  const savedDefaults = (fireConfig?.custom_assumptions?.runway ?? {}) as {
    monthly_income?: number | null;
    monthly_burn?: number | null;
  };
  const seeded = useRef(false);
  useEffect(() => {
    if (seeded.current || !fireConfig) return;
    const runway = (fireConfig.custom_assumptions?.runway ?? {}) as Record<string, number>;
    const seedIncome = runway.monthly_income;
    const seedBurn = runway.monthly_burn;
    // A saved 0 is a real override ("no income"); only null/absent means unset.
    if (seedIncome != null && seedIncome >= 0) {
      setIncomeDraft(String(seedIncome));
      setIncomeOverride(seedIncome);
    }
    if (seedBurn != null && seedBurn >= 0) {
      setBurnDraft(String(seedBurn));
      setBurnOverride(seedBurn);
    }
    seeded.current = true;
  }, [fireConfig]);

  const [showAddModal, setShowAddModal] = useState(false);
  const [editingEvent, setEditingEvent] = useState<CashflowEvent | null>(null);

  const commitIncome = () => {
    const v = parseFloat(incomeDraft);
    setIncomeOverride(isNaN(v) || incomeDraft === "" ? undefined : v);
  };
  const commitBurn = () => {
    const v = parseFloat(burnDraft);
    setBurnOverride(isNaN(v) || burnDraft === "" ? undefined : v);
  };

  // Queries
  const {
    data: runway,
    isLoading: runwayLoading,
  } = useRunway(24, incomeOverride, burnOverride);
  const { data: events, isLoading: eventsLoading } = useCashflowEvents();
  const createEvent = useCreateCashflowEvent();
  const updateConfig = useUpdateFireConfig();
  const updateEvent = useUpdateCashflowEvent();
  const deleteEvent = useDeleteCashflowEvent();

  // Chart data — a "now" point (today's cash), then each month's ENDING
  // cash. A month's events are already inside its ending balance, so the
  // marker sits on the tick of the month the event happens in (the old
  // start-of-month points pushed every marker onto the following month's tick).
  const chartData = useMemo(() => {
    if (!runway?.projection?.length) return [];
    return [
      { month: NOW, cash: runway.projection[0].starting_cash, events: [] as string[] },
      ...runway.projection.map((p) => ({
        month: p.month,
        cash: p.ending_cash,
        events: p.events,
      })),
    ];
  }, [runway]);

  const eventPoints = useMemo(
    () => chartData.filter((p) => p.events.length > 0),
    [chartData],
  );

  // Marker groups for the chart: enrich the projection's bare event names
  // with amount/date/probability by joining against the full event objects.
  const markerGroups = useMemo<EventMarkerGroup[]>(() => {
    const byName = new Map((events ?? []).map((e) => [e.name, e]));
    const saleByMonth = new Map((runway?.scenario_sales ?? []).map((s) => [s.month, s]));
    return eventPoints.map((p) => ({
      x: p.month,
      y: p.cash,
      events: p.events.map((name) => {
        const ev = byName.get(name);
        const sale = !ev && name.startsWith("Sell ") ? saleByMonth.get(p.month) : undefined;
        return {
          label: name,
          amount: ev
            ? (ev.event_type === "expense" ? -ev.amount : ev.amount)
            : sale?.net_proceeds,
          date: ev?.date ?? sale?.month,
          probability: ev?.probability,
        };
      }),
    }));
  }, [eventPoints, events, runway]);

  const { markers: eventMarkers, overlay: eventOverlay, wrapperProps: chartWrapperProps } =
    useEventMarkers(markerGroups, {
      defaultColor: "var(--yellow)",
      xLabel: (m) => (m === NOW ? "Now" : fmtMonthYear(String(m), "long")),
    });

  // Y-axis position of the zero line as a fraction from the top (0..1).
  // Used to split the area + stroke gradients into a green region above
  // zero and a red region below. Falls back to 1 (all green) when cash
  // never goes negative across the projection.
  const zeroOffset = useMemo(() => {
    if (chartData.length === 0) return 1;
    const values = chartData.map((d) => d.cash);
    const yMax = Math.max(0, ...values);
    const yMin = Math.min(0, ...values);
    if (yMax === yMin) return 1;
    return yMax / (yMax - yMin);
  }, [chartData]);

  // Negative-cash window summary for the alert banner
  const negativeWindow = useMemo(() => {
    if (!runway?.projection) return null;
    const negs = runway.projection.filter((p) => p.starting_cash < 0 || p.ending_cash < 0);
    if (negs.length === 0) return null;
    const trough = Math.min(
      ...runway.projection.map((p) => Math.min(p.starting_cash, p.ending_cash)),
    );
    return {
      first: negs[0].month,
      last: negs[negs.length - 1].month,
      trough,
      months: negs.length,
    };
  }, [runway]);

  // Income/expense bar data for current month view
  const barData = useMemo(() => {
    if (!runway?.projection || runway.projection.length < 2) return [];
    // Show next 6 months of income vs expenses
    const monthNames = [
      "Jan", "Feb", "Mar", "Apr", "May", "Jun",
      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    return runway.projection.slice(0, 6).map((p) => ({
      month: monthNames[parseInt(p.month.slice(5), 10) - 1],
      income: p.income,
      expenses: p.expenses,
    }));
  }, [runway]);

  if (runwayLoading || eventsLoading) {
    return (
      <Layout>
        <div className="flex items-center justify-center h-64 text-[var(--text-secondary)]">
          Loading runway projection...
        </div>
      </Layout>
    );
  }

  if (!runway) {
    return (
      <Layout>
        <div className="flex items-center justify-center h-64 text-[var(--red)]">
          Failed to load runway data
        </div>
      </Layout>
    );
  }

  const zeroDate = runway.cash_zero_date ? fmtDate(runway.cash_zero_date) : null;
  const excludedPerMonth = Math.max(0, (runway.trailing_burn_raw ?? runway.trailing_burn) - runway.trailing_burn);
  const hasSavedDefaults = savedDefaults.monthly_income != null || savedDefaults.monthly_burn != null;
  const savedMatchesCurrent =
    (savedDefaults.monthly_income ?? undefined) === incomeOverride &&
    (savedDefaults.monthly_burn ?? undefined) === burnOverride;

  return (
    <Layout>
      <div className="space-y-6">
        {/* Header */}
        <div className="flex items-start justify-between">
          <div>
            <h2 className="text-xl font-semibold text-[var(--text-primary)] tracking-tight">
              Cash Runway
            </h2>
            <p className="text-sm text-[var(--text-secondary)] mt-1">
              Monthly cash projection with known events
            </p>
          </div>
          <button
            className="px-3 py-1.5 text-xs bg-[var(--bg-secondary)] border border-[var(--border)] rounded text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:border-[var(--green)] transition-colors"
            onClick={() => setShowAddModal(true)}
          >
            + Add Event
          </button>
        </div>

        {/* Hero Stats */}
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-4">
          <StatCard
            label="Liquid Cash"
            value={formatCurrency(runway.current_cash)}
            color="var(--text-primary)"
          />
          <StatCard
            label="Cash Zero"
            value={zeroDate ?? "Never"}
            color={zeroDate ? "var(--red)" : "var(--green)"}
            sub={
              runway.cash_zero_date
                ? `${Math.round((parseLocalDate(runway.cash_zero_date).getTime() - Date.now()) / (30.44 * 24 * 60 * 60 * 1000))} months`
                : runway.net_monthly >= 0
                  ? "Positive cash flow"
                  : "Holds through 24 mo — planned events cover the gap"
            }
          />
          <StatCard
            label="Net Monthly"
            value={formatCurrency(runway.net_monthly)}
            color={runway.net_monthly >= 0 ? "var(--green)" : "var(--red)"}
          />
          <StatCard
            label="Monthly Income"
            value={formatCurrency(runway.monthly_income)}
            color="var(--green)"
            sub={`${runway.income_provenance === "override" ? "Your override" : "From income sources"} · received last 90d: ${formatCurrency(runway.trailing_income)}/mo`}
          />
          <StatCard
            label="Monthly Burn"
            value={formatCurrency(runway.monthly_burn)}
            color="var(--red)"
            sub={`Trailing: ${formatCurrency(runway.trailing_burn)}`}
          />
        </div>

        {/* Baseline Controls */}
        <div className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
          <h3 className="text-xs uppercase tracking-wider text-[var(--text-secondary)] mb-3">
            Baseline Overrides
          </h3>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 items-end">
            <div>
              <label className="block text-xs text-[var(--text-secondary)] mb-1">
                Monthly Income ($)
              </label>
              <input
                type="number"
                className="w-full bg-[var(--bg-secondary)] border border-[var(--border)] rounded px-3 py-2 text-sm text-[var(--text-primary)] font-mono focus:outline-none focus:border-[var(--blue)] transition-colors"
                value={incomeDraft}
                onChange={(e) => setIncomeDraft(e.target.value)}
                onBlur={commitIncome}
                onKeyDown={(e) => e.key === "Enter" && commitIncome()}
                placeholder="From income sources"
              />
              <span
                className="text-[10px] text-[var(--text-secondary)] mt-0.5 block truncate"
                title={`Income sources: ${formatCurrency(runway.modeled_income ?? runway.monthly_income)}/mo · received last 90d: ${formatCurrency(runway.trailing_income)}/mo`}
              >
                Income sources: {formatCurrency(runway.modeled_income ?? runway.monthly_income)}/mo
                {" · "}received last 90d: {formatCurrency(runway.trailing_income)}/mo
              </span>
            </div>
            <div>
              <label className="block text-xs text-[var(--text-secondary)] mb-1">
                Monthly Burn ($)
                <InfoTip label="Monthly Burn">
                  Everything you spend in a month as of today, all in: every home you still own,
                  health insurance, the rest. Leave it empty to use your last 90 days. The
                  projection changes it for two things only: a home your plan sells later takes
                  its cost off from that month, and dated events are added in their month. A home
                  already sold is never subtracted from a number you type here.
                </InfoTip>
              </label>
              <input
                type="number"
                className="w-full bg-[var(--bg-secondary)] border border-[var(--border)] rounded px-3 py-2 text-sm text-[var(--text-primary)] font-mono focus:outline-none focus:border-[var(--blue)] transition-colors"
                value={burnDraft}
                onChange={(e) => setBurnDraft(e.target.value)}
                onBlur={commitBurn}
                onKeyDown={(e) => e.key === "Enter" && commitBurn()}
                placeholder="Use trailing average"
              />
              <span
                className="text-[10px] text-[var(--text-secondary)] mt-0.5 block truncate"
                title={`Trailing 90d: ${formatCurrency(runway.trailing_burn)}/mo${excludedPerMonth > 0 ? ` · excl. ${formatCurrency(excludedPerMonth)}/mo planned events` : ""}`}
              >
                Trailing 90d: {formatCurrency(runway.trailing_burn)}/mo
                {excludedPerMonth > 0 && ` · excl. ${formatCurrency(excludedPerMonth)}/mo planned events`}
              </span>
            </div>
            <div className="col-span-2 flex flex-wrap items-center gap-2">
              <button
                className="px-4 py-2 text-xs rounded border border-[var(--border)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:border-[var(--blue)] transition-colors disabled:opacity-40 disabled:pointer-events-none"
                disabled={savedMatchesCurrent || updateConfig.isPending}
                onClick={() =>
                  updateConfig.mutate({
                    // JSON Merge Patch: null deletes a key (the server merges).
                    custom_assumptions: {
                      runway:
                        incomeOverride == null && burnOverride == null
                          ? null
                          : { monthly_income: incomeOverride ?? null, monthly_burn: burnOverride ?? null },
                    },
                  } as Partial<FireConfig>)
                }
                title="Remember these values: the Runway opens with them next time"
              >
                Save as default
              </button>
              <button
                className="px-4 py-2 text-xs rounded border border-[var(--border)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:border-[var(--blue)] transition-colors"
                onClick={() => {
                  setIncomeOverride(undefined);
                  setBurnOverride(undefined);
                  setIncomeDraft("");
                  setBurnDraft("");
                }}
              >
                Clear Overrides
              </button>
              <span className="text-[10px] text-[var(--text-secondary)] basis-full">
                {hasSavedDefaults ? (
                  <>
                    Saved default:{" "}
                    {savedDefaults.monthly_income != null && `income ${formatCurrency(savedDefaults.monthly_income)}`}
                    {savedDefaults.monthly_income != null && savedDefaults.monthly_burn != null && " · "}
                    {savedDefaults.monthly_burn != null && `burn ${formatCurrency(savedDefaults.monthly_burn)}`}
                    {" — "}
                    <button
                      className="underline hover:text-[var(--text-primary)]"
                      onClick={() =>
                        updateConfig.mutate({ custom_assumptions: { runway: null } } as Partial<FireConfig>)
                      }
                    >
                      remove
                    </button>
                  </>
                ) : (
                  "No saved default — income from your sources, burn from the last 90 days"
                )}
              </span>
            </div>
          </div>
          {runway.burn_exclusions && runway.burn_exclusions.length > 0 && (
            <details className="mt-3 text-[11px] text-[var(--text-secondary)]">
              <summary className="cursor-pointer select-none">
                Left out of the trailing burn: {runway.burn_exclusions.length} payment
                {runway.burn_exclusions.length > 1 ? "s" : ""} that paid a planned event (raw
                average {formatCurrency(runway.trailing_burn_raw ?? runway.trailing_burn)}/mo)
              </summary>
              <div className="mt-1.5 space-y-0.5 pl-3">
                {runway.burn_exclusions.map((ex) => (
                  <div key={`${ex.event_name}-${ex.date}`} className="flex gap-2">
                    <span className="text-[var(--text-primary)]">{ex.event_name.trim()}</span>
                    <span className="font-mono">{formatCurrency(ex.amount)}</span>
                    <span className="opacity-60">
                      {ex.merchant && `(${ex.merchant})`} {fmtDate(ex.date)}
                    </span>
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>

        {/* Cash Flow Projection Chart */}
        <div className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
          <div className="flex items-center justify-between mb-3">
            <div>
              <h3 className="text-sm font-medium text-[var(--text-secondary)]">
                Cash Balance Projection
              </h3>
              {!!runway.scenario_sales?.length && (
                <p className="text-[11px] text-[var(--text-secondary)] mt-0.5">
                  Property sales from {runway.scenario_name ? `scenario "${runway.scenario_name}"` : "your plan"}:{" "}
                  {runway.scenario_sales.map(saleSummary).join(" · ")}
                </p>
              )}
            </div>
            {negativeWindow && (
              <div
                className="text-[11px] px-2.5 py-1 rounded border font-mono"
                style={{
                  background: "rgba(176,74,86,0.08)",
                  borderColor: "rgba(176,74,86,0.3)",
                  color: "var(--red)",
                }}
                title="Months where projected cash drops below zero"
              >
                Negative window: {negativeWindow.first} → {negativeWindow.last}
                {" / "}
                trough {formatCurrency(negativeWindow.trough)}
                {" / "}
                {negativeWindow.months} mo
              </div>
            )}
          </div>
          <div {...chartWrapperProps}>
          <ResponsiveContainer width="100%" height={340}>
            <AreaChart
              data={chartData}
              margin={{ top: 30, right: 10, left: 10, bottom: 0 }}
            >
              <defs>
                {/* Split fill: green above zero, red below. zeroOffset is
                    the relative Y position of the zero line (0=top, 1=bottom). */}
                <linearGradient id="runwayFill" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="#2e8b6e" stopOpacity={0.35} />
                  <stop offset={zeroOffset} stopColor="#2e8b6e" stopOpacity={0.05} />
                  <stop offset={zeroOffset} stopColor="#b04a56" stopOpacity={0.08} />
                  <stop offset="100%" stopColor="#b04a56" stopOpacity={0.4} />
                </linearGradient>
                {/* Hard split for the line stroke at the zero crossing */}
                <linearGradient id="runwayStroke" x1="0" y1="0" x2="0" y2="1">
                  <stop offset={zeroOffset} stopColor="var(--green)" />
                  <stop offset={zeroOffset} stopColor="var(--red)" />
                </linearGradient>
              </defs>
              <CartesianGrid
                strokeDasharray="3 3"
                stroke="rgba(42,42,62,0.5)"
              />
              <XAxis
                dataKey="month"
                stroke="#5c5c6a"
                tick={{ fontSize: 11, fill: "#5c5c6a" }}
                tickFormatter={(v: string, index: number) => {
                  if (v === NOW) return "Now";
                  const [y, m] = v.split("-");
                  const monthNames = [
                    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
                  ];
                  const name = monthNames[parseInt(m, 10) - 1];
                  // Show year on the first month tick and at every January.
                  return index === 1 || m === "01"
                    ? `${name} '${y.slice(2)}`
                    : name;
                }}
              />
              <YAxis
                stroke="#5c5c6a"
                tickFormatter={fmtAxis}
                width={65}
                tick={{ fontSize: 11, fill: "#5c5c6a" }}
              />
              <Tooltip
                {...TOOLTIP_STYLE}
                labelFormatter={(month) =>
                  month === NOW ? "Today" : `End of ${fmtMonthYear(String(month), "long")}`
                }
                formatter={(value, name) => [
                  formatCurrency(Number(value)),
                  name === "cash" ? "Cash" : String(name),
                ]}
              />
              <ReferenceLine
                y={0}
                stroke="var(--red)"
                strokeWidth={1.5}
                strokeDasharray="6 3"
                label={{
                  value: "ZERO",
                  position: "right",
                  fill: "var(--red)",
                  fontSize: 10,
                }}
              />
              {eventMarkers}
              <Area
                type="monotone"
                dataKey="cash"
                stroke="url(#runwayStroke)"
                strokeWidth={2}
                fill="url(#runwayFill)"
                baseValue={0}
                dot={false}
              />
            </AreaChart>
          </ResponsiveContainer>
          {eventOverlay}
          </div>
        </div>

        {/* Two-column: Income/Expense Bars + Events */}
        <div className="grid grid-cols-1 lg:grid-cols-5 gap-6">
          {/* Income vs Expenses (next 6 months) */}
          <div className="lg:col-span-2 bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
            <h3 className="text-sm font-medium text-[var(--text-secondary)] mb-3">
              Income vs Expenses (6 mo)
            </h3>
            <ResponsiveContainer width="100%" height={320}>
              <BarChart
                data={barData}
                margin={{ top: 5, right: 5, left: 5, bottom: 5 }}
              >
                <CartesianGrid
                  strokeDasharray="3 3"
                  stroke="rgba(42,42,62,0.3)"
                  vertical={false}
                />
                <XAxis
                  dataKey="month"
                  stroke="#5c5c6a"
                  tick={{ fontSize: 10, fill: "#5c5c6a" }}
                />
                <YAxis
                  stroke="#5c5c6a"
                  tickFormatter={fmtAxis}
                  tick={{ fontSize: 10, fill: "#5c5c6a" }}
                  width={50}
                />
                <Tooltip
                  {...TOOLTIP_STYLE}
                  formatter={(value) => formatCurrency(Number(value))}
                />
                <Bar dataKey="income" fill="var(--green)" fillOpacity={0.7} radius={[3, 3, 0, 0]} />
                <Bar dataKey="expenses" fill="var(--red)" fillOpacity={0.7} radius={[3, 3, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>

          {/* Events List */}
          <EventsList
            events={events ?? []}
            onEdit={(evt) => setEditingEvent(evt)}
            onDelete={(id) => deleteEvent.mutate(id)}
          />
        </div>

        {/* Monthly Projection Table */}
        <div className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
          <h3 className="text-sm font-medium text-[var(--text-secondary)] mb-3">
            Monthly Projection
          </h3>
          <div className="max-h-[400px] overflow-y-auto overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-[var(--border)]">
                  {[
                    "Month",
                    "Starting Cash",
                    "Income",
                    "Expenses",
                    "Net",
                    "Ending Cash",
                    "Events",
                  ].map((h) => (
                    <th
                      key={h}
                      className="py-2 px-3 text-left font-medium text-[var(--text-secondary)] uppercase tracking-wider text-[10px]"
                    >
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {runway.projection.map((row) => {
                  const isNeg = row.ending_cash < 0;
                  return (
                    <tr
                      key={row.month}
                      className="border-b border-[rgba(42,42,62,0.3)] hover:bg-[rgba(255,255,255,0.02)] transition-colors"
                      style={{
                        background: isNeg
                          ? "rgba(255,77,106,0.04)"
                          : undefined,
                      }}
                    >
                      <td className="py-2 px-3 font-mono text-[var(--text-primary)]">
                        {row.month}
                        {row.from_day != null && (
                          <span
                            className="ml-1.5 text-[10px] text-[var(--text-secondary)]"
                            title="Rest of this month only — spending and income that already cleared are in the starting cash"
                          >
                            from {row.from_day}
                          </span>
                        )}
                      </td>
                      <td className="py-2 px-3 font-mono text-[var(--text-primary)]">
                        {formatCurrency(row.starting_cash)}
                      </td>
                      <td className="py-2 px-3 font-mono text-[var(--green)]">
                        {formatCurrency(row.income)}
                      </td>
                      <td className="py-2 px-3 font-mono text-[var(--red)]">
                        {formatCurrency(row.expenses)}
                      </td>
                      <td
                        className="py-2 px-3 font-mono font-bold"
                        style={{
                          color: row.net >= 0 ? "var(--green)" : "var(--red)",
                        }}
                      >
                        {row.net >= 0 ? "+" : ""}
                        {formatCurrency(row.net)}
                      </td>
                      <td
                        className="py-2 px-3 font-mono font-bold"
                        style={{
                          color: row.ending_cash >= 0 ? "var(--green)" : "var(--red)",
                        }}
                      >
                        {formatCurrency(row.ending_cash)}
                      </td>
                      <td className="py-2 px-3">
                        <div className="flex flex-wrap gap-1">
                          {row.events.map((evt, i) => (
                            <span
                              key={i}
                              className="inline-block px-1.5 py-0.5 rounded text-[9px] bg-[rgba(77,142,255,0.1)] text-[var(--blue)] truncate max-w-[140px]"
                            >
                              {evt}
                            </span>
                          ))}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Event Modal — handles both add and edit */}
      {(showAddModal || editingEvent) && (
        <EventModal
          initial={editingEvent ?? undefined}
          onClose={() => {
            setShowAddModal(false);
            setEditingEvent(null);
          }}
          onSubmit={(data) => {
            if (editingEvent) {
              updateEvent.mutate({ id: editingEvent.id, data });
            } else {
              createEvent.mutate(data);
            }
            setShowAddModal(false);
            setEditingEvent(null);
          }}
        />
      )}
    </Layout>
  );
}
