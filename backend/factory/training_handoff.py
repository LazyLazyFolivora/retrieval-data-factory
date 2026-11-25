"""Explicit training qualifications; construction facts never become model inputs."""

from .store import canonical, digest


def assess_handoff(blueprint: dict, validation: dict, question: str = "", public_context: dict | None = None) -> dict:
    unknowns = blueprint.get("retrieval_unknowns", [])
    audit = validation["audit"]
    checks = audit.get("unknown_checks", [])
    expected = {u["requirement_id"] for u in unknowns}
    declared = {row["requirement_id"] for row in audit["grounding"]}
    seen = [row["requirement_id"] for row in checks]
    # A joint synthesis need can be covered by the individual retrieval unknowns;
    # it need not be duplicated as another independent lookup.
    covered_steps = {sid for u in unknowns for sid in u.get("evidence_steps", [])}
    remaining = [row for row in audit["grounding"] if row["requirement_id"] not in expected]
    joint_ids = {row["requirement_id"] for row in validation.get("integration", {}).get("joint_requirements", [])}
    joint_covered = all(row["requirement_id"] in joint_ids and any(len(group) >= 2 and set(group) <= covered_steps for group in row.get("support_sets", [])) for row in remaining)
    assessed = bool(expected and expected <= declared and joint_covered and set(seen) == expected and len(seen) == len(set(seen)))
    issues = []
    if not assessed:
        issues.append("Retrieval unknowns or their explicit assessment are incomplete")
    if audit.get("integration_coherent") is None or not audit.get("integration_explanation", "").strip():
        assessed = False
        issues.append("Joint reasoning was not assessed")
    elif not audit["integration_coherent"]:
        issues.append("Joint reasoning was assessed as incoherent")
    if assessed:
        for check in checks:
            if not check.get("requested_by_question"):
                issues.append(check["requirement_id"] + ": not requested by the public question")
            if check.get("answer_given_in_question"):
                quote = check.get("public_answer_quote", "").strip()
                if not quote or quote not in question + "\n" + canonical(public_context or {}):
                    assessed = False
                    issues.append(check["requirement_id"] + ": alleged public answer has no matching public quote")
                else:
                    issues.append(check["requirement_id"] + ": answer already given in public question: " + quote)
            if not check["covered"]:
                issues.append(check["requirement_id"] + ": requested information is not fully covered")
    return {
        "version": "2",
        "status": "assessed" if assessed else "not_assessed",
        "eligible": assessed and not issues,
        "issues": issues,
        "unknown_checks": checks,
    }


def qualifications(sample: dict) -> dict:
    validation = sample["validation"]
    handoff = validation.get("handoff", {})
    planner = bool(
        validation.get("planning_eligible")
        and validation.get("integration", {}).get("eligible")
        and handoff.get("eligible")
    )
    issues = list(handoff.get("issues", ["No research-to-question handoff assessment"]))
    if not validation.get("planning_eligible"):
        issues.append("Reference trajectory has not passed the existing planning checks")
    if not validation.get("integration", {}).get("eligible"):
        issues.extend(validation.get("integration", {}).get("issues") or ["Complementary multi-source reasoning has not been established"])
    return {
        "version": "1",
        "planner_supervision": planner,
        "answer_supervision": bool(sample.get("answer_supervision_eligible") and validation.get("sufficiency")),
        "status": "planner_candidate"
        if planner
        else "needs_revision"
        if handoff.get("status") == "assessed"
        else "not_assessed",
        "issues": list(dict.fromkeys(issues)),
        "scope": "Evidence-backed reference supervision; no global optimality claim",
    }


def trajectory_lineage(history: list[dict], selected: list[dict], reference_plan: list[dict]) -> dict:
    original = {s["local_id"]: s for s in history}
    return {
        "version": "1",
        "origin": "compiled_from_actual_research_and_replayed",
        "construction_step_ids": list(original),
        "selected_step_ids": [s["local_id"] for s in selected],
        "omitted_construction_step_ids": sorted(set(original) - {s["local_id"] for s in selected}),
        "bindings": [
            {
                "step_id": a["step_id"],
                "construction_execution_id": original.get(a["step_id"], {}).get("id"),
                "original_action": original.get(a["step_id"], {}).get("action"),
                "replayed_action": a,
            }
            for a in reference_plan
        ],
        "note": "Unselected research is not a training target. Bound identifiers are validated by actual replay.",
    }


def route_fingerprint(plan: list[dict]) -> str:
    """Group exact routes even if step labels and free-text rationales differ."""
    names = {a["step_id"]: str(i) for i, a in enumerate(plan)}

    def normalize(value):
        if isinstance(value, dict):
            return {
                k: names.get(v, v) if k == "from_step" and isinstance(v, str) else normalize(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [normalize(v) for v in value]
        return value

    def arguments(action):
        args = normalize(action["semantic_args"])
        if action["capability_id"] == "context.read" and isinstance(args.get("step_id"), str):
            args["step_id"] = names.get(args["step_id"], args["step_id"])
        return args

    return digest(
        [
            {
                "capability_id": a["capability_id"],
                "source_id": a.get("source_id"),
                "semantic_args": arguments(a),
                "condition": normalize(a.get("condition")),
                "depends_on": sorted(names.get(d, d) for d in a.get("depends_on", [])),
            }
            for a in plan
        ]
    )


def task_variant_key(sample: dict) -> str:
    """Only merge the same recorded obligations and route, not every use of a paper."""
    requirements = sample.get("requirements", [])
    if not requirements:
        return sample["sample_id"]
    return digest({"evidence_group": sample.get("task_group_id"), "route": route_fingerprint(sample["reference_plan"]),
                   "requirements": sorted(" ".join(r["description"].casefold().split()) for r in requirements),
                   "public_context": sample.get("public_context", {})})
