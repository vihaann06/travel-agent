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
  direction: "inbound" | "outbound"; created_at: string;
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
