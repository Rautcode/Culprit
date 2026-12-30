"""LLM Explanation Layer — build step 7 (SPEC_VERSION.md).

The LLM's role, per the frozen architecture: explain, calibrate, recommend —
never invent. Input is the deterministic pipeline's finished output (ranked
candidates with cited evidence); output is a prose explanation, a bounded
confidence calibration, and citations that MUST map to evidence objects the
deterministic layer actually produced.

Guardrails:
1. No candidates -> no model call at all (cost guardrail; the deterministic
   answer "no recent change detected" needs no explanation).
2. A failed call or malformed output -> the deterministic summary; the
   pipeline's answer is never lost because a model call failed.
3. The model's text is shown, and its calibration used, only if ALL hold:
   it picked a real candidate; every citation is a real evidence ref; at
   least one cites that candidate's own evidence; and every name and number
   in its prose appears in the evidence (unsupported_details). Otherwise the
   deterministic summary is shown instead, with the reason.
4. Calibration is clamped to [-1, 1] before entering compute_confidence, which
   itself caps the LLM's effect on the composite at +/-0.15 (frozen formula).

What this does NOT prove: that the reasoning is right. A wrong cause told in
plain words ("a disk failed"), or a real name used wrongly, passes. That is
why the ranking never depends on the model and the output is labelled.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace

from correlation_engine.pipeline import RCACandidate, RCAResult
from correlation_engine.ranking.confidence import ConfidenceBreakdown, compute_confidence

SYSTEM_PROMPT = """You are the explanation layer of an incident root-cause-analysis pipeline.
A deterministic rule engine and knowledge graph have already ranked candidate deploys
with cited evidence. Your job is to EXPLAIN that output to an on-call engineer:
why the top candidate is likely the cause, what the evidence shows, and how confident
to be. You must not invent evidence, candidates, or facts not present in the input.
Copy names, ids, times and numbers exactly as the input writes them, and do not calculate
new ones: an explanation containing any other name or number is discarded, as is one that
cites no evidence for the candidate it picks.

