import Link from "next/link";
import { liveIncidents, simulatedIncidents } from "@/lib/data";
import type { Incident } from "@/lib/types";
import { SeverityDot, ConfidencePill, utc } from "./ui";

export const metadata = { title: "Incidents · Culprit" };
// Live incidents change between requests, and the API's address is only
// known when the container runs.
export const dynamic = "force-dynamic";

export default async function IncidentList() {
  const live = await liveIncidents();
  const simulated = simulatedIncidents();
  return (
    <div className="mx-auto max-w-5xl px-6 py-8">
      <h1 className="mb-6 text-xl font-semibold text-zinc-50">Incidents</h1>
      {live !== null && (
        <section className="mb-10">
          <SectionHeading title="Live" note="last 7 days" />
          {live === "down" ? (
            <p role="alert" className="rounded-lg border border-amber-800/60 px-4 py-3 text-sm text-amber-300">
              Live incidents can&apos;t be loaded right now. This doesn&apos;t mean there are none.
            </p>
          ) : live.length === 0 ? (
            <p className="rounded-lg border border-zinc-800 px-4 py-3 text-sm text-zinc-400">
              No alerts in the last 7 days.
            </p>
          ) : (
            <Rows incidents={live} />
          )}
        </section>
      )}
      <section>
        <SectionHeading title="Simulated" note={`${simulated.length} scenarios`} />
        <Rows incidents={simulated} />
        <p className="mt-4 text-xs text-zinc-400">
          Every row is a real run of the correlation pipeline against a simulated
          incident from the harness catalog — nothing here is mocked UI data.
        </p>
      </section>
    </div>
  );
}

function SectionHeading({ title, note }: { title: string; note: string }) {
  return (
    <div className="mb-3 flex items-baseline justify-between">
      <h2 className="text-sm font-semibold uppercase tracking-wide text-zinc-400">{title}</h2>
      <span className="text-sm text-zinc-400">{note}</span>
    </div>
  );
}

function Rows({ incidents }: { incidents: Incident[] }) {
  return (
    <div className="divide-y divide-zinc-800/80 rounded-lg border border-zinc-800 bg-zinc-900/40">
      {incidents.map((incident) => {
        const top = incident.rca_candidates.at(0);
        return (
          <Link
            key={incident.id}
            href={`/incidents/${encodeURIComponent(incident.id)}`}
            className="flex items-center gap-4 px-4 py-3 hover:bg-zinc-900 transition-colors"
          >
            <SeverityDot severity={incident.severity} />
            <div className="min-w-0 flex-1">
              <div className="truncate font-medium text-zinc-100">{incident.title}</div>
              <div className="mt-0.5 text-xs text-zinc-500">
                <span className="font-mono">{incident.service}</span>
                {" · "}
                {incident.rca_candidates.length} candidate
                {incident.rca_candidates.length === 1 ? "" : "s"}
                {" · "}
                {utc(incident.opened_at)}
              </div>
            </div>
            {top ? (
              <>
                <span className="hidden text-xs text-zinc-500 sm:block">
                  top cause <span className="font-mono text-zinc-400">{top.deploy_id}</span>
                </span>
                <ConfidencePill value={top.confidence} />
              </>
            ) : (
              <span className="text-xs text-zinc-400">no cause found</span>
            )}
          </Link>
        );
      })}
    </div>
  );
}
