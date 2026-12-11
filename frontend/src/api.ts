import type { GmailStatus, Communication, DisruptionResult, FlightOps, Employee, ManagerResult, OptionsResult, ThreadDetail, ThreadSummary, TripEvent, WorkflowResult } from "./types";

export class ApiError extends Error {}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) {
    let msg = `${path} -> ${res.status}`;
    try {
      const body = await res.json();
      const d = body.detail;
      msg = typeof d === "string" ? d : d?.message ?? (Array.isArray(d) ? d.map((x: any) => x.msg).join("; ") : msg);
    } catch { /* keep default message */ }
    throw new ApiError(msg);
  }
  return res.json() as Promise<T>;
}

const post = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const fetchThreads = () => request<ThreadSummary[]>("/api/threads");
export const fetchThread = (id: number) => request<ThreadDetail>(`/api/threads/${id}`);
export const fetchOptions = (tripId: number) => request<OptionsResult>(`/api/trips/${tripId}/options`);
export const fetchEvents = (tripId: number) => request<TripEvent[]>(`/api/trips/${tripId}/events`);
export const fetchGmailStatus = () => request<GmailStatus>("/api/gmail/status");
export const fetchEmployees = () => request<Employee[]>("/api/employees");
export const fetchHealth = () => request<{ status: string; llm_configured: boolean }>("/health");
export const sendReply = (threadId: number, body: string) => post<WorkflowResult>(`/api/threads/${threadId}/emails`, { body });
export const sendNewEmail = (employee_id: number, subject: string, body: string) =>
  post<WorkflowResult>("/api/threads", { employee_id, subject, body });
export const sendManagerEmail = (sender: string, body: string, trip_id: number) =>
  post<ManagerResult>("/api/manager-emails", { sender, body, trip_id });
export const fetchCommunications = (tripId: number) => request<Communication[]>(`/api/trips/${tripId}/communications`);
export const retryCommunication = (id: number) => post<{ communication_id: number; status: string }>(`/api/communications/${id}/retry`, {});
export const fetchFlightOps = () => request<FlightOps[]>("/api/flight-operations");
export const sendFlightEvent = (flight_id: number, type: "cancellation" | "delay", delay_minutes?: number) =>
  post<DisruptionResult>("/api/flight-events", {
    event_id: `ui-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, flight_id, type,
    occurred_at: new Date().toISOString(), delay_minutes: type === "delay" ? delay_minutes : null,
  });
