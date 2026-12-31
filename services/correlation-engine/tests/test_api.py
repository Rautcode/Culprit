"""The API, called as a plain WSGI function: a signed webhook in, the right
verdict out, and nothing in for anyone without the secret."""
import hashlib
import hmac
import io
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from correlation_engine.api import MAX_BODY, create_app
from correlation_engine.collection.store import EvidenceStore
from correlation_engine.harness.schema import AlertEvent, ServiceEdge
from correlation_engine.incidents import group_alerts
from correlation_engine.knowledge_graph import KnowledgeGraph
from tests.test_collection import ALERTMANAGER_WEBHOOK, CULPRIT_DEPLOY_WEBHOOK, DECOY_DEPLOY_WEBHOOK

SECRET, ALERTS, READ = "github-secret-0123", "alerts-token-0123", "read-token-012345"
NOW = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
GITHUB, ALERTMANAGER, INCIDENTS = "/v1/webhooks/github", "/v1/webhooks/alertmanager", "/v1/incidents"


def _memory_store():
    store = EvidenceStore()

    @contextmanager
    def open_store():
        yield store, None
    return open_store


def _postgres_store():
    psycopg = pytest.importorskip("psycopg")
    from correlation_engine.db.postgres import PostgresEvidenceStore, PostgresIncidentMemory, apply_schema
    dsn = os.environ["POSTGRES_DSN"]
    with psycopg.connect(dsn) as conn:
        apply_schema(conn)
        conn.execute("TRUNCATE deploy_events, alerts, k8s_events, service_edges, services, resolved_incidents")

    @contextmanager
    def open_store():
        with psycopg.connect(dsn) as conn:
            yield PostgresEvidenceStore(conn), PostgresIncidentMemory(conn)
    return open_store


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.skipif(
    not os.environ.get("POSTGRES_DSN"), reason="POSTGRES_DSN not set"))])
def app(request):
    open_store = _memory_store() if request.param == "memory" else _postgres_store()
    return create_app(open_store, SECRET, ALERTS, READ, now=lambda: NOW)


def call(app, method, path, body=b"", **headers):
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_LENGTH": str(len(body)),
               "wsgi.input": io.BytesIO(body), **{f"HTTP_{k}": v for k, v in headers.items()}}
    seen = []
    data = b"".join(app(environ, lambda status, _: seen.append(int(status[:3]))))
    return seen[0], json.loads(data)


def github(app, payload, event="deployment", secret=SECRET):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return call(app, "POST", GITHUB, body, X_HUB_SIGNATURE_256=signature, X_GITHUB_EVENT=event)


def alertmanager(app, payload, token=ALERTS):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return call(app, "POST", ALERTMANAGER, body, AUTHORIZATION=f"Bearer {token}")


def incidents(app, path=INCIDENTS, token=READ):
    return call(app, "GET", path, AUTHORIZATION=f"Bearer {token}")


def _with(payload, **alert):
    return {"alerts": [{**payload["alerts"][0], **alert}]}


def test_webhooks_in_verdict_out(app):
    for deploy in (DECOY_DEPLOY_WEBHOOK, CULPRIT_DEPLOY_WEBHOOK):
        assert github(app, deploy) == (202, {"received": 1, "new": 1})
    assert alertmanager(app, ALERTMANAGER_WEBHOOK) == (202, {"received": 1, "new": 1})

    status, body = incidents(app)
    assert status == 200
    (incident,) = body["incidents"]
    assert incident["status"] == "identified"
    assert [c["deploy_id"] for c in incident["rca_candidates"]] == ["gh-2002", "gh-2001"]
    assert incident["proposed_remediation"] == "pr_revert:checkout-service:a3f21c9"
    assert incidents(app, f"{INCIDENTS}/{incident['id']}") == (200, incident)


def test_retried_webhooks_change_nothing(app):
    for _ in range(2):
        github(app, CULPRIT_DEPLOY_WEBHOOK)
        alertmanager(app, ALERTMANAGER_WEBHOOK)
    assert github(app, CULPRIT_DEPLOY_WEBHOOK)[1]["new"] == 0
    assert len(incidents(app)[1]["incidents"]) == 1


