// Chart 4: which years qualify for free health cover? One bar per calendar year
// before Medicare: the income a health plan counts, stacked by where it comes
// from, against the income limits. A year far over the limit (a home sale) is
// clipped, with a break mark and its true total, so it can't flatten the rest.

import { useMemo, useRef, useState } from "react";
import InfoTip from "../InfoTip";
import type { Plan } from "./model";
import {
  COVER_COLORS, COVER_NAMES, COVER_ORDER, COVER_SHORT, coverStory, coverWhen, dollars, medicareWords,
  type Cover, type CoverKey, type CoverYear,
} from "./cover";
import { money, monthName, numberWord, wholeAge } from "./format";
import { GridY, HoverLayer } from "./chartKit";
import { clamp, cursorKeys, niceScale, useBesideHeight, useWidth } from "./chartMath";
import Readout, { type ReadoutEntry, type ReadoutRow } from "./Readout";

const GOOD = "#1f7a55";
const INK = "#1c1b19";
const INK2 = "#5c5a54";
const SHEET = "#f5f0e6";

export default function HealthCoverChart({ plan, cover, cursor, setCursor }: {
  plan: Plan;
  cover: Cover;
  cursor: number;
  setCursor: (m: number) => void;
}) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [table, setTable] = useState(false);
  const ys = cover.years;
  const narrow = width < 560;
  // The chart and the table end level with the panel beside them.
  const board = useRef<HTMLDivElement>(null);
  const beside = useBesideHeight(board, cover);
  const PAD = 28; // .rt-plot's own top and bottom padding
  const sizers = useMemo(() => ys.map((y) => entryForYear(cover, y)), [cover, ys]);

  const g = useMemo(() => {
    const W = Math.max(300, width - 12);
    const L = narrow ? 48 : 58, R = 16, T = 22, foot = narrow ? 44 : 72;
    const plotH = Math.max(narrow ? 240 : 300, beside != null ? beside - PAD - T - foot : 0);
    const x0 = L, x1 = W - R, step = (x1 - x0) / Math.max(1, ys.length);
    const xc = (i: number) => x0 + (i + 0.5) * step;
    // Room for twice the limit: a year that is far over says so in words, not height.
    const tallest = Math.max(...ys.map((t) => t.total));
    const s = niceScale(Math.max(cover.top.yearly * 1.25, Math.min(tallest * 1.02, cover.top.yearly * 2)), 4);
    const y = (v: number) => T + plotH - (Math.min(v, s.max) / s.max) * plotH;
    return { W, H: T + plotH + foot, T, plotH, x0, x1, step, xc, s, y };
  }, [width, narrow, ys, cover.top.yearly, beside]);

  const cy = Number((plan.rows[clamp(cursor, 0, plan.rows.length - 1)]?.d ?? "").slice(0, 4));
  let i = ys.findIndex((t) => t.y === cy);
  if (i < 0) i = cy < ys[0].y ? 0 : ys.length - 1;
  const bw = Math.max(3, g.step * 0.66);
  const lastMonth = plan.rows[plan.rows.length - 1].m;
  const entry = sizers[i];
  const medicare = medicareWords(cover);
  const yTop = g.y(cover.top.yearly);
  const yLow = cover.lower ? g.y(cover.lower.yearly) : null;

  return (
    <>
      <div className="rt-board" ref={board}>
        <div ref={ref} className="rt-plot" tabIndex={0}
          aria-label="Income counted for health cover, year by year, against the income limit. Use the arrow keys to move between years."
          onKeyDown={cursorKeys(12, cursor, lastMonth, setCursor)}>
          {table ? <CoverTable cover={cover} height={beside != null ? beside - PAD : undefined} /> : (
            <svg width={g.W} height={g.H} role="img" aria-label="Income counted for health cover by year, with the limit for free cover">
              <GridY x0={g.x0} x1={g.x1} y={g.y} scale={g.s} />
              {ys.map((yr, k) => {
                let base = 0;
                const over = yr.total > g.s.max;
                // Narrow: two clipped neighbours can't both carry a label.
                const label = over && !(narrow && k > 0 && ys[k - 1].total > g.s.max);
                return (
                  <g key={yr.y} className={"bar" + (k === i ? " on" : "")}>
                    {COVER_ORDER.map((key) => {
                      const v = yr.parts[key];
                      if (v <= 0 || base >= g.s.max) { base += Math.max(0, v); return null; }
                      const ya = g.y(base + v), yb = g.y(base);
                      base += v;
                      return <rect key={key} x={g.xc(k) - bw / 2} y={ya + 1} width={bw} height={Math.max(0.5, yb - ya - 1)} fill={COVER_COLORS[key]} rx={1.5} />;
                    })}
                    {over && (
                      <>
                        <path d={`M${g.xc(k) - bw / 2 - 2},${g.y(g.s.max) + 13} L${g.xc(k) + bw / 2 + 2},${g.y(g.s.max) + 7} L${g.xc(k) + bw / 2 + 2},${g.y(g.s.max) + 11} L${g.xc(k) - bw / 2 - 2},${g.y(g.s.max) + 17} Z`} fill={SHEET} />
                        {label && <text x={k === 0 ? g.xc(k) - bw / 2 : g.xc(k)} y={g.y(g.s.max) - 6} className="lbl" textAnchor={k === 0 ? "start" : "middle"}>{narrow ? money(yr.total) : dollars(yr.total)}</text>}
                      </>
                    )}
                  </g>
                );
              })}
              {/* The limits: drawn over the bars, named on the line itself. */}
              {yLow != null && cover.lower && (
                <g pointerEvents="none">
                  <line x1={g.x0} x2={g.x1} y1={yLow} y2={yLow} stroke={INK2} strokeWidth={1.5} strokeDasharray="5 4" />
                  <LineTag x={g.x1} y={yLow + 5} below
                    text={narrow ? dollars(cover.lower.yearly) : `${cover.lower.name} below ${dollars(cover.lower.yearly)}`} />
                </g>
              )}
              <g pointerEvents="none">
                <line x1={g.x0} x2={g.x1} y1={yTop} y2={yTop} stroke={INK} strokeWidth={2} />
                <LineTag x={g.x1} y={yTop - 5} strong
                  text={narrow ? `Limit ${dollars(cover.top.yearly)}` : `Free cover up to ${dollars(cover.top.yearly)} a year`} />
              </g>
              {ys.map((yr, k) => (
                <g key={yr.y}>
                  <text x={g.xc(k)} y={g.T + g.plotH + 18} className="ax" textAnchor="middle">{narrow ? `’${String(yr.y).slice(2)}` : yr.y}</text>
                  {!narrow && <text x={g.xc(k)} y={g.T + g.plotH + 32} className="ax2" textAnchor="middle">age {wholeAge(yr.a)}</text>}
                  <text x={g.xc(k)} y={g.T + g.plotH + (narrow ? 34 : 50)} textAnchor="middle"
                    style={{ fontSize: narrow ? 11 : 12.5, fontWeight: 600, fill: yr.band === "over" ? INK2 : GOOD }}>
                    {yr.band === "over" ? "over" : "free"}
                  </text>
                  {!narrow && yr.homes.length > 0 && (
                    <text x={g.xc(k)} y={g.T + g.plotH + 64} className="ax2" textAnchor="middle">home sold</text>
                  )}
                </g>
              ))}
              <rect x={g.xc(i) - g.step / 2} y={g.T - 6} width={g.step} height={g.plotH + 6} fill={INK} fillOpacity={0.05} rx={4} pointerEvents="none" />
              <HoverLayer x0={g.x0} x1={g.x1} top={g.T} bottom={g.T + g.plotH}
                toIndex={(px) => clamp(Math.floor((px - g.x0) / g.step), 0, ys.length - 1)}
                onIndex={(k) => setCursor(ys[k].m)} />
            </svg>
          )}
        </div>
        <Readout
          when={entry.when}
          story={entry.story}
          rows={entry.rows}
          sizers={sizers}
          hint={`Each bar is one year's income as a health plan counts it. A bar under the solid line is a year of free cover.${medicare ? ` Medicare starts in ${medicare}, so the chart stops there.` : ""}`}
        />
      </div>
      <div className="rt-tools">
        <button type="button" className="rt-linkbtn" onClick={() => setTable((v) => !v)}>
          {table ? "Show as a chart" : "Show as a table, with each year's tax"}
        </button>
        <span className="rt-tip">What counts as income
          <InfoTip label="What counts as income">
            <p>Money taken out of the IRAs, 401(k) and RRIF. All of Social Security. The profit when brokerage money or a home is sold. Interest.</p>
            <p>Spending cash you already have does not count: only its interest does.</p>
            <p>Not in the bars: rent after its costs, pay from work, and dividends. If you have those, the year's real figure is higher.</p>
          </InfoTip>
        </span>
        <span className="rt-tip">Where the limits come from
          <InfoTip label="Where the limits come from">
            <p>The {cover.guidelineYear} federal poverty guideline for {cover.household === 1 ? "one person" : `${numberWord(cover.household)} people`} is {dollars(cover.guideline)} a year.</p>
            {cover.lower && <p>{limitWords(cover.lower)}</p>}
            <p>{limitWords(cover.top)}</p>
            {!cover.ownState && <p>Not every state covers adults up to this limit. Check yours.</p>}
            <p>The guideline rises with prices each year, so in today's dollars the limits stay where they are.</p>
          </InfoTip>
        </span>
      </div>
    </>
  );
}