Respond with ONLY a JSON object, no other text:
{
  "explanation": "<2-5 sentences for an on-call engineer>",
  "top_candidate_id": "<the deploy id you judge most likely, from the given candidates>",
  "calibration": <float in [-1, 1]; your confidence adjustment relative to the deterministic score>,
  "citations": ["<evidence refs from the provided valid_refs list that support your explanation>"]
}"""


@dataclass(frozen=True)
class Explanation:
    narrative: str
    top_candidate_id: str
    calibration: float          # post-guardrail value that entered the formula
    citations: tuple[str, ...]  # validated only
    stripped_citations: tuple[str, ...] = ()
    grounded: bool = True       # False when any check failed; narrative is then the deterministic summary
    confidence: ConfidenceBreakdown | None = None  # recalibrated composite for the top candidate


def _evidence_refs(candidate: RCACandidate) -> set[str]:
    refs: set[str] = set()
    for key, value in candidate.evidence.items():
        refs.add(key)
        if key == "historical_pattern_match":
            refs.add(value["incident_id"])
        if key == "similar_past_incidents":
            refs.update(match["incident_id"] for match in value)
    return refs


def valid_refs(result: RCAResult) -> set[str]:
    """Everything the model is allowed to cite: rule names that fired,
    candidate deploy ids, timeline refs, and retrieved incident ids."""
    refs: set[str] = set()
    for candidate in result.candidates:
        refs.add(candidate.deploy_id)
        refs |= _evidence_refs(candidate)
    refs.update(event["ref"] for event in result.timeline)
    return refs


def build_prompt(result: RCAResult) -> str:
    payload = {
        "candidates": [
            {
                "deploy_id": c.deploy_id,
                "rule_hits": c.rule_hits,
                "evidence": c.evidence,
                "confidence": c.confidence.as_dict(),
            }
            for c in result.candidates
        ],
        "timeline": result.timeline,
        "valid_refs": sorted(valid_refs(result)),
    }
    return json.dumps(payload, default=str, ensure_ascii=False)


_TOKEN = re.compile(r"\w[\w.:%-]*")
# Prose that names something concrete: a digit, snake_case, camelCase,
# OOMKilled, a dotted name (values.yaml), or a hyphenated component name.
_CONCRETE = re.compile(
    r"\d|_|[a-z][A-Z]|[A-Z]{2,}[a-z]{2,}|\w{2,}\.\w{2,}"
    r"|-(?:service|svc|api|db|gateway|worker|cluster|server|cache|queue|proxy)$"
)
_NUMBER = re.compile(r"(\d+(?:\.(\d+))?)(%|[a-z]{0,3})")


def _tokens(text: str) -> list[str]:
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)            # 1,950 -> 1950
    text = re.sub(r"(?<=\d)[TZ](?=\d|\b)", " ", text)       # ISO timestamps
    return [t for t in (m.rstrip(".:-") for m in _TOKEN.findall(text)) if t]


def unsupported_details(narrative: str, result: RCAResult) -> tuple[str, ...]:
    """Names and numbers in the prose that the evidence doesn't contain.

    ponytail: lexical, so spelled-out numbers ("fifty") and two-word names
    ("billing service") slip through. Upgrade path is a second model judging
    each sentence, once there are real explanations to measure it on.
    """
    known = {t.lower() for t in _tokens(build_prompt(result))}
    # "deploy a3f21c" for deploy-a3f21c; bare digits stay out, or the pieces
    # of ids and dates would vouch for any small number.
    known |= {part for t in known for part in t.split("-") if not part.isdigit()}

    numbers = {float(t) for t in known if re.fullmatch(r"\d+(\.\d+)?", t)}
    numbers |= {float(t[3:]) for t in known if re.fullmatch(r"rev\d+", t)}
    numbers |= {float(n) for n in range(1, len(result.candidates) + 1)}  # ranks, counts
    numbers.add(float(len(result.timeline)))

    def supported(token: str) -> bool:
        low = token.lower()
        if low in known or any(k.startswith(low + ":") for k in known if ":" in low):  # 14:32 for 14:32:30
            return True
        match = _NUMBER.fullmatch(low)
        if not match:
            return False
        value, decimals, unit = float(match[1]), len(match[2] or ""), match[3]
        if unit == "%":
            allowed = numbers | {n * 100 for n in numbers if n <= 1}
        else:
            allowed = numbers | {n / 60 for n in numbers if n >= 60}  # seconds told as minutes
        return any(abs(value - n) <= 0.5 * 10**-decimals + 1e-9 for n in allowed)

    return tuple(dict.fromkeys(t for t in _tokens(narrative) if _CONCRETE.search(t) and not supported(t)))


def _fallback(result: RCAResult, reason: str) -> Explanation:
    top = result.top_candidate
    return Explanation(
        narrative=(
            f"Deterministic analysis ranks {top.deploy_id} first "
            f"(confidence {top.confidence.composite:.2f}; rules fired: {', '.join(top.rule_hits)}). "
            f"No LLM explanation shown: {reason}."
        ),
        top_candidate_id=top.deploy_id,
        calibration=0.0,
        citations=(),
        grounded=False,
        confidence=top.confidence,
    )


def explain(result: RCAResult, model) -> Explanation | None:
    if not result.candidates:
        return None  # nothing to explain; no model call

    # Broad catch is deliberate: the contract is that ANY model failure —
    # network, timeout, rate limit, auth, refusal — degrades to the
    # deterministic verdict rather than crashing the caller (the "the
    # deterministic answer stands alone" principle, docs/07).
    try:
        raw = model.complete(SYSTEM_PROMPT, build_prompt(result))
    except Exception as exc:  # noqa: BLE001 — see comment above
        return _fallback(result, f"model call failed ({type(exc).__name__})")
    try:
        parsed = json.loads(raw)
        narrative = str(parsed["explanation"])
        claimed_top = str(parsed["top_candidate_id"])
        calibration = float(parsed.get("calibration", 0.0))
        claimed_citations = [str(c) for c in parsed.get("citations", [])]
        if not math.isfinite(calibration):  # json accepts NaN, which clamps to the maximum boost
            raise ValueError("calibration is not a number")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return _fallback(result, f"unparseable model output ({type(exc).__name__})")

    refs = valid_refs(result)
    citations = tuple(c for c in claimed_citations if c in refs)
    stripped = tuple(c for c in claimed_citations if c not in refs)
    top = next((c for c in result.candidates if c.deploy_id == claimed_top), None)

    problems = []
    if not narrative.strip():
        problems.append("it was empty")
    if top is None:
        problems.append("it blamed a change that is not a candidate")
    elif not _evidence_refs(top) & set(citations):
        problems.append(f"it cited no evidence for {top.deploy_id}")
    if stripped:
        problems.append("it cited evidence that does not exist")
    if unsupported := unsupported_details(narrative, result):
        problems.append(f"it stated details not in the evidence ({', '.join(unsupported)})")
    if problems:
        return replace(
            _fallback(result, "; ".join(problems)), citations=citations, stripped_citations=stripped,
        )

    calibration = max(-1.0, min(1.0, calibration))
    confidence = compute_confidence(
        rule_score=top.confidence.rule_score,
        rag_score=top.confidence.rag_score,
        llm_calibration=calibration,
    )
    return Explanation(
        narrative=narrative,
        top_candidate_id=claimed_top,
        calibration=calibration,
        citations=citations,
        confidence=confidence,
    )
