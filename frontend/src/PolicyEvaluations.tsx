import { useEffect, useState } from "react";
import { fetchOptions } from "./api";
import { label, localTime, money } from "./format";
import type { FlightEvaluation, OptionsResult } from "./types";

const cents = (c: number) => money(c / 100);
const ICON = { passed: "✓", failed: "✗", not_applicable: "–" } as const;

function FlightCard({ ev, tag }: { ev: FlightEvaluation; tag?: string }) {
  const f = ev.flight;
  return (
    <div className={`opt opt-${ev.classification}`}>
      <div className="row">
        <strong>{f.airline} {f.flight_number}</strong>
        <span className={`badge badge-${ev.classification}`}>{ev.classification === "compliant" ? "Compliant" : "Requires approval"}</span>
      </div>
      {tag && <div className="tag">{tag}</div>}
      <div className="muted">{cents(ev.price_cents)} · {label(f.cabin)} · {f.origin} → {f.destination}</div>
      <div className="muted">Departs {localTime(f.departure_time)}</div>
      <div className="muted">Arrives {localTime(f.arrival_time)}</div>
      <ul className="rules">
        {ev.policy_results.map((r) => (
          <li key={r.rule_id} className={`rule-${r.result}`}>
            <span className="icon">{ICON[r.result]}</span> {r.explanation}
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function PolicyEvaluations({ tripId, version }: { tripId: number; version: number }) {
  const [data, setData] = useState<OptionsResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setError(null);
    fetchOptions(tripId).then(setData).catch((e) => setError(String(e)));
  }, [tripId, version]);

  if (error) return <p className="error-inline">Could not load policy evaluation: {error}</p>;
  if (!data) return <p className="muted">Evaluating…</p>;

  const all = [...data.compliant_options, ...data.approval_options];
  const top = data.recommended_flight_ids.map((id) => all.find((e) => e.flight.id === id)).filter((e): e is FlightEvaluation => !!e);
  const exception = data.outcome === "policy_exception_required";

  if (data.outcome === "missing_information") {
    return (
      <div className="notice notice-info">
        <strong>More information needed</strong>
        <p>Missing required fields: {data.missing_fields.map(label).join(", ")}.</p>
      </div>
    );
  }
  if (data.outcome === "no_viable_flights") {
    return (
      <div className="notice notice-bad">
        <strong>No viable flights</strong>
        <p>{data.reasons[0]?.message}</p>
        <ul>{data.filtering_reasons.map((r) => <li key={r.code}>{label(r.code)}: {r.flight_ids.length} flight(s)</li>)}</ul>
        <p className="muted">Manager approval cannot resolve this; the traveler's constraints would need to change.</p>
      </div>
    );
  }
  return (
    <div>
      <div className={`notice ${exception ? "notice-warn" : "notice-ok"}`}>
        <strong>{exception ? "No compliant flights, manager approval required" : "Compliant options available"}</strong>
        <p>{data.counts.physically_viable} viable · {data.counts.compliant} compliant · {data.counts.requires_approval} need approval</p>
        {data.reference_fare && <p>Reference fare: {cents(data.reference_fare.price_cents)}{data.reference_fare.basis === "cheapest_viable_fallback" && " (fallback, no cabin-compliant flight)"}</p>}
        {exception && <ul>{data.reasons.filter((r) => r.code.startsWith("best_candidate")).map((r) => <li key={r.code}>{r.message}</li>)}</ul>}
      </div>
      {data.mode === "disruption_replacement" && <p className="muted">Involuntary disruption replacement: the advance-booking rule is waived; all other policies apply.</p>}
      {data.mode && data.existing_booking && <p className="muted">Compared with the existing booking ({cents(data.existing_booking.booked_price_cents)}).</p>}
      {top.map((ev) => (
        <FlightCard key={ev.flight.id} ev={ev}
          tag={ev.flight.id === data.best_recommended_flight_id ? "★ Best recommended" : ev.flight.id === data.best_exception_candidate_id && exception ? "★ Best exception candidate" : undefined} />
      ))}
    </div>
  );
}
