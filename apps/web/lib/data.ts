import raw from "./incidents.json";
import type { Incident } from "./types";

// Simulated: real pipeline runs on the harness scenarios
// (scripts/export_incidents.py). Live: the API
// (services/correlation-engine, correlation_engine/api.py), when
// CULPRIT_API_URL and CULPRIT_API_TOKEN are set. Server-side only: the token
// must never reach the browser.
const simulated = (raw as { incidents: Incident[] }).incidents;

export function simulatedIncidents(): Incident[] {
  return simulated;
}

async function fromApi<T>(path: string): Promise<T | null> {
  const response = await fetch(`${process.env.CULPRIT_API_URL}${path}`, {
    headers: { Authorization: `Bearer ${process.env.CULPRIT_API_TOKEN}` },
    cache: "no-store",
    signal: AbortSignal.timeout(5000),
  });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`API answered ${response.status}`);
  return response.json();
}

/** null: no API configured. "down": configured but not answering. */
export async function liveIncidents(): Promise<Incident[] | "down" | null> {
  if (!process.env.CULPRIT_API_URL) return null;
  try {
    return (await fromApi<{ incidents: Incident[] }>("/v1/incidents"))?.incidents ?? "down";
  } catch (error) {
    console.error("live incidents:", error);
    return "down";
  }
}

export async function getIncident(id: string): Promise<Incident | null> {
  const found = simulated.find((incident) => incident.id === id);
  if (found || !process.env.CULPRIT_API_URL) return found ?? null;
  return fromApi<Incident>(`/v1/incidents/${encodeURIComponent(id)}`);
}
