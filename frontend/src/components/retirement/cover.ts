// The health-cover section's data model: each year's income as a health plan
// counts it, against the income limits for free cover before Medicare. Pure
// functions; every figure comes from the projection (tax_years, health_cover),
// every sentence is a template filled from it.

import type { HealthCoverLimit } from "../../types/fire";
import { COLORS, type Plan } from "./model";
import { listJoin, monthName, numberWord, plural, wholeAge } from "./format";

export type CoverKey = "other" | "ss" | "ira" | "rrif" | "gains" | "interest" | "home";

/** Bottom → top: the same hues, in the same order, as the money-sources chart. */
export const COVER_ORDER: CoverKey[] = ["other", "ss", "ira", "rrif", "gains", "interest", "home"];
export const COVER_COLORS: Record<CoverKey, string> = {
  other: COLORS.income, ss: COLORS.ss, ira: COLORS.ira, rrif: COLORS.rrif,
  gains: COLORS.brk, interest: COLORS.cash, home: COLORS.one,
};
export const COVER_NAMES: Record<CoverKey, string> = {
  other: "Other taxed income",
  ss: "Social Security",
  ira: "Taken from the IRAs and 401(k)",
  rrif: "Taken from the RRIF, before tax withheld",
  gains: "Profit on brokerage money sold",
  interest: "Interest on cash",
  home: "Profit on a home sold",
};

/** Column heads for the table view. */
export const COVER_SHORT: Record<CoverKey, string> = {
  other: "Other income", ss: "Social Security", ira: "IRAs, 401(k)", rrif: "RRIF",
  gains: "Brokerage profit", interest: "Interest", home: "Home-sale profit",
};

export interface CoverYear {
  y: number;
  a: number; // age at the year's first month
  m: number; // a month inside the year, for the shared cursor
  parts: Record<CoverKey, number>;
  total: number; // the income that counts
  band: "lower" | "upper" | "over"; // under the lower limit, between the two, over the top one
  margin: number; // top limit − total: room left when positive, overshoot when negative
  homes: string[]; // homes sold this year, by name
  federal: number;
  state: number;
  beforeMedicare: boolean;
}

export interface Cover {
  years: CoverYear[]; // the years before Medicare: the chart
  all: CoverYear[]; // every full year of the plan: the table
  top: HealthCoverLimit; // free cover ends above this
  lower: HealthCoverLimit | null; // a lower limit where another programme applies
  household: number;
  guideline: number;
  guidelineYear: number;
  ownState: boolean; // the limits are this state's own, not the general Medicaid one
  medicareFrom: string | null; // "YYYY-MM"
  monthlyCost: number; // the plan's health insurance budget, a month
  present: CoverKey[]; // parts with money in some year before Medicare
}

/** Exact dollars: a limit is a line you are under or over, so no rounding to $K. */
export const dollars = (v: number) => (v < 0 ? "−" : "") + "$" + Math.round(Math.abs(v)).toLocaleString("en-US");

/** null when the plan can't answer: no tax years (tax isn't counted), no limits,
 * or Medicare has already started. */
export function toCover(plan: Plan): Cover | null {
  const hc = plan.proj.health_cover;
  const taxYears = plan.proj.tax_years ?? [];
  if (!hc || !hc.limits.length || !taxYears.length) return null;
  const top = hc.limits[hc.limits.length - 1];
  const lower = hc.limits.length > 1 ? hc.limits[0] : null;
  const medicareYear = hc.medicare_from ? Number(hc.medicare_from.slice(0, 4)) : Infinity;

  const sold = new Map<number, string[]>();
  for (const x of plan.milestones) {
    if (x.kind !== "sale") continue;
    const row = plan.rows[Math.min(x.month, plan.rows.length - 1)];
    const y = Number(row.d.slice(0, 4));
    sold.set(y, [...(sold.get(y) ?? []), x.label.replace(/\s+sold$/i, "")]);
  }

  const byYear = new Map(taxYears.map((t) => [t.year, t]));
  const all: CoverYear[] = [];
  for (const yr of plan.years) {
    const t = byYear.get(yr.y);
    if (!t || yr.n < 12) continue;
    const parts: Record<CoverKey, number> = {
      other: t.other ?? 0, ss: t.social_security, ira: t.pretax_withdrawals, rrif: t.rrif,
      gains: t.gains, interest: t.interest, home: t.home_sale_gains ?? 0,
    };
    const total = t.counted_income ?? COVER_ORDER.reduce((s, k) => s + parts[k], 0);
    all.push({
      y: yr.y, a: yr.a, m: yr.m0 + Math.min(6, yr.n - 1), parts, total,
      band: total > top.yearly ? "over" : lower && total <= lower.yearly ? "lower" : "upper",
      margin: top.yearly - total,
      homes: sold.get(yr.y) ?? [],
      federal: t.federal, state: t.state,
      beforeMedicare: yr.y < medicareYear,
    });
  }
  const years = all.filter((c) => c.beforeMedicare);
  if (!years.length) return null;
  return {
    years, all, top, lower,
    household: hc.household, guideline: hc.guideline, guidelineYear: hc.guideline_year,
    ownState: hc.state != null, medicareFrom: hc.medicare_from, monthlyCost: hc.monthly_cost,
    present: COVER_ORDER.filter((k) => years.some((c) => c.parts[k] > 50) || (k === "home" && years.some((c) => c.homes.length))),
  };
}

