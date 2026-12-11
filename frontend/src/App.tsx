import { useEffect, useRef, useState } from "react";
import { fetchEmployees, fetchEvents, fetchGmailStatus, fetchHealth, fetchThread, fetchThreads, sendNewEmail, sendReply } from "./api";
import { label, localTime, money, utcStamp } from "./format";
import Approvals from "./Approvals";
import FlightOperations from "./FlightOperations";
import PolicyEvaluations from "./PolicyEvaluations";
import type { Employee, GmailStatus, ThreadDetail, ThreadSummary, TripDetail, TripEvent, WorkflowResult } from "./types";

function StatusBadge({ status }: { status: string | null }) {
  if (!status) return null;
  return <span className={`badge badge-${status}`}>{label(status)}</span>;
}

function GmailChip({ g }: { g: GmailStatus | null }) {
  if (!g || !g.enabled) return <span className="gmail-chip gmail-off">Gmail: off (simulated inbox only)</span>;
  const polled = g.last_poll_at ? new Date(g.last_poll_at).toLocaleTimeString() : "not yet";
  if (g.state === "connected")
    return <span className="gmail-chip gmail-on" title={`Agent mailbox ${g.agent_email}`}>● Gmail connected · {g.agent_email} · polling every {g.poll_interval_seconds}s · last poll {polled}
      {(g.inbound_failed > 0 || g.deliveries_failed > 0) && <strong> · {g.inbound_failed} inbound / {g.deliveries_failed} outbound failing, retrying</strong>}</span>;
  const detail = g.last_error ?? g.problems.join(" ");
  return <span className="gmail-chip gmail-bad">● Gmail {g.state.replace("_", " ")}{detail && `: ${detail}`}</span>;
}

function ThreadList({ threads, selected, onSelect, onNew, onOps }: {
  threads: ThreadSummary[]; selected: number | null; onSelect: (id: number) => void; onNew: () => void; onOps: () => void;
}) {
  return (
    <aside className="panel list">
      <h2>Inbox <span className="head-btns"><button className="new-btn" onClick={onOps}>✈ Flight Ops</button><button className="new-btn" onClick={onNew}>+ New Email</button></span></h2>
      {threads.map((t) => (
        <button key={t.id} className={`thread ${t.id === selected ? "active" : ""}`} onClick={() => onSelect(t.id)}>
          <div className="row"><strong>{t.employee_name} {t.source === "gmail" && <span className="badge badge-gmail" title="Linked to a real Gmail conversation">✉ Gmail</span>}</strong><span>{t.disrupted && <span className="badge badge-disrupted">⚠ Disrupted</span>} <StatusBadge status={t.trip_status} /></span></div>
          <div className="subject">{t.subject}</div>
          <div className="preview">{t.latest_message_preview}</div>
        </button>
      ))}
    </aside>
  );
}

function Conversation({ thread, source, onSent }: { thread: ThreadDetail; source: "gmail" | "simulated"; onSent: (r: WorkflowResult) => Promise<void> }) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => { setText(""); setError(null); }, [thread.id]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!text.trim() || sending) return;
    setSending(true); setError(null);
    try {
      const r = await sendReply(thread.id, text);
      setText("");
      await onSent(r);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
      await onSent({ thread_id: thread.id } as WorkflowResult); // the inbound email may have been saved; show actual state
    } finally { setSending(false); }
  }

  return (
    <main className="panel conversation">
      <header><h2>{thread.subject} {source === "gmail" && <span className="badge badge-gmail">✉ Gmail</span>}</h2><div className="muted">{thread.employee.name} · {thread.employee.email}</div></header>
      <div className="messages">
        {thread.messages.map((m) => (
          <div key={m.id} className={`bubble ${m.direction}`}>
            <div className="meta">{m.direction === "inbound" ? m.sender : "Travel agent"} · {utcStamp(m.created_at)}</div>
            {m.subject && <div className="msg-subject">{m.subject}</div>}
            <div className="body">{m.body}</div>
          </div>
        ))}
        {sending && <div className="bubble outbound pending">Processing email… (interpreting, searching, composing a reply)</div>}
      </div>
      {error && <div className="send-error">{error}</div>}
      <form className="reply" onSubmit={submit}>
        <textarea value={text} onChange={(e) => setText(e.target.value)} disabled={sending} rows={3}
          placeholder={source === "gmail" ? `Reply as ${thread.employee.name} from this page. The agent's answer will also be emailed to the real Gmail address.` : `Reply as ${thread.employee.name} (simulated email)`} />
        <button disabled={sending || !text.trim()}>{sending ? "Sending…" : "Send"}</button>
      </form>
    </main>
  );
}

