"""Ranking regressions on evidence shaped like real incidents, not authored
scenarios: stale and post-alert deploys, incidental keyword matches."""
from datetime import datetime, timedelta

import pytest

from correlation_engine.harness.schema import AlertEvent, DeployEvent, EvidenceBundle
from correlation_engine.knowledge_graph import KnowledgeGraph
from correlation_engine.pipeline import rank_candidates

T0 = datetime(2026, 1, 1, 12)


def deploy(id, summary, minutes, service="api", files=(), **extra):
    return DeployEvent(id, service, "test", None,
                       {"summary": summary, "files_changed": list(files), **extra},
                       "dev", T0 + timedelta(minutes=minutes))


def rank(title, *deploys, alert_minutes=(0,)):
    alerts = tuple(AlertEvent(f"a{m}", "api", title, "high", T0 + timedelta(minutes=m)) for m in alert_minutes)
    return rank_candidates(EvidenceBundle(deploys=deploys, alerts=alerts), KnowledgeGraph.from_edges(()))


def keywords(title, summary, **kwargs):
    (candidate,) = rank(title, deploy("d", summary, -5, **kwargs))
    return set(candidate.evidence.get("diff_keyword_match", {}).get("matched_keywords", ()))


@pytest.mark.parametrize("minutes", [30, -90 * 24 * 60], ids=["after-alert", "90-days-old"])
def test_deploy_outside_window_is_not_a_candidate(minutes):
    ranked = rank("connection pool exhausted",
                  deploy("recent", "bump http client", -5),
                  deploy("impossible", "raise connection pool maxPoolSize", minutes))
    assert [c.deploy_id for c in ranked] == ["recent"]


def test_window_edges_are_inclusive():
    ranked = rank("latency", deploy("at-alert", "x", 0), deploy("at-limit", "x", -120))
    assert {c.deploy_id for c in ranked} == {"at-alert", "at-limit"}


def test_mid_storm_deploy_gets_no_credit_for_alerts_that_preceded_it():
    ranked = rank("connection pool exhausted",
                  deploy("culprit", "shrink connection pool", -5),
                  deploy("mitigation", "raise connection pool", 5),
                  alert_minutes=(0, 10))
    assert [c.deploy_id for c in ranked] == ["culprit", "mitigation"]
    assert [c.evidence["alerts_correlated"] for c in ranked] == [2, 1]


def test_deploy_with_no_evidence_is_not_a_candidate():
    assert rank("latency p99", deploy("unrelated", "docs", -5, service="other")) == ()


@pytest.mark.parametrize("title, summary, files", [
    ("deadlock detected", "bump deps", ["web/package-lock.json", "yarn.lock", ".terraform.lock.hcl"]),
    ("deadlock detected", "block abusive clients", []),
    ("image pull failure", "promote to stage", []),
    ("files changed summary mismatch", "noop", []),
])
def test_incidental_text_is_not_a_keyword_match(title, summary, files):
    assert keywords(title, summary, files=files) == set()


@pytest.mark.parametrize("title, summary, expected", [
    ("pool exhausted", "reduce db.connectionPoolSize", {"connection", "pool", "connectionpool"}),
    ("config error", "edit payments ConfigMap", {"config", "configmap"}),
    ("dns down", "restart CoreDNS", {"dns"}),
    ("upstream timeouts", "set HTTP_CLIENT_TIMEOUT_MS", {"timeout"}),  # plural counts once
    ("deadlock detected", "take row locks earlier", {"lock"}),
])
def test_identifiers_and_plurals_still_match(title, summary, expected):
    assert keywords(title, summary) == expected


def test_structured_diff_keys_still_match():
    assert "pool" in keywords("pool exhausted", "tune", values={"maxPoolSize": 5})
    (candidate,) = rank("pool exhausted", deploy("d", "tune", -5, maxPoolSize=5))
    assert "maxpoolsize" in candidate.evidence["diff_keyword_match"]["matched_keywords"]


def test_proposed_fix_is_derived_and_matches_the_answer_key():
    """The proposal comes from the change record; the scenario's hand-written
    expected_rollback is only what it is graded against."""
    from correlation_engine.harness.scenarios import ALL_SCENARIOS
    from correlation_engine.pipeline import propose_rollback, run_scenario

    for scenario in ALL_SCENARIOS:
        top_id = run_scenario(scenario).top_candidate.deploy_id
        deploy = next(d for d in scenario.evidence.deploys if d.id == top_id)
        # Reverting a flag isn't on the v1 allow-list, so nothing is proposed.
        expected = None if scenario.id == "feature_flag_failure" else scenario.expected_rollback
        assert propose_rollback(deploy, scenario.evidence) == expected, scenario.id
