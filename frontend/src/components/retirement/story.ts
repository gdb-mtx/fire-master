// The plan told in chapters: a new one starts whenever something changes how the
// bills are paid (a home sells, 59½, Social Security, Medicare, a spending step).
// Pure functions on the plan in model.ts, so a different scenario, budget or balance
// writes different chapters. No fixed text about any one plan.

import { spendable, sourceWord, type Plan, type Row, type SourceKey } from "./model";
import { capitalize, listJoin, money, monthName, numberWord, plural, tidyLabel, wholeAge } from "./format";
import type { ProjectionInput, ProjectionMilestone } from "../../types/fire";

export interface Chapter {
  from: number; // first month offset
  to: number; // last month offset
  title: string;
  span: string; // "Jul 2028 to Jul 2032"
  ages: string; // "age 55 to 59"
  text: string;
  bad: boolean; // bills go unpaid somewhere in it
}

/** Boundaries closer than this to a chapter's start join it: two homes sold a year
 * apart are one change, not a one-year chapter. */
const FOLD_MONTHS = 18;

type Start = { word: string; x: ProjectionMilestone };

/** How a milestone reads as the start of a chapter; null when it doesn't start one. */
function opens(p: Plan, x: ProjectionMilestone): string | null {
  if (x.kind === "sale") return "sale";
  if (x.kind !== "age") return null;
  if (x.label === "Age 59½") return p.openAllIras || !p.hasIraA ? "the IRAs open" : "one IRA opens";
  if (x.label.startsWith("Medicare")) return "Medicare starts";
  if (x.label.startsWith("Spending steps")) return x.label.replace("Spending steps to", "spending steps down to");
  return x.label.startsWith("Social Security") ? x.label : null; // required withdrawals change little
}

function titleOf(starts: Start[]): string {
  const homes = starts.filter((s) => s.word === "sale").map((s) => s.x.label.replace(/ sold$/, ""));
  const sold = homes.length > 3 ? `${numberWord(homes.length)} homes sell`
    : homes.length ? `${listJoin(homes)} ${homes.length > 1 ? "sell" : "sells"}` : "";
  return capitalize([sold, ...starts.filter((s) => s.word !== "sale").map((s) => s.word)].filter(Boolean).join(", "));
}

const sum = (rows: Row[], f: (r: Row) => number) => rows.reduce((t, r) => t + f(r), 0);
const mean = (rows: Row[], f: (r: Row) => number) => sum(rows, f) / rows.length;
/** A monthly average, to the nearest $100: closer would claim more than an average knows. */
const about = (v: number) => money(Math.round(v / 100) * 100);
/** Cash spent on bills: what left cash, less what only moved into the brokerage or came back. */
const cashSpent = (rows: Row[]) => Math.max(0, sum(rows, (r) => r.fromCash - r.invested - r.toCash));

/** "The brokerage pays most of it, $7,100 a month, then the RRIF $1,900 and rent $830." */
function payers(p: Plan, rows: Row[]): string {
  const all = ([
    ["income", mean(rows, (r) => r.inc)], ["ss", mean(rows, (r) => r.ss)], ["ira", mean(rows, (r) => r.fIra)],
    ["rrif", mean(rows, (r) => r.fRrif)], ["brk", mean(rows, (r) => r.fBrk)], ["cash", cashSpent(rows) / rows.length],
  ] as [SourceKey, number][]).filter((x) => x[1] >= 50).sort((a, b) => b[1] - a[1]);
  if (!all.length) return "";
  const total = all.reduce((t, x) => t + x[1], 0);
  const top = all.slice(0, 3).filter((x, i) => i === 0 || x[1] / total >= 0.05);
  const [first, ...others] = top.map(([k, v]) => ({ k, name: sourceWord(p, k), v }));
  const verb = first.k === "ira" ? "pay" : "pays";
  const share = top.length === 1 ? "it" : first.v / total >= 0.5 ? "most of it" : "the largest part";
  return `${capitalize(first.name)} ${verb} ${share}, about ${about(first.v)} a month` +
    (others.length ? `, then ${listJoin(others.map((o) => `${o.name} ${about(o.v)}`))}` : "") + ".";
}

