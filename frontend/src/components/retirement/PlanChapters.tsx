// The plan in chapters, under the chart they describe. The chapter the shared cursor
// is in is open; picking another moves the cursor, so the chart and the words always
// point at the same years. The panel is as tall as the longest chapter, so nothing
// below it moves while you hover.

import type { Chapter } from "./story";

function Body({ c, hidden }: { c: Chapter; hidden?: boolean }) {
  return (
    <div className={"rt-ch-body" + (hidden ? " sizer" : "")} aria-hidden={hidden || undefined}>
      <div className="when">{c.span}, {c.ages}</div>
      <p className={c.bad ? "bad" : undefined}>{c.text}</p>
    </div>
  );
}

export default function PlanChapters({ chapters, active, onPick }: {
  chapters: Chapter[];
  active: number;
  onPick: (month: number) => void;
}) {
  if (!chapters.length) return null;
  return (
    <div className="rt-chapters">
      <ol>
        {chapters.map((c, i) => (
          <li key={c.from}>
            <button type="button" className={i === active ? "on" : ""} aria-pressed={i === active} onClick={() => onPick(c.from)}>
              <span className="no">{i + 1}</span>
              <span>{c.title}<small>{c.ages}</small></span>
            </button>
          </li>
        ))}
      </ol>
      <div className="rt-ch-stack" aria-live="polite">
        {chapters.map((c) => <Body key={c.from} c={c} hidden />)}
        <Body c={chapters[active]} />
      </div>
    </div>
  );
}
