import { useMemo, useState } from "react";
import Segmented from "../Segmented";
import { formatCurrency as fmt } from "../../utils/formatting";
import { parseLocalDate } from "../../utils/dates";
import type { TrackerTransaction, TrackerTransactionsData } from "../../types/spending";

type View = "vendor" | "date";

interface Vendor {
  key: string;
  name: string;
  total: number;
  items: TrackerTransaction[]; // newest first, as the API returns them
  categories: string[];
}

/** One vendor, however the bank spells it: "OscarHealth" and "Oscar Health" are one. */
function vendorKey(merchant: string | null): string {
  const name = (merchant ?? "").trim().toLowerCase();
  return name.replace(/[^\p{L}\p{N}]/gu, "") || name || "unnamed";
}

/** Largest total first: the review question is "where did it go". */
function groupByVendor(transactions: TrackerTransaction[]): Vendor[] {
  const byKey = new Map<string, Vendor>();
  for (const tx of transactions) {
    const key = vendorKey(tx.merchant);
    let v = byKey.get(key);
    if (!v) {
      v = { key, name: tx.merchant || "—", total: 0, items: [], categories: [] };
      byKey.set(key, v);
    }
    v.total += tx.amount;
    v.items.push(tx);
    if (!v.categories.includes(tx.category)) v.categories.push(tx.category);
  }
  return [...byKey.values()].sort((a, b) => b.total - a.total);
}

function CategoryBadge({ label, discretionary }: { label: string; discretionary: boolean }) {
  return (
    <span
      className={`text-[10px] px-1.5 py-0.5 rounded shrink-0 ${
        discretionary
          ? "bg-[rgba(255,192,77,0.15)] text-[var(--yellow)]"
          : "bg-[rgba(136,136,160,0.15)] text-[var(--text-secondary)]"
      }`}
    >
      {label}
    </span>
  );
}

const FIRST_COL = "text-xs text-[var(--text-secondary)] font-mono w-[68px] shrink-0";

export default function ExpenseFeed({
  data,
  categoryFilter,
  properties,
  onAssign,
}: {
  data: TrackerTransactionsData | undefined;
  categoryFilter: string | undefined;
  properties: { id: string; name: string }[] | undefined;
  onAssign: (tx: TrackerTransaction, propertyId: string) => void;
}) {
  const [view, setView] = useState<View>("vendor");
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const vendors = useMemo(() => groupByVendor(data?.transactions ?? []), [data]);

  const toggle = (key: string) =>
    setOpen((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });

  // `under` = the open vendor this row sits in: its name, and its category when
  // there is only one, are already on the vendor's line.
  const row = (tx: TrackerTransaction, under?: Vendor) => (
    <div
      key={tx.id}
      className="group flex items-center justify-between py-2 px-3 rounded hover:bg-[var(--bg-secondary)] transition-colors"
    >
      <div className="flex items-center gap-3 min-w-0">
        <span className={FIRST_COL}>
          {parseLocalDate(tx.date).toLocaleDateString("en-US", { month: "short", day: "numeric" })}
        </span>
        {!under && (
          <span className="text-sm text-[var(--text-primary)] truncate max-w-[240px]">
            {tx.merchant || "—"}
          </span>
        )}
        {(!under || under.categories.length > 1) && (
          <CategoryBadge label={tx.category} discretionary={tx.is_discretionary} />
        )}
      </div>
      <div className="flex items-center gap-3 shrink-0 ml-3">
        {/* Move to property — pulls a leaked property charge out of the Tracker */}
        {properties && properties.length > 0 && (
          <select
            value=""
            title="Assign to a property (removes it from the Tracker)"
            onChange={(e) => e.target.value && onAssign(tx, e.target.value)}
            className="input hidden sm:block opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity text-[11px]"
          >
            <option value="">→ property…</option>
            {properties.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        )}
        <span className="text-sm font-mono font-medium text-[var(--text-primary)]">{fmt(tx.amount)}</span>
      </div>
    </div>
  );

  const vendorRow = (v: Vendor) => {
    if (v.items.length === 1) return row(v.items[0]);
    const isOpen = open.has(v.key);
    return (
      <div key={v.key}>
        <button
          type="button"
          onClick={() => toggle(v.key)}
          aria-expanded={isOpen}
          className="w-full flex items-center justify-between py-2 px-3 rounded text-left hover:bg-[var(--bg-secondary)] transition-colors"
        >
          <span className="flex items-center gap-3 min-w-0">
            <span className={`${FIRST_COL} flex items-center gap-1.5`}>
              <svg
                viewBox="0 0 8 8"
                width="8"
                height="8"
                aria-hidden="true"
                className={`transition-transform ${isOpen ? "rotate-90" : ""}`}
              >
                <path d="M2 0.5 6 4 2 7.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
              </svg>
              <span aria-label={`${v.items.length} transactions`}>&times;{v.items.length}</span>
            </span>
            <span className="text-sm text-[var(--text-primary)] truncate max-w-[240px]">{v.name}</span>
            <CategoryBadge
              label={v.categories.length === 1 ? v.categories[0] : `${v.categories.length} categories`}
              discretionary={v.items.some((t) => t.is_discretionary)}
            />
          </span>
          <span className="text-sm font-mono font-medium text-[var(--text-primary)] shrink-0 ml-3">
            {fmt(v.total)}
          </span>
        </button>
        {isOpen && (
          <div className="ml-4 mb-1 border-l border-[var(--border)]">{v.items.map((tx) => row(tx, v))}</div>
        )}
      </div>
    );
  };

  return (
    <div className="bg-[var(--bg-card)] border border-[var(--border)] rounded-lg p-4">
      <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
        <div className="flex flex-wrap items-center gap-3">
          <h3 className="text-sm font-medium text-[var(--text-secondary)]">
            Every Expense{" "}
            {categoryFilter && <span className="text-[var(--blue)]">&middot; {categoryFilter}</span>}
          </h3>
          <Segmented<View>
            value={view}
            onChange={setView}
            options={[
              { value: "vendor", label: "By vendor" },
              { value: "date", label: "By date" },
            ]}
          />
        </div>
        {data && (
          <span className="text-xs text-[var(--text-secondary)]">
            {view === "vendor" && <>{vendors.length} vendors &middot; </>}
            {data.total_count} transactions &middot; {fmt(data.total_amount)}
          </span>
        )}
      </div>

      {data && data.transactions.length > 0 ? (
        <div className="space-y-0.5 max-h-[480px] overflow-y-auto pr-1">
          {view === "vendor" ? vendors.map(vendorRow) : data.transactions.map((tx) => row(tx))}
        </div>
      ) : (
        <div className="flex items-center justify-center h-[120px] text-[var(--text-secondary)] text-sm">
          {data ? "No transactions found" : "Loading..."}
        </div>
      )}
    </div>
  );
}
