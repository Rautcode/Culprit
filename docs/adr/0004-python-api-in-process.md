# ADR 0004 — The API is Python, in the correlation engine

**Status:** accepted, 2026-12-30

## Context

docs/03 plans a separate Go ingestion API, a Go timeline service and an event
bus. The pipeline, the payload adapters and the Postgres store are Python and
already tested. Nothing receives a webhook yet, and one small server has to run
all of it (ADR 0003).

## Decision

One Python process, `correlation_engine/api.py`: a plain WSGI app served by
waitress, using the existing adapters, store and pipeline directly.

- **Verdicts are computed on read, not stored.** Late evidence changes the
  answer and retried webhooks don't. No queue, no worker, no incidents table.
- **Webhooks are authenticated by what the sender supports:** GitHub's HMAC
  signature; a bearer token for Alertmanager, which can't sign.
- **Reads need a separate token**, held by the web server and never sent to the
  browser. Only `/v1/webhooks/` should be exposed to the internet.
- **One organization:** paths leave out docs/06's `/orgs/{org_id}`. The tables
  keep `org_id`.

## Consequences

- The web UI has no login, so anyone who can open the site sees live incidents.
  Don't connect private systems before login exists.
- Each read recomputes seven days of evidence. Store verdicts when that is slow,
  or when people can comment on or resolve an incident.
- Alerts are never closed: `resolved` notifications are still ignored.
- An alert's stored id now includes its start time. Before, the same alert
  firing again was dropped as a duplicate forever.

## Alternatives considered

- **Go ingestion API:** a second language, image and process to pass JSON to
  Python. Worth it if webhook volume ever outgrows one process.
- **FastAPI:** good, but five routes don't need it, and it adds dependencies to
  the part that faces the internet.
