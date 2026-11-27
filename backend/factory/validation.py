from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

import networkx as nx

from .contracts import Action, QuestionDraft, TrajectoryAudit
from .sources.registry import resolve_refs


def reference_ids(value: Any) -> set[str]:
    if isinstance(value, dict):
        if "from_step" in value:
            return {str(value["from_step"])}
        return set().union(*(reference_ids(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(reference_ids(v) for v in value)) if value else set()
    return set()


def plan_graph(actions: list[Action]) -> nx.DiGraph:
    graph = nx.DiGraph()
    ids = [action.step_id for action in actions]
    if len(ids) != len(set(ids)):
        raise ValueError("Reference plan step IDs must be unique")
    known = set(ids)
    for action in actions:
        dependencies = set(action.depends_on) | reference_ids(action.semantic_args)
        if action.capability_id == "context.read" and isinstance(action.semantic_args.get("step_id"), str):
            dependencies.add(action.semantic_args["step_id"])
        if action.condition:
            dependencies.add(action.condition.from_step)
        if not dependencies <= known:
            raise ValueError("Plan references a missing step")
        graph.add_node(action.step_id)
        graph.add_edges_from((parent, action.step_id) for parent in dependencies)
    if not nx.is_directed_acyclic_graph(graph):
        raise ValueError("Plan must be acyclic")
    return graph


def private_locator_issues(draft: QuestionDraft) -> list[str]:
    public = (draft.question + " " + json.dumps(draft.public_context, ensure_ascii=False)).casefold()
    issues = []
    locator_keys = {"id", "ids", "pmid", "pmcid", "doi", "url", "entity_ref", "entity_id", "record_id"}

    def inspect(value: Any, key: str, step_id: str) -> None:
        if isinstance(value, dict):
            if "from_step" in value:
                return
            for name, item in value.items():
                inspect(item, name, step_id)
        elif isinstance(value, list):
            for item in value:
                inspect(item, key, step_id)
        elif isinstance(value, (str, int)):
            text = str(value)
            locators = (
                [text]
                if key in locator_keys or text.startswith("primekg:")
                else re.findall(r"\b(?:PMC\d+|ENSG\d+|NCT\d+|\d{7,9})\b|10\.\d{4,9}/\S+", text)
            )
            for locator in locators:
                date_values = {
                    part
                    for match in re.finditer(r"\b(\d{8})(?::(\d{8}))?\[(?:dp|pdat|Date - Publication)\]", text, re.I)
                    for part in match.groups()
                    if part
                }
                if key not in locator_keys and locator in date_values and locator[:4] in public:
                    try:
                        datetime.strptime(locator, "%Y%m%d")
                        continue
                    except ValueError:
                        pass
                if locator.casefold() not in public:
                    issues.append(
                        f"{step_id}: private literal locator {locator}; discover it with a public query and use from_step/path"
                    )

    for action in draft.reference_plan:
        if not action.capability_id.startswith("context."):
            inspect(action.semantic_args, "", action.step_id)
        if action.condition:
            field = action.condition.path[-1] if action.condition.path else ""
            inspect(action.condition.value, str(field), action.step_id + ".condition")
    return issues


def execution_check(actions: list[Action], steps: list[dict]) -> dict[str, Any]:
    graph = plan_graph(actions)
    by_id = {s["local_id"]: s for s in steps}
    results, issues = {}, []
    for step_id in nx.topological_sort(graph):
        step = by_id.get(step_id)
        if not step:
            issues.append(step_id + ": no actual execution")
            continue
        if step["status"] not in {"succeeded", "empty", "skipped"}:
            issues.append(step_id + ": " + step["status"])
        if step["status"] == "skipped":
            continue
        missing_material = set(step.get("material_dependencies", [])) - set(results)
        if missing_material:
            issues.append(step_id + ": material producer is not present: " + ",".join(sorted(missing_material)))
        try:
            resolved = resolve_refs(step["args_template"], results)
            if resolved != step.get("args_resolved"):
                issues.append(step_id + ": recorded parameters do not match visible references")
        except Exception as exc:
            issues.append(step_id + ": " + str(exc))
        if step["status"] != "skipped":
            results[step_id] = step["observation"]
    return {
        "passed": not issues,
        "issues": issues,
        "dependencies": [{"from": a, "to": b, "kind": "parameter_or_declared"} for a, b in graph.edges],
    }


def assess(draft: QuestionDraft, steps: list[dict], audit: TrajectoryAudit) -> dict[str, Any]:
    actions = draft.reference_plan
    graph = plan_graph(actions)
    actual = {s["local_id"]: s for s in steps}
    requirement_ids = {r.requirement_id for r in draft.requirements}
    rows = {r.requirement_id: r for r in audit.grounding}
    declared = set(actual)
    support: dict[str, list[set[str]]] = {}
    matrix_valid = (
        len(rows) == len(audit.grounding)
        and set(rows) == requirement_ids
        and len(requirement_ids) == len(draft.requirements)
    )
    execution_graph = nx.DiGraph()
    execution_graph.add_nodes_from(graph.nodes)
    for action in actions:
        deps = reference_ids(action.semantic_args)
        if action.condition:
            deps.add(action.condition.from_step)
        if action.capability_id == "context.read" and isinstance(action.semantic_args.get("step_id"), str):
            deps.add(action.semantic_args["step_id"])
        deps.update(actual.get(action.step_id, {}).get("material_dependencies", []))
        if not deps <= set(graph.nodes):
            matrix_valid = False
        execution_graph.add_edges_from((parent, action.step_id) for parent in deps if parent in graph)
    for requirement_id in requirement_ids:
        row = rows.get(requirement_id)
        valid_sets = []
        if row and row.supported:
            for candidate in row.support_sets:
                chosen = set(candidate)
                if chosen and chosen <= declared and all(actual[i]["status"] == "succeeded" for i in chosen):
                    valid_sets.append(chosen)
                else:
                    matrix_valid = False
        support[requirement_id] = valid_sets

    def sufficient(retained: set[str]) -> bool:
        return bool(requirement_ids) and all(any(s <= retained for s in support[r]) for r in requirement_ids)

    retained = set(graph.nodes)
    removed = []
    # Check remaining observations separately from parameter execution. Do not
    # erase descendants' observations to manufacture evidence necessity.
    changed = True
    while changed:
        changed = False
        for step_id in reversed(list(nx.topological_sort(graph))):
            if step_id not in retained:
                continue
            remaining = retained - {step_id}
            dependencies_ok = all(
                parent in remaining for child in remaining for parent in execution_graph.predecessors(child)
            )
            if dependencies_ok and sufficient(remaining):
                retained.remove(step_id)
                removed.append(step_id)
                changed = True
    deletions = []
    for step_id in nx.topological_sort(graph):
        if step_id not in retained:
            continue
        remaining = retained - {step_id}
        missing = [r for r in requirement_ids if not any(s <= remaining for s in support[r])]
        blocked = [child for child in execution_graph.successors(step_id) if child in remaining]
        deletions.append(
            {
                "step_id": step_id,
                "evidence_necessary": bool(missing),
                "execution_necessary": bool(blocked),
                "missing_requirements": missing,
                "blocked_steps": blocked,
                "method": "semantic_support_matrix_and_explicit_parameter_dependencies",
                "observation_deletion_keeps_other_observations": True,
            }
        )
    action_map = {a.step_id: a for a in actions}
    selected_actions = [
        action_map[sid].model_copy(update={"depends_on": sorted(set(action_map[sid].depends_on) & retained)})
        for sid in nx.topological_sort(graph)
        if sid in retained
    ]
    selected_steps = [actual[a.step_id] for a in selected_actions if a.step_id in actual]
    execution = (
        execution_check(selected_actions, selected_steps)
        if selected_actions
        else {"passed": False, "issues": ["No sufficient retained plan"], "dependencies": []}
    )
    meaningful = [
        a for a in selected_actions if not a.capability_id.startswith("context.") and a.capability_id != "graph.resolve"
    ]
    evidence_count = sum(
        row["evidence_necessary"]
        for row in deletions
        if not actual.get(row["step_id"], {}).get("capability_id", "").startswith("context.")
    )
    grounded = matrix_valid and audit.task_clear and audit.sufficient and sufficient(retained)
    locator_issues = private_locator_issues(draft)
    parameters_public = audit.parameters_public and not locator_issues
    executable = execution["passed"] and parameters_public
    all_necessary = bool(deletions) and all(d["evidence_necessary"] or d["execution_necessary"] for d in deletions)
    core = grounded and executable and len(meaningful) >= 2 and all_necessary
    return {
        "planning_eligible": core,
        "sufficiency": grounded,
        "parameter_visibility": parameters_public,
        "locator_issues": locator_issues,
        "execution": execution,
        "necessity": deletions,
        "pruned_steps": removed,
        "retained_step_ids": [a.step_id for a in selected_actions],
        "retained_execution_ids": [s["id"] for s in selected_steps],
        "normalized_plan": [a.model_dump() for a in selected_actions],
        "meaningful_actions": len(meaningful),
        "evidence_compositional": evidence_count >= 2,
        "evidence_necessary_actions": evidence_count,
        "verification_level": "semantic_checked",
        "support_matrix_valid": matrix_valid,
        "audit": audit.model_dump(),
        "optimality": "deletion_minimal" if core else "reference",
        "limitations": [
            "Semantic support is model-judged, not formal proof.",
            "Deletion minimality is relative to observed support and the retained argument templates.",
            "Untested sources, queries and answers are not ruled out.",
        ],
    }
