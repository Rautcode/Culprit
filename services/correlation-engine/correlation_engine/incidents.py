"""Live incidents: stored evidence -> grouped alerts -> verdict -> JSON.

Nothing here is saved. An incident is recomputed from the evidence on every
read, so a deploy webhook that arrives after the alert still changes the
verdict, and a replayed webhook changes nothing.
ponytail: recomputes the last LOOKBACK of evidence per read; store verdicts
when that is slow or when people can comment on an incident.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

from .collection.store import EvidenceStore
from .harness.schema import AlertEvent, EvidenceBundle
from .knowledge_graph import KnowledgeGraph
from .memory import IncidentMemory
from .pipeline import RCAResult, build_timeline, propose_rollback, rank_candidates
from .ranking.rules import TIME_WINDOW_SECONDS

LOOKBACK = timedelta(days=7)
STORM_GAP = timedelta(minutes=10)


def group_alerts(alerts: tuple[AlertEvent, ...], graph: KnowledgeGraph) -> list[list[AlertEvent]]:
    """One storm = one incident: an alert joins a group whose last alert is
    within STORM_GAP and which has an alert on the same or a coupled service.
    Unrelated services failing together stay separate incidents.
    ponytail: joins the first group that fits; never merges two groups."""
    groups: list[list[AlertEvent]] = []
    for alert in sorted(alerts, key=lambda a: (a.fired_at, a.id)):
        for group in groups:
            if alert.fired_at - group[-1].fired_at <= STORM_GAP and any(
                graph.coupling(alert.service, other.service) or graph.coupling(other.service, alert.service)
                for other in group
            ):
                group.append(alert)
                break
        else:
            groups.append([alert])
    return groups


def live_incidents(store, memory: IncidentMemory | None, now: datetime) -> list[dict]:
    """Every incident in the last LOOKBACK, newest first."""
    window = timedelta(seconds=TIME_WINDOW_SECONDS)
    evidence = store.bundle(now - LOOKBACK - window, now)
    graph = KnowledgeGraph.from_edges(evidence.service_edges)
    # In memory from here, so the number of incidents doesn't add queries.
    snapshot = EvidenceStore()
    for deploy in evidence.deploys:
        snapshot.add_deploy(deploy)
    for event in evidence.k8s_events:
        snapshot.add_k8s_event(event)

    incidents = []
    for group in group_alerts(tuple(a for a in evidence.alerts if a.fired_at >= now - LOOKBACK), graph):
        bundle = replace(snapshot.bundle_for_alerts(group), alerts=tuple(group), service_edges=evidence.service_edges)
        result = RCAResult(candidates=rank_candidates(bundle, graph, memory), timeline=build_timeline(bundle))
        incidents.append(incident_json(group[0].id, bundle, result))
    return incidents[::-1]


def incident_json(incident_id: str, bundle: EvidenceBundle, result: RCAResult, extra: dict | None = None) -> dict:
    """The one response shape, for the live API and the UI's simulated export
    (apps/web/lib/types.ts)."""
    first = bundle.alerts[0]
    deploys = {d.id: d for d in bundle.deploys}
    top = result.top_candidate
    return {
        "id": incident_id,
        "title": first.title,
        "service": first.service,
        "severity": first.severity,
        "status": "identified" if top else "investigating",
        "opened_at": first.fired_at.isoformat(),
        **(extra or {}),
        "alerts": [
            {"id": a.id, "service": a.service, "title": a.title,
             "severity": a.severity, "fired_at": a.fired_at.isoformat()}
            for a in bundle.alerts
        ],
        "timeline": [
            {"type": e["type"], "occurred_at": e["occurred_at"].isoformat(), "ref": e["ref"]}
            for e in result.timeline
        ],
        "rca_candidates": [
            {
                "rank": rank,
                "deploy_id": c.deploy_id,
                "service": deploys[c.deploy_id].service,
                "summary": deploys[c.deploy_id].diff_summary.get("summary", ""),
                "deployed_by": deploys[c.deploy_id].deployed_by,
                "occurred_at": deploys[c.deploy_id].occurred_at.isoformat(),
                "confidence": round(c.confidence.composite, 3),
                "confidence_breakdown": {
                    "rule_score": round(c.confidence.rule_score, 3),
                    "rag_score": round(c.confidence.rag_score, 3),
                    "llm_adjustment": round(c.confidence.llm_adjustment, 3),
                },
                "rule_hits": list(c.rule_hits),
                "evidence": json.loads(json.dumps(c.evidence, default=str)),
            }
            for rank, c in enumerate(result.candidates, start=1)
        ],
        "proposed_remediation": propose_rollback(deploys[top.deploy_id], bundle) if top else None,
    }