/** A limit's name, on a paper-coloured tag so it reads where the line crosses a bar. */
function LineTag({ x, y, text, strong, below }: { x: number; y: number; text: string; strong?: boolean; below?: boolean }) {
  const size = strong ? 13 : 12;
  const w = text.length * size * 0.5 + 12, h = size + 7;
  const top = below ? y : y - h;
  return (
    <>
      <rect x={x - w} y={top} width={w} height={h} rx={3} fill={SHEET} fillOpacity={0.94} />
      <text x={x - 6} y={top + h - 6} className={strong ? "lbl" : "lbl2"} textAnchor="end">{text}</text>
    </>
  );
}

function limitWords(l: Cover["top"]): string {
  return l.tested === "month"
    ? `${l.name}: ${l.percent}% of it, ${dollars(l.monthly)} a month. It looks at the month's income, so ${dollars(l.yearly)} a year is only a guide.`
    : `${l.name}: ${l.percent}% of it, ${dollars(l.yearly)}. It looks at the whole year's income.`;
}

function entryForYear(c: Cover, y: CoverYear): ReadoutEntry {
  const rows: ReadoutRow[] = [...c.present].reverse().map((k: CoverKey) => ({
    color: COVER_COLORS[k], value: dollars(y.parts[k]), name: COVER_NAMES[k], muted: y.parts[k] <= 50,
  }));
  rows.push({ value: dollars(y.total), name: "Income that counts", total: true });
  rows.push({ key: "tick", value: dollars(c.top.yearly), name: `Limit for free cover (${c.top.name})` });
  if (c.lower) rows.push({ key: "line", value: dollars(c.lower.yearly), name: `Below this, ${c.lower.name} (${dollars(c.lower.monthly)} a month)` });
  rows.push({
    value: dollars(y.federal + y.state), total: true,
    name: `Income tax on ${y.y}, paid ${monthName(`${y.y + 1}-04`)}`,
  });
  return { when: coverWhen(y), story: coverStory(c, y), rows };
}

function CoverTable({ cover, height }: { cover: Cover; height?: number }) {
  const keys = COVER_ORDER.filter((k) => cover.all.some((y) => y.parts[k] > 50));
  // The answers first, then what the income is made of: the table is wider than its frame.
  const head = ["Year", "Age", "Income that counts", "Against the limit", "Federal tax", "State tax", ...keys.map((k) => COVER_SHORT[k])];
  return (
    <div className="rt-tablewrap" style={height ? { height, maxHeight: height } : undefined}>
      <table>
        <thead><tr>{head.map((h) => <th key={h} scope="col">{h}</th>)}</tr></thead>
        <tbody>
          {cover.all.map((y) => (
            <tr key={y.y}>
              <td>{y.y}</td>
              <td>{wholeAge(y.a)}</td>
              <td>{dollars(y.total)}</td>
              <td>{!y.beforeMedicare ? "Medicare" : y.margin >= 0 ? `${dollars(y.margin)} under` : `${dollars(-y.margin)} over`}</td>
              <td>{dollars(y.federal)}</td>
              <td>{dollars(y.state)}</td>
              {keys.map((k) => <td key={k}>{dollars(y.parts[k])}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
