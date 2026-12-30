"""Send the running API a bad deploy and the alert it caused, as GitHub and
Alertmanager would, and check that it names the deploy.

    docker compose up -d --build postgres api
    python scripts/api_smoke.py

The defaults are docker-compose.yml's local secrets; set API_URL,
GITHUB_WEBHOOK_SECRET, ALERTMANAGER_TOKEN and API_TOKEN for another server.
It writes a made-up incident, so don't point it at one people rely on.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

URL = os.environ.get("API_URL", "http://localhost:8000")
SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "local-github-secret")
ALERTS = os.environ.get("ALERTMANAGER_TOKEN", "local-alert-token")
READ = os.environ.get("API_TOKEN", "local-api-token-1")


def call(path, payload=None, **headers):
    body = json.dumps(payload).encode() if payload is not None else None
    if path.endswith("/github"):
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    with urllib.request.urlopen(urllib.request.Request(URL + path, body, headers), timeout=10) as response:
        return json.load(response)


for attempt in range(30):
    try:
        call("/healthz")
        break
    except OSError:
        if attempt == 29:
            raise
        time.sleep(1)

now = datetime.now(timezone.utc)
run = int(now.timestamp())
for minutes, number, summary in ((25, 1, "bump logging library"), (4, 2, "reduce db connection pool size 50 -> 10")):
    call("/v1/webhooks/github", {
        "deployment": {"id": run * 10 + number, "sha": f"{run + number:x}", "description": summary,
                       "creator": {"login": "smoke-test"}, "created_at": (now - timedelta(minutes=minutes)).isoformat()},
        "repository": {"name": "checkout-service"},
    }, **{"X-GitHub-Event": "deployment"})
call("/v1/webhooks/alertmanager", {"alerts": [{
    "status": "firing", "fingerprint": f"smoke{run}", "startsAt": now.isoformat(),
    "labels": {"service": "checkout-service", "severity": "high"},
    "annotations": {"summary": "DB connection pool exhausted"},
}]}, Authorization=f"Bearer {ALERTS}")

incident = next(i for i in call("/v1/incidents", Authorization=f"Bearer {READ}")["incidents"]
                if any(a["id"].startswith(f"am-smoke{run}-") for a in i["alerts"]))
top = incident["rca_candidates"][0]
assert top["deploy_id"] == f"gh-{run * 10 + 2}", f"blamed {top['deploy_id']}"
print(f"{incident['title']!r} -> {top['summary']!r} ({top['confidence']:.0%}), fix: {incident['proposed_remediation']}")
