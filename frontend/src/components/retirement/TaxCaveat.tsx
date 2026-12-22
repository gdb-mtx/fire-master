// Whether the projection on screen pays income tax, how much, and a way to see it the
// other way (a preview, never saved).

import { money } from "./format";
import type { Plan } from "./model";

export default function TaxCaveat({ plan, onTaxes }: { plan: Plan; onTaxes: (on: boolean) => void }) {
  if (!plan.taxesOn) {
    return (
      <p>
        <b>Taxes on withdrawals aren't counted.</b> IRA, 72(t) and RRIF money is spent in full, so real
        results will be lower.{" "}
        <button type="button" className="rt-linkbtn" onClick={() => onTaxes(true)}>See it with tax</button>
      </p>
    );
  }
  const bills = plan.rows.filter((r) => r.tax > 0);
  const paid = bills.reduce((t, r) => t + r.tax, 0);
  return (
    <p>
      <b>Income tax is counted</b>: {money(paid)} by {plan.endAge}
      {bills.length > 1 && <>, about {money(Math.round(paid / bills.length / 100) * 100)} a year</>}, paid each April from the same
      money. Rent and planned events aren't taxed here.{" "}
      <button type="button" className="rt-linkbtn" onClick={() => onTaxes(false)}>See it without tax</button>
    </p>
  );
}