function NewEmailDialog({ onClose, onSent }: { onClose: () => void; onSent: (r: WorkflowResult) => Promise<void> }) {
  const [employees, setEmployees] = useState<Employee[]>([]);
  const [employeeId, setEmployeeId] = useState<number | null>(null);
  const [subject, setSubject] = useState("");
  const [body, setBody] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchEmployees().then((es) => {
      const staff = es.filter((e) => e.manager_id !== null);
      setEmployees(staff); if (staff.length) setEmployeeId(staff[0].id);
    }).catch((e) => setError(String(e)));
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (employeeId == null) return;
    setSending(true); setError(null);
    try {
      const r = await sendNewEmail(employeeId, subject, body);
      await onSent(r); onClose();
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
      await onSent({ thread_id: -1 } as WorkflowResult);
    } finally { setSending(false); }
  }

  return (
    <div className="overlay" onClick={onClose}>
      <form className="dialog" onClick={(e) => e.stopPropagation()} onSubmit={submit}>
        <h2>New email to the travel desk <span className="muted">(simulated)</span></h2>
        <label>From<select value={employeeId ?? ""} onChange={(e) => setEmployeeId(+e.target.value)} disabled={sending}>
          {employees.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</select></label>
        <label>Subject<input value={subject} onChange={(e) => setSubject(e.target.value)} disabled={sending} /></label>
        <label>Message<textarea rows={6} value={body} onChange={(e) => setBody(e.target.value)} disabled={sending}
          placeholder="e.g. I need to fly from Boston to Chicago next Tuesday morning." /></label>
        {error && <div className="send-error">{error}</div>}
        <div className="dialog-actions">
          <button type="button" onClick={onClose} disabled={sending}>Cancel</button>
          <button className="primary" disabled={sending || !subject.trim() || !body.trim()}>{sending ? "Processing…" : "Send"}</button>
        </div>
      </form>
    </div>
  );
}

