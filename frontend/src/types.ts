// Mirrors backend/models.py.
export type Cabin = "economy" | "premium_economy" | "business" | "first";

export interface Employee { id: number; name: string; email: string; manager_id: number | null }
export interface Flight {
  id: number; airline: string; flight_number: string; origin: string; destination: string;
  departure_time: string; arrival_time: string; duration_minutes: number; cabin: Cabin;
  price: number; available_seats: number; status: string;
}
export interface Message {
  id: number; thread_id: number; sender: string; recipient: string; body: string;
  direction: "inbound" | "outbound"; created_at: string; subject?: string | null;
}
export interface Booking {
  id: number; trip_id: number; flight_id: number; booked_price: number;
  status: "confirmed" | "replaced" | "cancelled"; created_at: string; flight: Flight | null;
  replaces_booking_id: number | null; replaced_by_booking_id: number | null; closed_at: string | null;
  change: { incremental_cost_cents?: number; original_fare_cents?: number; new_fare_cents?: number } | null;
}
export interface Approval {
  id: number; trip_id: number; trip_revision: number; flight_id: number; approver_id: number;
  status: "pending" | "approved" | "rejected" | "invalidated"; kind: "new_booking" | "replacement";
  created_at: string; approved_price_cents: number | null; manager_email_status: "pending" | "queued" | "failed";
  decided_at: string | null; decided_by: string | null; invalidated_reason: string | null;
  flight: Flight | null; approver_name: string; approver_email: string;
  exceptions: { rule_id: string; exception_amount_cents: number; explanation: string }[];
  employee_authorized: boolean; original_price_cents: number | null; incremental_cost_cents: number | null;
  manager_email: { subject: string; body: string; created_at: string } | null;
}
export interface Communication {
  id: number; kind: string; status: "pending" | "sent" | "failed"; error: string | null;
  recipient: string; approval_id: number | null; created_at: string; sent_at: string | null;
}
export interface ManagerResult {
  action: string; approval_id: number | null; trip_id: number | null; booking_id: number | null;
  message: string | null; reason: string | null;
}
export interface TripDetail {
  id: number; employee_id: number; origin: string | null; destination: string | null;
  departure_date: string | null; arrival_before: string | null; cabin_preference: Cabin | null;
  preferences: Record<string, unknown>; status: string; revision: number;
  created_at: string; updated_at: string; thread_id: number | null;
  employee: Employee; manager: Employee | null; booking: Booking | null; bookings: Booking[]; approvals: Approval[]; recoveries: Recovery[];
}
export interface ThreadSummary {
  id: number; subject: string; employee_id: number; employee_name: string; trip_id: number | null;
  trip_status: string | null; latest_message_preview: string | null; latest_message_at: string | null; disrupted: boolean;
  source: "gmail" | "simulated";
}
export interface GmailStatus {
  enabled: boolean; state: "disabled" | "misconfigured" | "not_authenticated" | "connecting" | "connected" | "error";
  agent_email: string; employees: string[]; manager_email: string | null; poll_interval_seconds: number;
  last_poll_at: string | null; last_error: string | null; problems: string[]; linked_threads: number;
  inbound_failed: number; deliveries_failed: number; deliveries_sent: number;
}
export interface ThreadDetail {
  id: number; subject: string; created_at: string; employee: Employee;
  messages: Message[]; trip: TripDetail | null;
}

// ---- Sprint 2: /api/trips/{id}/options
export interface PolicyResult {
  rule_id: string; result: "passed" | "failed" | "not_applicable"; explanation: string;
  requires_manager_approval: boolean; non_overridable: boolean; exception_amount_cents: number;
}
export interface FlightEvaluation {
  flight: Flight; classification: "compliant" | "requires_approval" | "ineligible"; price_cents: number;
  policy_results: PolicyResult[]; violated_rule_ids: string[]; rank: number | null;
  hard_constraint_failures: { code: string; explanation: string }[];
}
export interface Reason { code: string; message: string; flight_ids: number[] }
export interface OptionsResult {
  trip_id: number | null; mode: string;
  outcome: "compliant_options_available" | "policy_exception_required" | "no_viable_flights" | "missing_information";
  missing_fields: string[];
  counts: { candidates: number; physically_viable: number; compliant: number; requires_approval: number; ineligible: number };
  reference_fare: { price_cents: number; flight_id: number; basis: string; explanation: string } | null;
  existing_booking: { booked_price_cents: number } | null;
  compliant_options: FlightEvaluation[]; approval_options: FlightEvaluation[];
  recommended_flight_ids: number[]; best_recommended_flight_id: number | null;
  best_exception_candidate_id: number | null; reasons: Reason[]; filtering_reasons: Reason[];
}

// ---- Sprint 3
export interface WorkflowResult {
  thread_id: number; trip_id: number; inbound_message_id: number; outbound_message_id: number | null;
  action: string; duplicate: boolean; booking_id: number | null; approval_id: number | null; outbox_ids: number[];
}
export interface TripEvent { id: number; event_type: string; created_at: string; payload: Record<string, any> }

// ---- Sprint 5
export interface Recovery {
  id: number; disruption_id: number; trip_id: number; booking_id: number; flight_id: number;
  impact: "cancelled" | "delay_violates_constraints"; status: "open" | "resolved" | "closed";
  resolution: string | null; resolution_booking_id: number | null; created_at: string; closed_at: string | null;
  event_type: string | null; delay_minutes: number | null;
}
export interface FlightOps extends Flight { active_reservations: number }
export interface AffectedTrip {
  trip_id: number; thread_id: number; employee_name: string; booking_id: number; impact: string; action: string | null;
  recovery_id: number | null; communication_id: number | null; notified: boolean; error: string | null;
}
export interface DisruptionResult {
  event_id: string; duplicate: boolean; flight_id: number; flight_number: string; type: string; flight_status: string;
  affected_count: number; notified_count: number; failed_notifications: number; recoveries_started: number; schedule_updates: number;
  proposals_invalidated: number; approvals_invalidated: number; affected_trips: AffectedTrip[];
}
