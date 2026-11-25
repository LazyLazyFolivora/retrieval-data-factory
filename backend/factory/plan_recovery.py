"""Conservative recovery of repeated research actions without rewriting history."""

from __future__ import annotations

from dataclasses import dataclass

import networkx as nx

from .contracts import Action
from .store import canonical
from .validation import reference_ids


def remap_action(action: Action, mapping: dict[str, str]) -> Action:
    def visit(value):
        if isinstance(value, dict):
            return {key: mapping.get(item, item) if key == "from_step" else visit(item) for key, item in value.items()}
        if isinstance(value, list):
            return [visit(item) for item in value]
        return value

    args = visit(action.semantic_args)
    if action.capability_id == "context.read" and isinstance(args.get("step_id"), str):
        args["step_id"] = mapping.get(args["step_id"], args["step_id"])
    condition = action.condition
    if condition:
        condition = condition.model_copy(update={"from_step": mapping.get(condition.from_step, condition.from_step)})
    return action.model_copy(
        update={
            "step_id": mapping.get(action.step_id, action.step_id),
            "semantic_args": args,
            "depends_on": sorted({mapping.get(dep, dep) for dep in action.depends_on}),
            "condition": condition,
        }
    )


def action_signature(action: Action) -> str:
    return canonical(action.model_dump(include={"capability_id", "source_id", "semantic_args", "condition"}))


@dataclass
class RecoveredPlan:
    actions: list[Action]
    reused: dict[str, str]
    renamed: dict[str, str]


def recover_plan(actions: list[Action], history: list[dict], iteration: int) -> RecoveredPlan:
    """Reuse stable successful/empty calls; ambiguous old/new references fail closed."""
    if len({a.step_id for a in actions}) != len(actions):
        raise ValueError("Repeated IDs within the proposed plan are ambiguous")
    proposed = {a.step_id: a for a in actions}
    graph = nx.DiGraph()
    graph.add_nodes_from(proposed)
    for action in actions:
        dependencies = reference_ids(action.semantic_args) | set(action.depends_on)
        if action.condition:
            dependencies.add(action.condition.from_step)
        if action.capability_id == "context.read":
            dependencies.add(action.semantic_args.get("step_id"))
        graph.add_edges_from((dep, action.step_id) for dep in dependencies if dep in proposed)
    if not nx.is_directed_acyclic_graph(graph):
        raise ValueError("Proposed plan is cyclic")
    actions = [proposed[sid] for sid in nx.topological_sort(graph)]
    known = {s["local_id"]: s for s in history}
    mapping, reused, renamed = {}, {}, {}
    taken = set(known) | {a.step_id for a in actions}
    pending = []
    for original in actions:
        action = remap_action(original, mapping)
        previous = known.get(original.step_id)
        referenced = any(
            original.step_id
            in (
                reference_ids(other.semantic_args)
                | set(other.depends_on)
                | ({other.condition.from_step} if other.condition else set())
                | ({other.semantic_args.get("step_id")} if other.capability_id == "context.read" else set())
            )
            for other in actions
        )
        # A context search sees all observations available at execution time.
        # The same query after new steps is a different read of session state.
        dynamic = action.capability_id == "context.search"
        if (
            previous
            and referenced
            and (
                dynamic
                or previous["status"] not in {"succeeded", "empty"}
                or not previous.get("action")
                or action_signature(Action.model_validate(previous["action"])) != action_signature(action)
            )
        ):
            raise ValueError(
                f"{original.step_id}: changed action conflicts with an existing ID and referenced old/new result is ambiguous"
            )
        match = next(
            (
                s
                for s in history
                if s["status"] in {"succeeded", "empty"}
                and not dynamic
                and s.get("action")
                and action_signature(Action.model_validate(s["action"])) == action_signature(action)
            ),
            None,
        )
        if match:
            mapping[original.step_id] = match["local_id"]
            reused[original.step_id] = match["local_id"]
            continue
        if original.step_id in known:
            if referenced:
                raise ValueError(
                    f"{original.step_id}: changed action conflicts with an existing ID and referenced old/new result is ambiguous"
                )
            suffix = 0
            while True:
                name = f"{original.step_id[:42]}_r{iteration}_{suffix}"
                if name not in taken:
                    break
                suffix += 1
            taken.add(name)
            mapping[original.step_id] = name
            renamed[original.step_id] = name
        pending.append(original)
    return RecoveredPlan([remap_action(a, mapping) for a in pending], reused, renamed)
