"""Bounded, source-preserving handoff from research to question composition."""

from __future__ import annotations

from .store import canonical
from .synthesis import evidence_units


def synthesis_packet(scope: str, findings: list[dict], steps: list[dict], max_evidence_bytes: int) -> dict:
    latest = {step["local_id"]: step for step in steps}
    queues = [list(dict.fromkeys(finding["evidence_step_ids"])) for finding in findings]
    ordered = list(
        dict.fromkeys(
            sid
            for index in range(max(map(len, queues), default=0))
            for queue in queues
            for sid in queue[index : index + 1]
        )
    )
    evidence, omitted, unavailable = [], [], []
    used = 0
    for sid in ordered:
        step = latest.get(sid)
        if step is None or not evidence_units(step):
            unavailable.append(sid)
            continue
        entry = {
            "step_id": sid,
            "source_id": step["source_id"],
            "capability_id": step["capability_id"],
            "observation": step["observation"],
            "view_limited": step.get("view_limited", False),
        }
        size = len(canonical(entry).encode("utf-8"))
        if used + size > max_evidence_bytes:
            omitted.append(sid)
            continue
        evidence.append(entry)
        used += size
    visible = {entry["step_id"] for entry in evidence}
    # Labels aid navigation; free-form summaries and speculative agenda goals are
    # deliberately not forwarded. The exact original observations supply facts.
    return {
        "research_scope": scope,
        "explored_aspects": [
            {
                "aspect_id": finding["aspect_id"],
                "label": finding["label"],
                "visible_evidence_steps": [sid for sid in queue if sid in visible],
                "omitted_step_count": sum(sid not in visible for sid in queue),
            }
            for finding, queue in zip(findings, queues, strict=True)
        ],
        "actual_aspect_evidence": evidence,
        "coverage": {
            "cited_step_count": len(ordered),
            "visible_step_count": len(evidence),
            "omitted_step_ids": omitted,
            "unavailable_step_ids": unavailable,
            "evidence_bytes": used,
            "max_evidence_bytes": max_evidence_bytes,
        },
        "instruction": "Only actual_aspect_evidence supplies findings. Research scope and aspect labels are investigation directions, not established relationships. Select evidence_steps only from the visible step_id values. Omitted or unavailable steps cannot support this question. Preserve study-specific conditions and uncertainty. If only a simpler question is supported, return that honestly; do not invent a third information aspect or an unobserved link. The existing integration check alone decides whether the result meets the comprehensive target.",
    }