/** Three or more years in a row read as a span: "2027, 2028 and 2030 to 2033". */
export function yearRuns(ys: number[]): string {
  const items: string[] = [];
  for (let i = 0; i < ys.length; i++) {
    let j = i;
    while (j + 1 < ys.length && ys[j + 1] === ys[j] + 1) j++;
    if (j - i >= 2) items.push(`${ys[i]} to ${ys[j]}`);
    else for (let k = i; k <= j; k++) items.push(String(ys[k]));
    i = j;
  }
  return listJoin(items);
}

const people = (n: number) => (n === 1 ? "one person" : `${numberWord(n)} people`);

/** The section's answer: how many years stay under the limit, which, and what a
 * year under it is worth against the plan's own health insurance budget. */
export function coverAnswer(c: Cover): string {
  const n = c.years.length;
  const under = c.years.filter((y) => y.band !== "over").map((y) => y.y);
  const limit = `the ${dollars(c.top.yearly)} limit for ${people(c.household)}`;
  const worth = c.monthlyCost > 0
    ? ` The plan pays ${dollars(c.monthlyCost)} a month for health insurance in every year, these included. Under the limit it would not have to: about ${dollars(c.monthlyCost * 12)} a year.`
    : "";
  if (!under.length) {
    return `Income is over ${limit} in every year before Medicare, so none of them qualifies for free cover.`;
  }
  if (under.length === n) {
    return `Income stays under ${limit} in all ${plural(n, "year")} before Medicare.${worth}`;
  }
  return `Income stays under ${limit} in ${under.length} of the ${n} years before Medicare: ${yearRuns(under)}.${worth}`;
}

/** A year that stays under the limit only if a home sale's profit is as small as
 * the plan has it: worth saying before anyone counts on that year. */
export function coverSaleCaveat(c: Cover): string | null {
  const ys = c.years.filter((y) => y.band !== "over" && y.homes.length);
  if (!ys.length) return null;
  const which = listJoin(ys.map((y) => `${y.y} (${listJoin(y.homes)})`));
  return `A home sells in ${which}. That year stays under only if the sale's profit is as small as the plan has it.`;
}

/** One year, in a sentence or two. */
export function coverStory(c: Cover, y: CoverYear): string {
  const income = `${dollars(y.total)} of income`;
  let s: string;
  if (y.band === "over") {
    s = `${income} is ${dollars(-y.margin)} over the limit: no free cover this year.`;
  } else if (y.band === "lower" && c.lower) {
    s = `${income} is ${dollars(y.margin)} under the limit: free cover. It is also under ${dollars(c.lower.yearly)}, where ${c.lower.name} applies instead of ${c.top.name}.`;
  } else {
    s = `${income} is ${dollars(y.margin)} under the limit: free cover${c.lower ? ` through ${c.top.name}` : ""}.`;
  }
  if (y.homes.length) {
    const sells = y.homes.length === 1 ? "sells" : "sell";
    s += ` ${listJoin(y.homes)} ${sells} this year, with ${dollars(y.parts.home)} of profit counted.`;
    if (y.band !== "over") s += " If depreciation was ever taken on it, the real profit is larger and could put this year over.";
  }
  return s;
}

export const coverWhen = (y: CoverYear) => `${y.y}, age ${wholeAge(y.a)}`;

/** "Feb 2038" */
export const medicareWords = (c: Cover) => (c.medicareFrom ? monthName(c.medicareFrom) : null);
