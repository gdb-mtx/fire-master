// The two caveats that matter most, stated where the numbers start.

import type { Plan } from "./model";
import TaxCaveat from "./TaxCaveat";

export default function BeforeYouRely({ plan, onTaxes }: { plan: Plan; onTaxes: (on: boolean) => void }) {
  return (
    <section className="rt-caveats" aria-labelledby="rt-caveats-h">
      <h2 id="rt-caveats-h">Before you rely on this</h2>
      <p>
        <b>This assumes you've stopped working.</b> Paychecks and new savings aren't in this projection
        yet. Starting to earn? Add it as an income source of type Other, with start and end dates, and it
        will count.
      </p>
      <TaxCaveat plan={plan} onTaxes={onTaxes} />
    </section>
  );
}