function chapterText(p: Plan, rows: Row[], before: Row | undefined): { text: string; bad: boolean } {
  const first = rows[0], last = rows[rows.length - 1];
  const bits: string[] = [];
  const inside = (x: ProjectionMilestone) => x.month >= first.m && x.month <= last.m;

  const change = Math.abs(last.reg - first.reg) / Math.max(1, first.reg);
  bits.push(change > 0.08 ? `You spend ${about(first.reg)} a month at first and ${about(last.reg)} by the end.`
    : `You spend ${about(mean(rows, (r) => r.reg))} a month.`);
  bits.push(payers(p, rows));

  if (p.taxesOn) {
    const paid = rows.filter((r) => r.tax > 0);
    if (paid.length) bits.push(`Income tax takes about ${about(sum(paid, (r) => r.tax) / paid.length)} a year.`);
  }
  const moved = sum(rows, (r) => r.invested);
  if (moved > 0.02 * spendable(first)) bits.push(`${money(moved)} of cash above the cushion is invested in the brokerage.`);
  const sold = p.milestones.filter((x) => x.kind === "sale" && inside(x) && (x.amount ?? 0) > 0);
  if (sold.length) {
    const to = sold.every((x) => x.destination === "cash") ? "cash" : "the brokerage";
    bits.push(`Selling ${listJoin(sold.map((x) => x.label.replace(/ sold$/, "")))} puts ${money(sold.reduce((t, x) => t + (x.amount ?? 0), 0))} into ${to}.`);
  }
  const one = p.milestones.filter((x) => x.kind === "money" && inside(x));
  const oneTime = (list: ProjectionMilestone[], words: string) => {
    if (!list.length) return;
    const names = [...new Set(list.map((x) => tidyLabel(x.label)))];
    const total = Math.abs(list.reduce((t, x) => t + (x.amount ?? 0), 0));
    bits.push(`${words} ${money(total)} (${names.length > 3 ? `${names.length} events` : listJoin(names)}).`);
  };
  oneTime(one.filter((x) => (x.amount ?? 0) > 0), "One-time money adds");
  oneTime(one.filter((x) => (x.amount ?? 0) < 0), "One-time bills take");

  const short = rows.filter((r) => r.cash < -1);
  const out = p.outMonth != null && p.outMonth >= first.m && p.outMonth <= last.m;
  if (out) bits.push(`The money runs out in ${monthName(p.rows.find((r) => r.m === p.outMonth)?.d ?? last.d)}.`);
  else if (short.length) bits.push(`Bills can't be paid in ${plural(short.length, "month")}.`);
  else {
    const a = spendable(before ?? first), b = spendable(last);
    bits.push(Math.abs(b - a) < 0.03 * Math.max(a, 1) ? `Money you can spend holds at about ${money(b)}.`
      : `Money you can spend ${b > a ? "grows" : "falls"} from ${money(a)} to ${money(b)}.`);
  }
  return { text: bits.filter(Boolean).join(" "), bad: out || short.length > 0 };
}

export function toChapters(p: Plan): Chapter[] {
  if (!p.rows.length) return [];
  const lastMonth = p.rows[p.rows.length - 1].m;
  const groups: { from: number; starts: Start[] }[] = [{ from: 0, starts: [] }];
  for (const x of [...p.milestones].sort((a, b) => a.month - b.month)) {
    const word = opens(p, x);
    if (!word || x.month > lastMonth) continue;
    const cur = groups[groups.length - 1];
    if (x.month === cur.from || (cur.starts.length && x.month - cur.from <= FOLD_MONTHS)) cur.starts.push({ word, x });
    else groups.push({ from: x.month, starts: [{ word, x }] });
  }
  return groups.map((g, i) => {
    const to = i + 1 < groups.length ? groups[i + 1].from - 1 : lastMonth;
    const rows = p.rows.filter((r) => r.m >= g.from && r.m <= to);
    const a = rows[0], b = rows[rows.length - 1];
    const { text, bad } = chapterText(p, rows, p.rows.find((r) => r.m === g.from - 1));
    return {
      from: g.from, to, text, bad,
      title: g.starts.length ? titleOf(g.starts) : "Now",
      span: `${monthName(a.d)} to ${monthName(b.d)}`,
      ages: wholeAge(a.a) === wholeAge(b.a) ? `age ${wholeAge(a.a)}` : `age ${wholeAge(a.a)} to ${wholeAge(b.a)}`,
    };
  });
}

// ── What this runs on ─────────────────────────────────────────────────────────
/** A balance this long without a change is worth a look: usually one kept by hand. */
export const STALE_DAYS = 60;

const daysSince = (iso: string, now: Date) =>
  Math.floor((now.getTime() - new Date(`${iso}T00:00:00`).getTime()) / 86_400_000);

export function inputAge(i: ProjectionInput, now = new Date()): { text: string; stale: boolean } | null {
  if (i.source !== "live" || !i.changed_on) return null;
  const [y, m, d] = i.changed_on.split("-");
  const day = `${monthName(`${y}-${m}`).slice(0, 3)} ${Number(d)}` + (Number(y) === now.getFullYear() ? "" : `, ${y}`);
  const stale = daysSince(i.changed_on, now) > STALE_DAYS;
  return { text: stale ? `hasn't changed since ${day}` : `last changed ${day}`, stale };
}

export function inputsSummary(items: ProjectionInput[], now = new Date()): string {
  const live = items.filter((i) => i.source === "live");
  const stale = live.filter((i) => inputAge(i, now)?.stale).length;
  return `This runs on ${plural(live.length, "figure")} read from your accounts and ${items.length - live.length} typed into the plan.` +
    (stale ? ` ${capitalize(numberWord(stale))} of the account figures ${stale === 1 ? "hasn't" : "haven't"} changed in ${STALE_DAYS} days.` : "");
}
