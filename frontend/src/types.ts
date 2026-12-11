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
  status: string; created_at: string; flight: Flight | null;
}
export interface TripDetail {
  id: number; employee_id: number; origin: string | null; destination: string | null;
  departure_date: string | null; arrival_before: string | null; cabin_preference: Cabin | null;
  preferences: Record<string, unknown>; status: string; revision: number;
  created_at: string; updated_at: string; thread_id: number | null;
  employee: Employee; manager: Employee | null; booking: Booking | null; approvals: unknown[];
}
export interface ThreadSummary {
  id: number; subject: string; employee_id: number; employee_name: string; trip_id: number | null;
  trip_status: string | null; latest_message_preview: string | null; latest_message_at: string | null;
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
