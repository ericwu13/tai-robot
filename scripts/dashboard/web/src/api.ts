/** The part of GET /api/fleet this page reads. */
export interface Fleet {
  dashboard: { version: string; commit: string | null };
}

export async function getFleet(signal: AbortSignal): Promise<Fleet> {
  const reply = await fetch("/api/fleet", { signal, cache: "no-store" });
  if (!reply.ok) throw new Error(`/api/fleet answered ${reply.status}`);
  return reply.json();
}
