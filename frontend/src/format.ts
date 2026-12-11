// Flight times carry the airport-local offset ("...T14:00:00-05:00"); show the local wall clock as written.
export function localTime(iso: string): string {
  const m = iso.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return iso;
  const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
  const date = d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
  const h = +m[4];
  const t = `${h % 12 || 12}:${m[5]} ${h < 12 ? "AM" : "PM"}`;
  return `${date}, ${t} (UTC${iso.slice(-6)})`;
}

export function utcStamp(iso: string): string {
  return new Date(iso).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "UTC" }) + " UTC";
}

export const money = (n: number) => `$${n.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
export const label = (s: string) => s.replace(/_/g, " ");
