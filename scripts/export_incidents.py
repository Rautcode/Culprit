"""Export real pipeline output for the Web UI (build step 8).

Runs every harness scenario through the actual deterministic pipeline —
leave-one-out incident memory, so RAG precedent evidence is populated the
honest way — and writes apps/web/lib/incidents.json in the live API's
response shape (correlation_engine/incidents.py). The UI shows these under
"Simulated", apart from live incidents.

No LLM narrative is exported: no scripted model output masquerades as AI in
a demo. The UI renders what the deterministic layers actually produced —
ranked candidates, confidence breakdowns, cited evidence, precedents.

Usage:  python scripts/export_incidents.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "correlation-engine"))

from correlation_engine.harness.scenarios import ALL_SCENARIOS  # noqa: E402
from correlation_engine.incidents import incident_json  # noqa: E402
from correlation_engine.memory import IncidentMemory  # noqa: E402
from correlation_engine.pipeline import run_scenario  # noqa: E402


def export() -> dict:
    incidents = []
    for scenario in ALL_SCENARIOS:
        memory = IncidentMemory()
        for other in ALL_SCENARIOS:
            if other.id != scenario.id:
                memory.learn_from_scenario(other)
        result = run_scenario(scenario, memory)

        # The remediation is derived by the pipeline, never read from the
        # scenario's answer key.
        incidents.append(incident_json(scenario.id, scenario.evidence, result, extra={
            "difficulty": scenario.difficulty.value,
            "description": scenario.description,
        }))
    return {"incidents": incidents}


if __name__ == "__main__":
    out = ROOT / "apps" / "web" / "lib" / "incidents.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    # newline pinned so the CI drift check compares identical bytes on any OS
    out.write_text(json.dumps(export(), indent=2) + "\n", encoding="utf-8", newline="\n")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["incidents"]) == len(ALL_SCENARIOS)
    assert all(i["rca_candidates"] for i in data["incidents"])
    print(f"exported {len(data['incidents'])} incidents -> {out}")
