import { useEffect, useState } from "react";
import { fetchFlightOps, sendFlightEvent } from "./api";
import { label, localTime } from "./format";
import type { DisruptionResult, FlightOps } from "./types";

export default function FlightOperations({ onClose, onDone }: { onClose: () => void; onDone: (r: DisruptionResult) => Promise<void> }) {
  const [flights, setFlights] = useState<FlightOps[]>([]);
  const [flightId, setFlightId] = useState<number | null>(null);
  const [type, setType] = useState<"cancellation" | "delay">("cancellation");
  const [minutes, setMinutes] = useState(90);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<DisruptionResult | null>(null);
  const [onlyBooked, setOnlyBooked] = useState(true);

  const load = () => fetchFlightOps().then((fs) => {
    setFlights(fs);
    setFlightId((cur) => cur ?? fs.find((f) => f.active_reservations > 0)?.id ?? fs[0]?.id ?? null);
  }).catch((e) => setError(String(e)));
  useEffect(() => { load(); }, []);

  const shown = flights.filter((f) => !onlyBooked || f.active_reservations > 0 || f.id === flightId);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (flightId == null) return;
    setBusy(true); setError(null); setResult(null);
    try {
      const r = await sendFlightEvent(flightId, type, minutes);
      setResult(r);
      await onDone(r);
      await load();
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
      await load();
    } finally { setBusy(false); }
  }

  return (
    <div className="overlay" onClick={onClose}>
      <form className="dialog" onClick={(e) => e.stopPropagation()} onSubmit={submit}>
        <h2>Flight operations <span className="muted">(simulated provider event)</span></h2>
        <label className="inline"><input type="checkbox" checked={onlyBooked} onChange={(e) => setOnlyBooked(e.target.checked)} /> Only flights with active reservations</label>
        <label>Flight
          <select value={flightId ?? ""} onChange={(e) => setFlightId(+e.target.value)} disabled={busy}>
            {shown.map((f) => (
              <option key={f.id} value={f.id}>
                {f.flight_number} {f.origin}→{f.destination} · {localTime(f.departure_time)} · {f.status} · {f.active_reservations} active reservation{f.active_reservations === 1 ? "" : "s"}
              </option>
            ))}
          </select>
        </label>
        <div className="radios">
          <label className="inline"><input type="radio" checked={type === "cancellation"} onChange={() => setType("cancellation")} disabled={busy} /> Cancellation</label>
          <label className="inline"><input type="radio" checked={type === "delay"} onChange={() => setType("delay")} disabled={busy} /> Delay</label>
          {type === "delay" && <label className="inline"><input type="number" min={1} value={minutes} onChange={(e) => setMinutes(+e.target.value)} disabled={busy} style={{ width: 70 }} /> minutes</label>}
        </div>
        {error && <div className="send-error">{error}</div>}
        {busy && <div className="muted">Processing event: finding travelers, searching replacements, composing emails…</div>}
        {result && (
          <div className={`notice ${result.failed_notifications ? "notice-bad" : "notice-ok"}`}>
            <strong>{result.duplicate ? "Duplicate event ignored (already processed)" : `${result.flight_number} ${label(result.type)} processed`}</strong>
            <p>{result.affected_count} traveler(s) affected · {result.notified_count} notified{result.failed_notifications ? ` · ${result.failed_notifications} email(s) failed (retry from the trip panel)` : ""}</p>
            <p className="muted">{result.recoveries_started} recovery started · {result.schedule_updates} schedule update(s) · {result.proposals_invalidated} proposal(s) and {result.approvals_invalidated} approval(s) voided</p>
            <ul>{result.affected_trips.map((t) => <li key={t.booking_id}>{t.employee_name}: {label(t.impact)}{t.action && t.action !== "none" ? ` → ${label(t.action)}` : ""}{t.error ? ` (email failed: ${t.error})` : ""}</li>)}</ul>
          </div>
        )}
        <div className="dialog-actions">
          <button type="button" onClick={onClose}>Close</button>
          <button className="primary" disabled={busy || flightId == null || (type === "delay" && minutes < 1)}>{busy ? "Processing…" : "Submit event"}</button>
        </div>
      </form>
    </div>
  );
}