const EVENT_LABELS: Record<string, (p: any) => string> = {
  "email.received": () => "Email received",
  "email.sent": (p) => `Reply sent${p.subject ? `: ${p.subject}` : ""}`,
  "agent.interpreted": (p) => `Interpreted as ${label(p.intent)}${p.authorizes_booking ? " (booking authorized)" : ""}${Object.keys(p.changes ?? {}).length ? `; updated ${Object.keys(p.changes).join(", ")}` : ""}${p.issues?.length ? `; issues: ${p.issues.join(", ")}` : ""}`,
  "agent.decision": (p) => `Decision${p.proactive ? " (proactive)" : ""}: ${label(p.action)}`,
  "proposal.created": (p) => `Proposed flights ${p.flight_ids.map((i: number) => `#${i}`).join(", ")}`,
  "approval.requested": (p) => `Manager approval #${p.approval_id} requested for flight #${p.flight_id}`,
  "booking.confirmed": (p) => `Booked flight #${p.flight_id}${p.booked_price != null ? ` at ${money(p.booked_price)}` : ""} (simulated)`,
  "outbox.queued": (p) => `Manager email queued to ${p.recipient}`,
  "approval.approved": (p) => `Manager approved approval #${p.approval_id} (booking #${p.booking_id})`,
  "approval.rejected": (p) => `Manager rejected approval #${p.approval_id}`,
  "approval.invalidated": (p) => `Approval #${p.approval_id} invalidated: ${label(String(p.reason))}`,
  "approval.command_refused": (p) => `Manager command refused (${label(String(p.reason))}): ${p.message}`,
  "manager.email_received": (p) => `Manager email received from ${p.sender}`,
  "booking.replaced": (p) => `${p.involuntary ? "Disruption replacement" : "Reservation replaced"}: flight #${p.original_flight_id} → #${p.replacement_flight_id} (${(p.incremental_cost_cents >= 0 ? "+" : "-")}$${Math.abs(p.incremental_cost_cents / 100).toFixed(2)})`,
  "booking.cancelled": (p) => `Booking #${p.booking_id} cancelled (simulated full refund $${(p.refund_cents / 100).toFixed(2)})`,
  "trip.cancelled": () => "Trip cancelled",
  "flight.disruption": (p) => `Flight ${p.flight_number} ${p.type === "cancellation" ? "cancelled" : `delayed ${p.delay_minutes} min`} (event ${p.event_id})`,
  "disruption.detected": (p) => `Disruption affects this reservation: ${label(p.impact)}${p.recovery_id ? ` (recovery #${p.recovery_id} opened)` : ""}`,
  "disruption.resolved": (p) => `Disruption resolved: ${label(p.resolution)}`,
  "proposal.invalidated": (p) => `Proposal #${p.proposal_id} voided: ${label(p.reason)}`,
  "agent.error": (p) => `Error during ${p.phase}: ${p.error}${p.state_committed ? " (state was saved; nothing was repeated)" : ""}`,
};

function DecisionHistory({ tripId, version }: { tripId: number; version: number }) {
  const [events, setEvents] = useState<TripEvent[] | null>(null);
  useEffect(() => { fetchEvents(tripId).then(setEvents).catch(() => setEvents([])); }, [tripId, version]);
  if (!events) return <p className="muted">Loading…</p>;
  if (!events.length) return <p className="placeholder">No events yet.</p>;
  return (
    <ol className="history">
      {events.map((e) => (
        <li key={e.id} className={e.event_type === "agent.error" ? "ev-error" : ""}>
          <span className="muted">{utcStamp(e.created_at)}</span>
          <div>{(EVENT_LABELS[e.event_type] ?? (() => e.event_type))(e.payload)}</div>
          {e.event_type === "outbox.queued" && <details><summary>{e.payload.subject}</summary><pre>{e.payload.body}</pre></details>}
        </li>
      ))}
    </ol>
  );
}

function Field({ name, value }: { name: string; value: React.ReactNode }) {
  return (
    <div className="field"><dt>{name}</dt><dd>{value ?? <span className="muted">Not specified</span>}</dd></div>
  );
}

function TripPanel({ trip, version, onChanged }: { trip: TripDetail | null; version: number; onChanged: () => Promise<void> }) {
  if (!trip) return <aside className="panel details"><h2>Trip</h2><p className="muted">No trip linked.</p></aside>;
  const b = trip.booking;
  const openRecovery = trip.recoveries.find((r) => r.status === "open");
  const pendingChange = trip.approvals.some((a) => a.status === "pending" && a.kind === "replacement");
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
        <h3>Reservation (simulated)</h3>
        {b && b.flight ? (
          <dl>
            <Field name="Status" value={b.flight.status === "cancelled" ? <strong className="bad">Flight cancelled: reservation not usable</strong> : b.flight.status === "delayed" ? <strong className="warn">Confirmed, flight delayed</strong> : <strong>Confirmed</strong>} />
            <Field name="Flight" value={`${b.flight.airline} ${b.flight.flight_number}`} />
            <Field name="Route" value={`${b.flight.origin} → ${b.flight.destination} (${label(b.flight.cabin)})`} />
            <Field name="Departs" value={localTime(b.flight.departure_time)} />
            <Field name="Arrives" value={localTime(b.flight.arrival_time)} />
            <Field name="Fare" value={money(b.booked_price)} />
          </dl>
        ) : <p className="muted">{trip.status === "cancelled" ? "Trip cancelled: no active reservation." : "No confirmed reservation."}</p>}
        {openRecovery && <div className="notice notice-bad"><strong>⚠ Flight disruption</strong>: {openRecovery.event_type === "cancellation" ? "the booked flight was cancelled" : `the booked flight was delayed ${openRecovery.delay_minutes} min and no longer meets the traveler's requirements`}. Recovery in progress (involuntary replacement: advance-booking rule waived).</div>}
        {!openRecovery && b?.flight?.status === "delayed" && <div className="notice notice-warn">The booked flight is delayed but still meets all requirements.</div>}
        {b && pendingChange && <div className="notice notice-info">Original reservation remains confirmed while a replacement is awaiting manager approval.</div>}
        {trip.bookings.length > 0 && (
          <details open={trip.bookings.length > 1}>
            <summary>Booking history ({trip.bookings.length})</summary>
            <ul className="history">
              {[...trip.bookings].reverse().map((x) => (
                <li key={x.id}>
                  <span className={`badge badge-bk-${x.status}`}>{x.status}</span> #{x.id} {x.flight && `${x.flight.flight_number} ${x.flight.origin}→${x.flight.destination}`} · {money(x.booked_price)}
                  {x.change?.incremental_cost_cents != null && <span className="muted"> · change {x.change.incremental_cost_cents >= 0 ? "+" : "-"}${Math.abs(x.change.incremental_cost_cents / 100).toFixed(2)}</span>}
                  {x.replaced_by_booking_id && <span className="muted"> · replaced by #{x.replaced_by_booking_id}</span>}
                  {x.change && (x.change as any).involuntary && <span className="muted"> · involuntary (disruption #{(x.change as any).disruption_id})</span>}
                  {x.flight?.status === "cancelled" && <span className="badge badge-bk-cancelled">flight cancelled</span>}
                  {x.closed_at && <div className="muted">{x.status} {utcStamp(x.closed_at)}</div>}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>
      <section><h3>Pending approvals</h3><Approvals trip={trip} version={version} onChanged={onChanged} /></section>
      <section><h3>Policy evaluations</h3><PolicyEvaluations tripId={trip.id} version={version} /></section>
      <section><h3>Decision history</h3><DecisionHistory tripId={trip.id} version={version} /></section>
    </aside>
  );
}

export default function App() {
  const [threads, setThreads] = useState<ThreadSummary[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [thread, setThread] = useState<ThreadDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const [composing, setComposing] = useState(false);
  const [ops, setOps] = useState(false);
  const [llmOk, setLlmOk] = useState(true);

  const [gmail, setGmail] = useState<GmailStatus | null>(null);
  const signature = useRef("");

  const sigOf = (ts: ThreadSummary[]) => ts.map((t) => `${t.id}:${t.latest_message_at}:${t.trip_status}:${t.disrupted}:${t.source}`).join("|");
  const loadThreads = async () => { const ts = await fetchThreads(); signature.current = sigOf(ts); setThreads(ts); };

  // Gmail threads change without any click here, so poll; reload the open thread only when something actually changed.
  useEffect(() => {
    const id = setInterval(async () => {
      try {
        const ts = await fetchThreads();
        if (sigOf(ts) !== signature.current) { signature.current = sigOf(ts); setThreads(ts); setVersion((v) => v + 1); }
        setGmail(await fetchGmailStatus());
      } catch { /* backend briefly unreachable: keep showing what we have */ }
    }, 5000);
    return () => clearInterval(id);
  }, []);

  useEffect(() => {
    fetchThreads()
      .then((ts) => { signature.current = sigOf(ts); setThreads(ts); if (ts.length) setSelected(ts[0].id); })
      .catch((e) => setError(String(e)));
    fetchHealth().then((h) => setLlmOk(h.llm_configured)).catch(() => undefined);
    fetchGmailStatus().then(setGmail).catch(() => undefined);
  }, []);

  useEffect(() => {
    if (selected == null) return;
    fetchThread(selected).then(setThread).catch((e) => setError(String(e)));
  }, [selected, version]);

  // Called after any send (success or failure): reload persisted state and select the affected thread.
  async function onSent(r: WorkflowResult) {
    await loadThreads();
    if (r.thread_id > 0) setSelected(r.thread_id);
    else { const ts = await fetchThreads(); setSelected(ts.reduce((m, t) => Math.max(m, t.id), 0)); }
    setVersion((v) => v + 1);
  }

  if (error) return <div className="error">Could not load data from the backend: {error}. Is the API running on port 8000?</div>;
  return (
    <div className="app">
      <div className="sim-banner">
        {gmail?.enabled
          ? <>Emails may be real: threads marked ✉ Gmail are sent to and received from a real mailbox. <strong className="ok">All flight bookings are simulated.</strong></>
          : <>Simulated email environment: no real email is sent and all flight bookings are simulated.</>}
        {" "}<GmailChip g={gmail} />
        {!llmOk && <strong> OPENAI_API_KEY is not set in .env, so sending emails will fail until it is added and the backend is restarted.</strong>}
      </div>
      <ThreadList threads={threads} selected={selected} onSelect={setSelected} onNew={() => setComposing(true)} onOps={() => setOps(true)} />
      {thread ? <Conversation thread={thread} source={threads.find((t) => t.id === thread.id)?.source ?? "simulated"} onSent={onSent} /> : <main className="panel"><p className="muted">Select a thread.</p></main>}
      <TripPanel trip={thread?.trip ?? null} version={version} onChanged={() => onSent({ thread_id: thread?.id ?? -1 } as WorkflowResult)} />
      {ops && <FlightOperations onClose={() => setOps(false)} onDone={async () => { await loadThreads(); setVersion((v) => v + 1); }} />}
      {composing && <NewEmailDialog onClose={() => setComposing(false)} onSent={onSent} />}
    </div>
  );
}
