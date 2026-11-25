"""Compile selected discoveries into their recorded executable retrieval paths."""

from __future__ import annotations

from typing import Any

import networkx as nx

from .contracts import Action, EvidenceQuestion, QuestionDraft
from .synthesis import evidence_units
from .validation import plan_graph, reference_ids

LOCATORS = {"id", "ids", "pmid", "pmcid", "doi", "url", "entity_ref", "entity_id", "record_id"}


def compile_evidence_plan(question: EvidenceQuestion, history: list[dict]) -> QuestionDraft:
    """Reuse actual queries and bind literal locators to earlier observed returns.

    This preserves provenance, not semantic validity: public-question parameter
    checks and actual reference replay still run after compilation.
    """
    steps = list({s["local_id"]: s for s in history}.values())
    actions: dict[str, Action] = {}
    earlier: list[dict] = []

    def matching_path(value: Any, target: Any, path: list, allowed: set[str]) -> list | None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in allowed and isinstance(item, (str, int)) and str(item) == str(target):
                    return [*path, key]
                found = matching_path(item, target, [*path, key], allowed)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for index, item in enumerate(value):
                found = matching_path(item, target, [*path, index], allowed)
                if found is not None:
                    return found
        return None

    for step in steps:
        if step["status"] not in {"succeeded", "empty", "skipped"} or step["capability_id"].startswith("context."):
            continue
        action = Action.model_validate(step["action"])

        def bind(value: Any, key: str = "", source_id: str = step["source_id"]) -> Any:
            if isinstance(value, dict):
                return value if "from_step" in value else {k: bind(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [bind(v, key) for v in value]
            if isinstance(value, (str, int)) and (key in LOCATORS or str(value).startswith("primekg:")):
                for previous in earlier:
                    # Bare numeric IDs belong to their provider; cross-provider
                    # identity conversion is never inferred here.
                    allowed = LOCATORS | ({"hgnc_id"} if source_id == "hgnc" else set())
                    if previous["source_id"] != source_id:
                        allowed = set()
                        if source_id in {"pubmed", "pubtator", "europe_pmc"} and str(value).isdigit():
                            allowed = {"pmid"}
                        elif source_id in {"europe_pmc", "pubtator"} and str(value).upper().startswith("PMC"):
                            allowed = {"pmcid"}
                        elif key == "doi":
                            allowed = {"doi"}
                    path = matching_path(previous["observation"], value, [], allowed)
                    if path is not None:
                        return {"from_step": previous["local_id"], "path": path}
            return value

        args = bind(action.semantic_args)
        actions[action.step_id] = action.model_copy(
            update={"semantic_args": args, "depends_on": sorted(set(action.depends_on) | reference_ids(args))}
        )
        earlier.append(step)

    observed = {s["local_id"]: s for s in steps}
    selected = {sid for requirement in question.requirements for sid in requirement.evidence_steps}
    for sid in selected:
        if sid not in actions or not evidence_units(observed[sid]):
            raise ValueError(f"{sid}: selected evidence must be an actual content-bearing discovery")
    pending = list(selected)
    while pending:
        sid = pending.pop()
        if sid not in actions:
            raise ValueError(f"{sid}: selected evidence depends on an unavailable construction step")
        action = actions[sid]
        dependencies = set(action.depends_on) | reference_ids(action.semantic_args)
        if action.condition:
            dependencies.add(action.condition.from_step)
        for dep in dependencies - selected:
            selected.add(dep)
            pending.append(dep)
    chosen = [action for sid, action in actions.items() if sid in selected]
    graph = plan_graph(chosen)
    return QuestionDraft(
        **question.model_dump(exclude={"reference_plan", "alternative_plans"}),
        reference_plan=[actions[sid] for sid in nx.topological_sort(graph)],
    )
