import type { OptionsResult, ThreadDetail, ThreadSummary } from "./types";

async function get<T>(path: string): Promise<T> {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`${path} -> ${res.status}`);
  return res.json() as Promise<T>;
}

export const fetchThreads = () => get<ThreadSummary[]>("/api/threads");
export const fetchThread = (id: number) => get<ThreadDetail>(`/api/threads/${id}`);
export const fetchOptions = (tripId: number) => get<OptionsResult>(`/api/trips/${tripId}/options`);
