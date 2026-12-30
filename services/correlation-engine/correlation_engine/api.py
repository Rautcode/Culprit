"""Culprit's HTTP API: webhooks in, incidents out (ADR 0004).

    POST /v1/webhooks/github        `deployment` events, HMAC-signed by GitHub
    POST /v1/webhooks/alertmanager  Alertmanager, bearer token
    GET  /v1/incidents              last 7 days, bearer token
    GET  /v1/incidents/{id}
    GET  /healthz

A plain WSGI app: five routes don't need a framework, and tests call it
directly. Only /v1/webhooks/ is meant to be reachable from the internet.

Settings (all required except the last; it won't start without them):
    POSTGRES_DSN, GITHUB_WEBHOOK_SECRET, ALERTMANAGER_TOKEN, API_TOKEN
    CULPRIT_EDGES_FILE   service topology, same format as `diagnose --edges-file`

Run: culprit-api
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import uuid
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timezone
from http import HTTPStatus

from .collection.adapters import parse_alertmanager, parse_github_deployment
from .incidents import live_incidents

MAX_BODY = 1_000_000
MAX_TEXT = 2_000
MIN_SECRET = 16
log = logging.getLogger("culprit.api")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _bearer(environ: dict, token: str) -> None:
    sent = environ.get("HTTP_AUTHORIZATION", "").encode("latin-1", "replace")
    if not hmac.compare_digest(sent, f"Bearer {token}".encode()):
        raise ApiError(401, "unauthorized", "Missing or wrong bearer token.")


def _body(environ: dict) -> bytes:
    try:
        length = int(environ.get("CONTENT_LENGTH") or "")
    except ValueError:
        raise ApiError(411, "length_required", "Content-Length is required.") from None
    if not 0 <= length <= MAX_BODY:
        raise ApiError(413, "too_large", f"The limit is {MAX_BODY} bytes.")
    return environ["wsgi.input"].read(length)


def _check_text(value) -> None:
    """Only text Postgres can store; a page of it is no title."""
    if not isinstance(value, str) or "\0" in value or len(value) > MAX_TEXT:
        raise ValueError("a text field has the wrong type, a NUL, or is too long")
    value.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError


def _parse(raw: bytes, parser) -> tuple:
    """Every event in the payload, or a 400: never half a payload."""
    try:
        payload = json.loads(raw)
        parsed = parser(payload)
        events = parsed if isinstance(parsed, tuple) else (parsed,)
        for event in events:
            for field in fields(event):
                value = getattr(event, field.name)
                if isinstance(value, dict):
                    for item in value.values():
                        _check_text(item)
                elif not (isinstance(value, datetime) or (field.name == "git_sha" and value is None)):
                    _check_text(value)
        return events
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError) as exc:
        raise ApiError(400, "bad_payload", f"Not a payload this endpoint understands ({type(exc).__name__}).") from None


def create_app(open_store, github_secret: str, alertmanager_token: str, api_token: str,
               now=lambda: datetime.now(timezone.utc)):
    """`open_store()` is a context manager yielding (evidence store, memory);
    everything done inside one request commits or fails together."""
    for name, value in (("GITHUB_WEBHOOK_SECRET", github_secret), ("ALERTMANAGER_TOKEN", alertmanager_token), ("API_TOKEN", api_token)):
        if len(value) < MIN_SECRET:
            raise ValueError(f"{name} must be at least {MIN_SECRET} characters")

    def github(environ):
        raw = _body(environ)
        expected = "sha256=" + hmac.new(github_secret.encode(), raw, hashlib.sha256).hexdigest()
        sent = environ.get("HTTP_X_HUB_SIGNATURE_256", "").encode("latin-1", "replace")
        if not hmac.compare_digest(sent, expected.encode()):
            raise ApiError(401, "bad_signature", "X-Hub-Signature-256 doesn't match the body.")
        event = environ.get("HTTP_X_GITHUB_EVENT", "")
        if event != "deployment":
            return 202, {"ignored": event}  # ping, deployment_status, ...
        (deploy,) = _parse(raw, parse_github_deployment)
        with open_store() as (store, _):
            return 202, {"received": 1, "new": int(store.add_deploy(deploy))}

    def alertmanager(environ):
        _bearer(environ, alertmanager_token)
        alerts = _parse(_body(environ), parse_alertmanager)
        with open_store() as (store, _):
            return 202, {"received": len(alerts), "new": sum(store.add_alert(a) for a in alerts)}

    def incidents(environ, incident_id=None):
        _bearer(environ, api_token)
        with open_store() as (store, memory):
            found = live_incidents(store, memory, now())
        if incident_id is None:
            return 200, {"incidents": found}
        for incident in found:
            if incident["id"] == incident_id:
                return 200, incident
        raise ApiError(404, "incident_not_found", "No such incident in the last 7 days.")

    def healthz(environ):
        with open_store():
            return 200, {"status": "ok"}

    routes = {
        "/v1/webhooks/github": ("POST", github),
        "/v1/webhooks/alertmanager": ("POST", alertmanager),
        "/v1/incidents": ("GET", incidents),
        "/healthz": ("GET", healthz),
    }

    def handle(environ):
        path = environ.get("PATH_INFO", "")
        method, handler = routes.get(path, (None, None))
        prefix = "/v1/incidents/"
        if handler is None and path.startswith(prefix):
            # WSGI hands over UTF-8 path bytes as latin-1.
            wanted = path[len(prefix):].encode("latin-1", "replace").decode("utf-8", "replace")
            method, handler = "GET", lambda env: incidents(env, wanted)
        if handler is None:
            raise ApiError(404, "not_found", "No such endpoint.")
        if environ["REQUEST_METHOD"] != method:
            raise ApiError(405, "method_not_allowed", f"Use {method}.")
        return handler(environ)

    def app(environ, start_response):
        request_id = uuid.uuid4().hex[:12]
        try:
            status, body = handle(environ)
        except ApiError as exc:
            status, body = exc.status, {"error": {"code": exc.code, "message": exc.message, "request_id": request_id}}
        except Exception:
            log.exception("request %s failed", request_id)
            status, body = 500, {"error": {"code": "internal", "message": "Something broke on our side.", "request_id": request_id}}
        if environ.get("PATH_INFO") != "/healthz" or status != 200:
            log.info("%s %s %r %s %s", request_id, environ["REQUEST_METHOD"], environ.get("PATH_INFO", "")[:200], status,
                     "" if status == 200 else json.dumps(body)[:300])
        data = json.dumps(body).encode()
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store")])
        return [data]

    return app


def main() -> None:
    import psycopg
    import waitress

    from .cli import load_edges
    from .db.postgres import PostgresEvidenceStore, PostgresIncidentMemory, apply_schema

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    names = ("POSTGRES_DSN", "GITHUB_WEBHOOK_SECRET", "ALERTMANAGER_TOKEN", "API_TOKEN")
    if missing := [n for n in names if not os.environ.get(n)]:
        raise SystemExit(f"missing settings: {', '.join(missing)}")
    dsn, *secrets = (os.environ[n] for n in names)

    # ponytail: a connection per request survives a database restart with no
    # pool to manage; add psycopg_pool when connecting shows up in latency.
    @contextmanager
    def open_store():
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            yield PostgresEvidenceStore(conn), PostgresIncidentMemory(conn)

    app = create_app(open_store, *secrets)
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        apply_schema(conn)
        if path := os.environ.get("CULPRIT_EDGES_FILE"):
            for edge in load_edges(path):
                PostgresEvidenceStore(conn).add_edge(edge)
    waitress.serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
                   threads=4, max_request_body_size=MAX_BODY + 1, ident=None)


if __name__ == "__main__":
    main()