def test_deploy_arriving_after_the_alert_still_counts(app):
    alertmanager(app, ALERTMANAGER_WEBHOOK)
    assert incidents(app)[1]["incidents"][0]["status"] == "investigating"
    github(app, CULPRIT_DEPLOY_WEBHOOK)
    assert incidents(app)[1]["incidents"][0]["rca_candidates"][0]["deploy_id"] == "gh-2002"


def test_the_same_alert_firing_again_is_a_new_incident(app):
    alertmanager(app, _with(ALERTMANAGER_WEBHOOK, startsAt="2026-07-17T09:00:00Z"))
    assert alertmanager(app, ALERTMANAGER_WEBHOOK)[1]["new"] == 1
    assert [i["opened_at"][:10] for i in incidents(app)[1]["incidents"]] == ["2026-07-18", "2026-07-17"]


def test_nothing_without_the_secret(app):
    assert github(app, CULPRIT_DEPLOY_WEBHOOK, secret="wrong")[0] == 401
    assert call(app, "POST", GITHUB, b"{}", X_GITHUB_EVENT="deployment")[0] == 401
    assert call(app, "POST", GITHUB, b"{}", X_HUB_SIGNATURE_256="sha256=\xff")[0] == 401
    # Each token opens only its own door.
    assert alertmanager(app, ALERTMANAGER_WEBHOOK, token=READ)[0] == 401
    assert incidents(app, token=ALERTS)[0] == 401
    assert call(app, "GET", INCIDENTS)[0] == 401
    assert incidents(app)[1]["incidents"] == []


@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b"null", b'"text"', b"[" * 100_000, b'{"alerts": [1]}', b'{"alerts": [{"status": "firing"}]}',
    *(json.dumps(_with(ALERTMANAGER_WEBHOOK, **bad)).encode() for bad in (
        {"startsAt": "yesterday"}, {"startsAt": 5}, {"labels": {"service": {"a": 1}}}, {"labels": {"service": None}},
        {"annotations": {"summary": "a\0b"}}, {"annotations": {"summary": "\ud800"}}, {"annotations": {"summary": "x" * 5000}})),
])
def test_bad_payloads_are_refused_not_stored(app, body):
    assert alertmanager(app, body)[0] == 400
    assert incidents(app)[1]["incidents"] == []


def test_one_bad_alert_stores_none_of_the_payload(app):
    good = ALERTMANAGER_WEBHOOK["alerts"][0]
    assert alertmanager(app, {"alerts": [good, {**good, "startsAt": "yesterday"}]})[0] == 400
    assert incidents(app)[1]["incidents"] == []


def test_a_timestamp_without_a_zone_does_not_break_reads(app):
    alertmanager(app, _with(ALERTMANAGER_WEBHOOK, startsAt="2026-07-18T14:32:30"))
    github(app, CULPRIT_DEPLOY_WEBHOOK)
    assert incidents(app)[0] == 200


def test_other_requests(app):
    assert github(app, {"zen": "hi"}, event="ping") == (202, {"ignored": "ping"})
    assert call(app, "GET", "/healthz") == (200, {"status": "ok"})
    assert call(app, "GET", GITHUB)[0] == 405
    assert call(app, "GET", "/")[0] == 404
    assert incidents(app, f"{INCIDENTS}/nope")[0] == 404
    big = call(app, "POST", ALERTMANAGER, b"x" * (MAX_BODY + 1), AUTHORIZATION=f"Bearer {ALERTS}")
    assert big[0] == 413


def test_a_crash_is_a_500_that_says_nothing_private():
    def broken():
        raise RuntimeError("password=hunter2")
    status, body = incidents(create_app(broken, SECRET, ALERTS, READ))
    assert status == 500 and "hunter2" not in json.dumps(body)


def test_weak_secrets_are_refused():
    with pytest.raises(ValueError, match="API_TOKEN"):
        create_app(_memory_store(), SECRET, ALERTS, "short")


def test_alerts_group_by_time_and_topology():
    graph = KnowledgeGraph.from_edges((ServiceEdge("web", "auth", "depends_on"),))
    at = lambda service, minutes: AlertEvent(f"{service}{minutes}", service, "t", "high", NOW + timedelta(minutes=minutes))  # noqa: E731
    groups = group_alerts((at("web", 5), at("auth", 0), at("billing", 1), at("auth", 40)), graph)
    assert [[a.id for a in g] for g in groups] == [["auth0", "web5"], ["billing1"], ["auth40"]]
