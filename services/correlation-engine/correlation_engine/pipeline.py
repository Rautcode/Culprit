"""The deterministic pipeline — steps 2-4 of docs/07-ai-architecture.md
"Agent architecture" (Evidence -> Knowledge Graph -> Rule Engine), stopping
before RAG/LLM (steps 5-6), which don't exist yet. This is what the
Incident Simulation Harness runs a Scenario through.
"""
from __future__ import annotations

from dataclasses import dataclass

from .harness.schema import DeployEvent, EvidenceBundle, Scenario
from .knowledge_graph import KnowledgeGraph
from .memory import IncidentMemory
from .ranking.confidence import ConfidenceBreakdown, compute_confidence
from .ranking.rules import RULES, TIME_WINDOW_SECONDS, TOTAL_WEIGHT, is_observability_alert


@dataclass(frozen=True)
class RCACandidate:
    deploy_id: str
    rule_score: float
    rule_hits: tuple[str, ...]
    evidence: dict
    confidence: ConfidenceBreakdown


@dataclass(frozen=True)
class RCAResult:
    candidates: tuple[RCACandidate, ...]  # ranked, highest confidence first
    timeline: tuple[dict, ...]

    @property
    def top_candidate(self) -> RCACandidate | None:
        return self.candidates[0] if self.candidates else None


def build_timeline(bundle: EvidenceBundle) -> tuple[dict, ...]:
    events: list[dict] = []
    events += [{"type": "deploy", "occurred_at": d.occurred_at, "ref": d.id} for d in bundle.deploys]
    events += [{"type": "alert", "occurred_at": a.fired_at, "ref": a.id} for a in bundle.alerts]
    events += [{"type": "k8s_event", "occurred_at": k.occurred_at, "ref": k.reason} for k in bundle.k8s_events]
    events += [{"type": "git_commit", "occurred_at": g.occurred_at, "ref": g.sha} for g in bundle.git_commits]
    events += [{"type": "helm_release", "occurred_at": h.occurred_at, "ref": f"rev{h.revision}"} for h in bundle.helm_releases]
    events += [{"type": "terraform_change", "occurred_at": t.occurred_at, "ref": t.resource} for t in bundle.terraform_changes]
    events.sort(key=lambda e: e["occurred_at"])
    return tuple(events)


def rank_candidates(bundle: EvidenceBundle, graph: KnowledgeGraph, memory: IncidentMemory | None = None) -> tuple[RCACandidate, ...]:
    if not bundle.alerts:
        return ()

    # Multi-alert (storm) handling: each deploy is scored against EVERY
    # alert and aggregated by mean, so a shared-dependency culprit that
    # correlates consistently across the storm outranks a decoy that only
    # matches its own service's alert. For a single alert this reduces
    # exactly to the old per-alert scoring.
    candidates = []
    for deploy in bundle.deploys:
        # A cause precedes its effect: a deploy is only scored against alerts
        # that fired at or after it, and is only a candidate if at least one
        # of those is inside the correlation window (docs/07). Enforced here,
        # not per rule, so keyword or precedent evidence can't outvote time.
        preceded = [a for a in bundle.alerts if a.fired_at >= deploy.occurred_at]
        if not any((a.fired_at - deploy.occurred_at).total_seconds() <= TIME_WINDOW_SECONDS for a in preceded):
            continue

        weighted_sum = 0.0
        best_per_rule: dict[str, tuple[float, dict]] = {}
        for alert in preceded:
            for rule in RULES:
                score, rule_evidence = rule.evaluate(alert, deploy, bundle, graph, memory)
                weighted_sum += score * rule.weight
                if score > 0 and (rule.name not in best_per_rule or score > best_per_rule[rule.name][0]):
                    best_per_rule[rule.name] = (score, rule_evidence)
        rule_score = min(weighted_sum / len(bundle.alerts) / TOTAL_WEIGHT, 1.0) if TOTAL_WEIGHT else 0.0

        hits = tuple(rule.name for rule in RULES if rule.name in best_per_rule)
        evidence: dict = {name: ev for name, (_, ev) in best_per_rule.items()}
        if len(bundle.alerts) > 1:
            # How many of the storm's alerts this deploy is causally coupled
            # to (same service or graph-coupled) — the storm-grouping signal
            # the UI/LLM layers cite ("explains 4 of 4 alerts").
            evidence["alerts_correlated"] = sum(
                1 for alert in preceded
                if alert.service == deploy.service
                or graph.coupling(alert.service, deploy.service) is not None
                or (is_observability_alert(alert) and graph.monitors(deploy.service, alert.service))
            )

        # RAG term of the frozen confidence formula: similarity of the
        # best precedent for (this storm + this candidate's diff). Zero
        # without memory — the composite's ceiling stays w_rule alone,
        # which is the mechanical proof confidence can't be claimed
        # without the evidence layers that justify it.
        rag_score = 0.0
        if memory is not None:
            alerts_text = " ".join(alert.title for alert in preceded)
            matches = memory.match(alerts_text, f"{deploy.service} {deploy.diff_summary}")
            if matches:
                rag_score = min(1.0, matches[0][0])
                evidence["similar_past_incidents"] = [
                    {"incident_id": incident.incident_id, "similarity": round(similarity, 3), "resolution": incident.resolution}
                    for similarity, incident in matches
                ]

        confidence = compute_confidence(rule_score=rule_score, rag_score=rag_score)
        if confidence.composite == 0:
            continue  # nothing links this change to the incident
        candidates.append(
            RCACandidate(
                deploy_id=deploy.id,
                rule_score=rule_score,
                rule_hits=hits,
                evidence=evidence,
                confidence=confidence,
            )
        )

    return tuple(sorted(candidates, key=lambda c: c.confidence.composite, reverse=True))


def propose_rollback(deploy: DeployEvent, bundle: EvidenceBundle) -> str | None:
    """The action that undoes `deploy`, read off its own change record, or
    None when it left nothing to roll back to (console edits, feature flags).
    Only actions on the v1 allow-list (docs/07 "Guardrails"); never executed.
    ponytail: assumes the previous Helm revision was healthy."""
    if deploy.source == "helm":
        for release in bundle.helm_releases:
            if (release.service, release.occurred_at) == (deploy.service, deploy.occurred_at) and release.revision > 1:
                return f"helm_rollback:{deploy.service}:{release.revision - 1}"
    return f"pr_revert:{deploy.service}:{deploy.git_sha}" if deploy.git_sha else None


def run_scenario(scenario: Scenario, memory: IncidentMemory | None = None) -> RCAResult:
    graph = KnowledgeGraph.from_edges(scenario.evidence.service_edges)
    candidates = rank_candidates(scenario.evidence, graph, memory)
    timeline = build_timeline(scenario.evidence)
    return RCAResult(candidates=candidates, timeline=timeline)
