"""Rule Engine — v1.0 frozen rule set (SPEC_VERSION.md "v1.0 Rule Engine").

Five named, independently testable rules. Each is a pure function taking
(alert, deploy, bundle, graph) and returning (score: 0-1, evidence: dict).
No LLM anywhere in this file — see docs/07-ai-architecture.md "Rule Engine".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..harness.schema import AlertEvent, DeployEvent, EvidenceBundle
from ..knowledge_graph import KnowledgeGraph

if TYPE_CHECKING:
    from ..memory import IncidentMemory

RuleFn = Callable[[AlertEvent, DeployEvent, EvidenceBundle, KnowledgeGraph, "IncidentMemory | None"], tuple[float, dict]]

TIME_WINDOW_SECONDS = 2 * 60 * 60  # matches the +/-2h evidence-gather window in docs/07-ai-architecture.md

# Naive keyword heuristic for v1 - maps a signal found in the alert title to
# keywords that would appear in a genuinely related diff. Upgrade to
# embedding similarity only if precision on the golden eval set (see
# docs/07-ai-architecture.md "Evaluation") demands it - not before.
# ponytail: this is the ceiling of this rule until real incident data exists
# to justify something smarter.
_KEYWORD_SIGNALS: dict[str, tuple[str, ...]] = {
    "pool": ("pool", "connection", "connectionpool", "maxpoolsize"),
    "memory": ("memory", "limit", "resources", "oom"),
    "crash": ("command", "entrypoint", "image", "readinessprobe", "livenessprobe"),
    "pull": ("image", "tag", "registry", "repository"),
    "timeout": ("timeout", "deadline"),
    "config": ("configmap", "config", "env"),
    "secret": ("secret", "credentials"),
    "dns": ("dns", "resolver", "hostname"),
    "deadlock": ("lock", "transaction", "isolation"),
}


def _keywords_for(alert_title: str) -> tuple[str, ...]:
    title = alert_title.lower()
    hits: list[str] = []
    for trigger, keywords in _KEYWORD_SIGNALS.items():
        if trigger in title:
            hits.extend(keywords)
    return tuple(hits)


# Alert-title words that describe symptoms generically rather than pointing
# at any particular change — matching them against a diff is noise.
_TOKEN_STOPWORDS = frozenset({
    "after", "detected", "error", "errors", "failure", "failures",
    "high", "rate", "request", "requests", "spike", "spiking",
})


def _title_tokens(alert: AlertEvent) -> tuple[str, ...]:
    """Salient tokens from the alert title itself, so domain-specific
    regressions (a broken /cart/discount endpoint) can match a diff that
    touches discount code — app-level failures are domain-worded, and the
    class-based _KEYWORD_SIGNALS table can never enumerate them.
    ponytail: whole-token match (plural-insensitive), no embeddings —
    upgrade only if golden-set precision shows this missing real matches."""
    title = alert.title.lower().replace(alert.service.lower(), " ")
    tokens = re.split(r"[^a-z0-9]+", title)
    return tuple(t for t in tokens if len(t) >= 4 and t not in _TOKEN_STOPWORDS)


# Dependency lockfiles change on every bump; "lock" in their NAME says nothing
# about locking.
_LOCKFILE = re.compile(
    r"[\w./-]*(?:-lock\.(?:json|ya?ml)|\b(?:yarn|poetry|cargo|gemfile|composer|uv|pipfile|flake|bun|pdm)\.lock"
    r"|\.terraform\.lock\.hcl)\b",
    re.IGNORECASE,
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _stem(token: str) -> str:
    """Plural-insensitive form: timeouts == timeout, but dns/access stay."""
    return token[:-1] if len(token) > 3 and token.endswith("s") and not token.endswith("ss") else token


def _diff_tokens(diff_summary: dict) -> set[str]:
    """Whole tokens of a diff. Identifiers contribute their parts and every
    contiguous join (connectionPoolSize -> connection, pool, connectionpool,
    ...), so compounds match without raw substring hits ("lock" in "block",
    "tag" in "stage"). The envelope's own field names are not evidence; any
    other key (a changed Helm value, say) is."""
    text = " ".join(
        str(value) if key in ("summary", "files_changed") else f"{key} {value}"
        for key, value in diff_summary.items()
    )
    tokens: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9]+", _LOCKFILE.sub(" ", text)):
        parts = _CAMEL_BOUNDARY.split(word)
        for i in range(len(parts)):
            for j in range(i + 1, len(parts) + 1):
                tokens.add(_stem("".join(parts[i:j]).lower()))
    return tokens


# Alert titles carrying these markers describe monitoring symptoms rather
# than service symptoms — the only alert class for which a change on the
# MONITORING system (monitored_by edges) is a plausible cause (ADR 0002).
_OBSERVABILITY_MARKERS = ("metrics", "scrape", "monitoring", "telemetry", "absent")


def is_observability_alert(alert: AlertEvent) -> bool:
    title = alert.title.lower()
    return any(marker in title for marker in _OBSERVABILITY_MARKERS)


def _monitoring_path(alert: AlertEvent, deploy: DeployEvent, graph: KnowledgeGraph) -> bool:
    return is_observability_alert(alert) and graph.monitors(deploy.service, alert.service)


def time_proximity(alert: AlertEvent, deploy: DeployEvent, bundle: EvidenceBundle, graph: KnowledgeGraph, memory: "IncidentMemory | None" = None) -> tuple[float, dict]:
    # Fires for the alerting service itself and for anything causally
    # coupled to it — a dependency of the alerter (bad_configmap), a
    # sibling sharing a resource with it (deadlock), or its monitoring
    # system when the symptom is observability-shaped (broken_scraping).
    # Deploys with no causal coupling stay at zero no matter how close in
    # time (crash_loop_backoff's cross-service decoy).
    if (
        deploy.service != alert.service
        and graph.coupling(alert.service, deploy.service) is None
        and not _monitoring_path(alert, deploy, graph)
    ):
        return 0.0, {}
    delta = (alert.fired_at - deploy.occurred_at).total_seconds()
    if delta < 0 or delta > TIME_WINDOW_SECONDS:
        return 0.0, {}
    score = max(0.0, 1 - delta / TIME_WINDOW_SECONDS)
    return score, {"gap_seconds": delta, "deploy_id": deploy.id}


def ownership_distance(alert: AlertEvent, deploy: DeployEvent, bundle: EvidenceBundle, graph: KnowledgeGraph, memory: "IncidentMemory | None" = None) -> tuple[float, dict]:
    # Direction matters: causality flows from a dependency to its dependents,
    # so we ask "does the alerting service's depends_on chain reach the
    # deployed service?" (alert.service -> deploy.service) — plus the
    # sibling case: both depend on a shared resource (deadlock scenario).
    # The reverse traversal would score deploys on *dependents* of the
    # alerter, which rarely cause its incidents; coupling() excludes it.
    coupled = graph.coupling(alert.service, deploy.service)
    if coupled is None:
        # Fallback channel: the deploy is on the alerter's MONITORING
        # system and the symptom is observability-shaped — scored as one
        # hop, same as a direct dependency (ADR 0002). Runtime coupling
        # takes precedence when both exist.
        if _monitoring_path(alert, deploy, graph):
            return max(0.0, 1 - 1 / 3), {
                "hops": 1,
                "monitoring_path": True,
                "deploy_service": deploy.service,
                "alert_service": alert.service,
            }
        return 0.0, {}
    hops, shared = coupled
    score = max(0.0, 1 - hops / 3)
    evidence = {"hops": hops, "deploy_service": deploy.service, "alert_service": alert.service}
    if shared is not None:
        evidence["shared_dependency"] = shared
    return score, evidence


def diff_keyword_match(alert: AlertEvent, deploy: DeployEvent, bundle: EvidenceBundle, graph: KnowledgeGraph, memory: "IncidentMemory | None" = None) -> tuple[float, dict]:
    # Two keyword sources, unioned: class-based signals (infra failure
    # classes like pool/memory/pull) and salient tokens from the alert
    # title itself (domain words like a broken endpoint's name).
    candidates = (*_keywords_for(alert.title), *_title_tokens(alert))
    if not candidates:
        return 0.0, {}
    diff_tokens = _diff_tokens(deploy.diff_summary)
    # Keyed by stem so "timeout" and "timeouts" count as one match.
    by_stem: dict[str, str] = {}
    for kw in candidates:
        if _stem(kw) in diff_tokens:
            by_stem.setdefault(_stem(kw), kw)
    matched = tuple(sorted(by_stem.values()))
    if not matched:
        return 0.0, {}
    score = min(1.0, 0.4 * len(matched))
    return score, {"matched_keywords": matched, "deploy_id": deploy.id}


def historical_pattern_match(alert: AlertEvent, deploy: DeployEvent, bundle: EvidenceBundle, graph: KnowledgeGraph, memory: "IncidentMemory | None" = None) -> tuple[float, dict]:
    # "Have we seen this exact failure shape before?" — cosine similarity of
    # (current alert + THIS candidate's diff) against resolved-incident
    # memory. Scoring per candidate is what makes it a ranking signal: the
    # true culprit's diff resembles the past culprit's diff; a decoy's
    # doesn't, even under the same alert. Retrieval below PRECEDENT_FLOOR
    # scores zero — false precedent is worse than no precedent.
    if memory is None:
        return 0.0, {}
    matches = memory.match(alert.title, f"{deploy.service} {deploy.diff_summary}", k=1)
    if not matches:
        return 0.0, {}
    similarity, past = matches[0]
    return min(1.0, similarity), {
        "incident_id": past.incident_id,
        "similarity": round(similarity, 3),
        "past_root_cause": past.root_cause_summary,
        "past_resolution": past.resolution,
    }


def blast_radius_weight(alert: AlertEvent, deploy: DeployEvent, bundle: EvidenceBundle, graph: KnowledgeGraph, memory: "IncidentMemory | None" = None) -> tuple[float, dict]:
    # Blast radius = how many services DEPEND ON the deployed service (reverse
    # traversal), not how many it depends on. A shared dependency like an auth
    # service — depends on nothing, depended on by everything — is the most
    # likely systemic culprit and must score highest here, not zero.
    count = graph.dependent_count(deploy.service)
    if count == 0:
        return 0.0, {}
    score = min(1.0, count / 10)
    return score, {"dependent_count": count, "service": deploy.service}


@dataclass(frozen=True)
class Rule:
    name: str
    weight: float
    evaluate: RuleFn


RULES: tuple[Rule, ...] = (
    Rule("time_proximity", 1.0, time_proximity),
    Rule("ownership_distance", 0.8, ownership_distance),
    Rule("diff_keyword_match", 1.2, diff_keyword_match),
    Rule("historical_pattern_match", 1.0, historical_pattern_match),
    Rule("blast_radius_weight", 0.6, blast_radius_weight),
)

RULE_NAMES: tuple[str, ...] = tuple(rule.name for rule in RULES)
TOTAL_WEIGHT: float = sum(rule.weight for rule in RULES)
