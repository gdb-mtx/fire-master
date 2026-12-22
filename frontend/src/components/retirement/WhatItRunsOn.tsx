// Every dollar figure the projection starts from: read from the accounts, or typed in.
// One line until opened. A balance that hasn't moved in a while is marked, because an
// account can be linked and still be kept by hand.

import { Link } from "react-router";
import type { ProjectionInput } from "../../types/fire";
import { inputAge, inputsSummary } from "./story";

const dollars = (i: ProjectionInput) =>
  `${i.value < 0 ? "−" : ""}$${Math.abs(i.value).toLocaleString("en-US")}` + (i.unit ? ` a ${i.unit}` : "");

function Rows({ items }: { items: ProjectionInput[] }) {
  return (
    <ul>
      {items.map((i) => {
        const age = inputAge(i);
        const from = i.accounts.length > 1 ? `${i.accounts.length} accounts` : i.accounts[0];
        return (
          <li key={i.key}>
            <div>
              {i.label}
              <small title={i.accounts.join(", ") || undefined}>
                {from}{from && age && ", "}
                {age && <span className={age.stale ? "stale" : undefined}>{age.text}</span>}
                {i.detail && <>{(from || age) && ". "}{i.detail}</>}
              </small>
            </div>
            <b className="num">{dollars(i)}</b>
          </li>
        );
      })}
    </ul>
  );
}

export default function WhatItRunsOn({ items }: { items: ProjectionInput[] }) {
  if (!items.length) return null;
  const live = items.filter((i) => i.source === "live"), typed = items.filter((i) => i.source !== "live");
  return (
    <details className="rt-inputs">
      <summary>{inputsSummary(items)} <span className="more">See them all</span></summary>
      <div className="cols">
        <section>
          <h3>From your accounts</h3>
          <Rows items={live} />
        </section>
        <section>
          <h3>Typed into the plan</h3>
          <Rows items={typed} />
          <p>
            Change these in <Link to="/settings">Configure</Link>. Growth rates and rules are at the bottom of
            this page.
          </p>
        </section>
      </div>
    </details>
  );
}
