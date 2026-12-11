import { useEffect, useState } from "react";
import { fetchThread, fetchThreads } from "./api";
import { label, localTime, money, utcStamp } from "./format";
import PolicyEvaluations from "./PolicyEvaluations";
import type { ThreadDetail, ThreadSummary, TripDetail } from "./types";

function StatusBadge({ status }: { status: string | null }) {
  if (!status) return null;
  return <span className={`badge badge-${status}`}>{label(status)}</span>;
}

function ThreadList({ threads, selected, onSelect }: {
  threads: ThreadSummary[]; selected: number | null; onSelect: (id: number) => void;
}) {
  return (
    <aside className="panel list">
      <h2>Inbox</h2>
      {threads.map((t) => (
        <button key={t.id} className={`thread ${t.id === selected ? "active" : ""}`} onClick={() => onSelect(t.id)}>
          <div className="row"><strong>{t.employee_name}</strong><StatusBadge status={t.trip_status} /></div>
          <div className="subject">{t.subject}</div>
          <div className="preview">{t.latest_message_preview}</div>
        </button>
      ))}
    </aside>
  );
}

function Conversation({ thread }: { thread: ThreadDetail }) {
  return (
    <main className="panel conversation">
      <header><h2>{thread.subject}</h2><div className="muted">{thread.employee.name} · {thread.employee.email}</div></header>
      <div className="messages">
        {thread.messages.map((m) => (
          <div key={m.id} className={`bubble ${m.direction}`}>
            <div className="meta">{m.direction === "inbound" ? m.sender : "Travel agent"} · {utcStamp(m.created_at)}</div>
            <div className="body">{m.body}</div>
          </div>
        ))}
      </div>
      <form className="reply" onSubmit={(e) => e.preventDefault()}>
        <textarea disabled placeholder="Replies are not implemented yet (coming in a later sprint)" rows={3} />
        <button disabled>Send</button>
      </form>
    </main>
  );
}

function Field({ name, value }: { name: string; value: React.ReactNode }) {
  return (
    <div className="field"><dt>{name}</dt><dd>{value ?? <span className="muted">Not specified</span>}</dd></div>
  );
}

function TripPanel({ trip }: { trip: TripDetail | null }) {
  if (!trip) return <aside className="panel details"><h2>Trip</h2><p className="muted">No trip linked.</p></aside>;
  const b = trip.booking;
  const notes = trip.preferences.notes as string | undefined;
  return (
    <aside className="panel details">
      <h2>Trip #{trip.id} <StatusBadge status={trip.status} /></h2>
      <section>
        <h3>Travel constraints</h3>
        <dl>
          <Field name="Traveler" value={`${trip.employee.name}${trip.manager ? ` (manager: ${trip.manager.name})` : ""}`} />
          <Field name="Origin" value={trip.origin} />
          <Field name="Destination" value={trip.destination} />
          <Field name="Departure date" value={trip.departure_date} />
          <Field name="Arrive before" value={trip.arrival_before && localTime(trip.arrival_before)} />
          <Field name="Cabin" value={trip.cabin_preference && label(trip.cabin_preference)} />
          <Field name="Notes" value={notes} />
          <Field name="Revision" value={trip.revision} />
        </dl>
      </section>
      <section>
        <h3>Booking</h3>
        {b && b.flight ? (
          <dl>
            <Field name="Status" value={b.status} />
            <Field name="Flight" value={`${b.flight.airline} ${b.flight.flight_number}`} />
            <Field name="Route" value={`${b.flight.origin} → ${b.flight.destination} (${label(b.flight.cabin)})`} />
            <Field name="Departs" value={localTime(b.flight.departure_time)} />
            <Field name="Arrives" value={localTime(b.flight.arrival_time)} />
            <Field name="Booked price" value={money(b.booked_price)} />
          </dl>
        ) : <p className="muted">No booking yet.</p>}
      </section>
      <section><h3>Policy evaluations</h3><PolicyEvaluations tripId={trip.id} /></section>
      <section><h3>Decision history</h3><p className="placeholder">Coming in a later sprint.</p></section>
    </aside>
  );
}

export default function App() {
  const [threads, setThreads] = useState<ThreadSummary[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [thread, setThread] = useState<ThreadDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchThreads()
      .then((ts) => { setThreads(ts); if (ts.length) setSelected(ts[0].id); })
      .catch((e) => setError(String(e)));
  }, []);

  useEffect(() => {
    if (selected == null) return;
    fetchThread(selected).then(setThread).catch((e) => setError(String(e)));
  }, [selected]);

  if (error) return <div className="error">Could not load data from the backend: {error}. Is the API running on port 8000?</div>;
  return (
    <div className="app">
      <ThreadList threads={threads} selected={selected} onSelect={setSelected} />
      {thread ? <Conversation thread={thread} /> : <main className="panel"><p className="muted">Select a thread.</p></main>}
      <TripPanel trip={thread?.trip ?? null} />
    </div>
  );
}
