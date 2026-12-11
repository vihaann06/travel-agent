import { useEffect, useState } from "react";
import { fetchCommunications, fetchEmployees, retryCommunication, sendManagerEmail } from "./api";
import { label, localTime, utcStamp } from "./format";
import type { Approval, Communication, Employee, TripDetail } from "./types";

const usd = (c: number) => `${c < 0 ? "-" : ""}$${(Math.abs(c) / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const signed = (c: number) => (c >= 0 ? "+" : "") + usd(c);

function ManagerReply({ approval, tripId, employees, onChanged }: {
  approval: Approval; tripId: number; employees: Employee[]; onChanged: () => Promise<void>;
}) {
  const [sender, setSender] = useState(approval.approver_email);
  const [custom, setCustom] = useState(`APPROVE ${approval.id}`);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [open, setOpen] = useState(false);

  async function send(body: string) {
    setBusy(true); setNote(null);
    try {
      const r = await sendManagerEmail(sender, body, tripId);
      setNote(r.action === "manager_command_refused" ? `Refused: ${r.message}` : r.message ? `${label(r.action)}: ${r.message}` : label(r.action));
    } catch (e) { setNote(String(e instanceof Error ? e.message : e)); }
    finally { await onChanged(); setBusy(false); }
  }

  return (
    <div className="mgr-reply">
      <div className="muted">Simulate the manager's reply (sent as {sender}):</div>
      <div className="mgr-buttons">
        <button disabled={busy} className="approve" onClick={() => send(`APPROVE ${approval.id}`)}>Approve</button>
        <button disabled={busy} className="reject" onClick={() => send(`REJECT ${approval.id}`)}>Reject</button>
        <button disabled={busy} onClick={() => setOpen(!open)}>{open ? "Hide" : "Custom reply…"}</button>
      </div>
      {open && (
        <div className="mgr-custom">
          <select value={sender} onChange={(e) => setSender(e.target.value)}>
            {employees.map((e) => <option key={e.id} value={e.email}>{e.name}{e.email === approval.approver_email ? " (assigned manager)" : ""}</option>)}
          </select>
          <textarea rows={2} value={custom} onChange={(e) => setCustom(e.target.value)} />
          <button disabled={busy || !custom.trim()} onClick={() => send(custom)}>Send as email</button>
        </div>
      )}
      {busy && <div className="muted">Processing…</div>}
      {note && <div className={note.startsWith("Refused") ? "error-inline" : "muted"}>{note}</div>}
    </div>
  );
}

function ApprovalCard({ a, trip, employees, onChanged }: { a: Approval; trip: TripDetail; employees: Employee[]; onChanged: () => Promise<void> }) {
  const f = a.flight;
  return (
    <div className={`appr appr-${a.status}`}>
      <div className="row">
        <strong>Approval #{a.id}</strong>
        <span className={`badge badge-appr-${a.status}`}>{a.status}</span>
      </div>
      <div className="muted">{a.kind === "replacement" ? "Replacement of existing reservation" : "New booking"} · manager: {a.approver_name}</div>
      {f && <div>{f.airline} {f.flight_number} · {f.origin} → {f.destination} · {label(f.cabin)} · {a.approved_price_cents != null && usd(a.approved_price_cents)}</div>}
      {f && <div className="muted">Departs {localTime(f.departure_time)}</div>}
      {a.kind === "replacement" && a.incremental_cost_cents != null && a.original_price_cents != null && (
        <div>Incremental cost: <strong>{signed(a.incremental_cost_cents)}</strong> <span className="muted">(original fare {usd(a.original_price_cents)})</span></div>
      )}
      {a.exceptions.length > 0 && <ul className="rules">{a.exceptions.map((e) => <li key={e.rule_id} className="rule-failed"><span className="icon">✗</span> {e.explanation}</li>)}</ul>}
      {a.kind === "replacement" && a.status === "pending" && trip.booking && (
        <div className="notice notice-info">The original reservation stays confirmed until this change is approved.</div>
      )}
      {!a.employee_authorized && <div className="error-inline">No record of employee authorization: this approval cannot be executed.</div>}
      {a.invalidated_reason && <div className="muted">Invalidated: {label(a.invalidated_reason)}</div>}
      {a.decided_at && a.status !== "invalidated" && <div className="muted">Decided {utcStamp(a.decided_at)} by {a.decided_by}</div>}
      {a.manager_email_status === "failed" && <div className="error-inline">Manager notification failed: the email was not generated or sent. Retry below.</div>}
      {a.manager_email
        ? <details><summary>Manager email: {a.manager_email.subject}</summary><pre>{a.manager_email.body}</pre></details>
        : a.manager_email_status !== "failed" && <div className="muted">No manager email generated.</div>}
      {a.status === "pending" && <ManagerReply approval={a} tripId={trip.id} employees={employees} onChanged={onChanged} />}
    </div>
  );
}

export default function Approvals({ trip, version, onChanged }: { trip: TripDetail; version: number; onChanged: () => Promise<void> }) {
  const [employees, setEmployees] = useState<Employee[]>([]);
  const [comms, setComms] = useState<Communication[]>([]);
  const [retryError, setRetryError] = useState<string | null>(null);
  useEffect(() => { fetchEmployees().then(setEmployees).catch(() => undefined); }, []);
  useEffect(() => { fetchCommunications(trip.id).then(setComms).catch(() => setComms([])); }, [trip.id, version]);

  const failed = comms.filter((c) => c.status === "failed");
  const ordered = [...trip.approvals].sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending") || b.id - a.id);
  async function retry(id: number) {
    setRetryError(null);
    try { await retryCommunication(id); } catch (e) { setRetryError(String(e instanceof Error ? e.message : e)); }
    await onChanged();
  }
  return (
    <div>
      {failed.map((c) => (
        <div key={c.id} className="notice notice-bad">
          <strong>Email not sent</strong> ({label(c.kind)} to {c.recipient})
          <p>{c.error}</p>
          <button onClick={() => retry(c.id)}>Retry</button>
        </div>
      ))}
      {retryError && <div className="error-inline">{retryError}</div>}
      {ordered.length === 0 && failed.length === 0 && <p className="placeholder">No approval requests for this trip.</p>}
      {ordered.map((a) => <ApprovalCard key={a.id} a={a} trip={trip} employees={employees} onChanged={onChanged} />)}
    </div>
  );
}
