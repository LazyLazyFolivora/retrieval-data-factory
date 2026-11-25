"""Optional composition representation; structural checks are not semantic proof."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import networkx as nx
from pydantic import Field

from .contracts import Contract, SynthesisQuestion
from .synthesis import evidence_units, quote_matches


class EvidenceCitation(Contract):
    step_id: str
    quote: str = Field(min_length=10, max_length=600)


class EvidenceNode(Contract):
    node_id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
    kind: Literal["observation", "synthesis", "gap"]
    statement: str = Field(min_length=10, max_length=1000)
    scope: str = Field(min_length=3, max_length=500)
    premise_ids: list[str] = Field(default_factory=list, max_length=8)
    citations: list[EvidenceCitation] = Field(default_factory=list, max_length=4)


class RequirementSupport(Contract):
    requirement_id: str
    node_ids: list[str] = Field(min_length=1, max_length=8)


class EvidenceGraph(Contract):
    nodes: list[EvidenceNode] = Field(min_length=1, max_length=16)
    requirement_support: list[RequirementSupport] = Field(min_length=1, max_length=12)


class EvidenceComposition(Contract):
    evidence_graph: EvidenceGraph
    draft: SynthesisQuestion


def synthesis_instructions(mode: str) -> str:
    directory = Path(__file__).parent / "prompts"
    base = (directory / "synthesize.md").read_text(encoding="utf-8")
    if mode == "evidence_graph":
        base = base.replace("Output SynthesisQuestion JSON only.", "Output EvidenceComposition JSON only.")
        return base + "\n" + (directory / "evidence_graph.md").read_text(encoding="utf-8")
    if mode != "direct":
        raise ValueError(f"Unknown composition mode: {mode}")
    return base


def validate_evidence_graph(value: EvidenceComposition, visible_steps: list[dict]) -> dict:
    """Check provenance/structure only. Even a valid graph may contain false inferences."""
    evidence = {step["local_id"]: evidence_units(step) for step in visible_steps}
    nodes = {node.node_id: node for node in value.evidence_graph.nodes}
    errors = []
    if len(nodes) != len(value.evidence_graph.nodes):
        errors.append("Duplicate node IDs")
    graph = nx.DiGraph()
    graph.add_nodes_from(nodes)
    for node in nodes.values():
        if len(set(node.premise_ids)) != len(node.premise_ids):
            errors.append(f"{node.node_id}: duplicate premise IDs")
        if node.kind == "observation" and (node.premise_ids or not node.citations):
            errors.append(f"{node.node_id}: observations need citations and no premises")
        if node.kind == "synthesis" and len(set(node.premise_ids)) < 2:
            errors.append(f"{node.node_id}: synthesis needs at least two distinct premises")
        for parent in node.premise_ids:
            if parent not in nodes:
                errors.append(f"{node.node_id}: unknown premise {parent}")
            else:
                graph.add_edge(parent, node.node_id)
        for citation in node.citations:
            units = evidence.get(citation.step_id, [])
            if not units:
                errors.append(f"{node.node_id}: citation is not visible content-bearing evidence: {citation.step_id}")
            elif not any(quote_matches(citation.quote, text) for unit in units for text in unit["texts"]):
                errors.append(f"{node.node_id}: quote not found in cited observation {citation.step_id}")
    acyclic = nx.is_directed_acyclic_graph(graph)
    if not acyclic:
        errors.append("Evidence dependencies contain a cycle")
    requirements = {req.requirement_id: req for req in value.draft.requirements}
    bindings = {binding.requirement_id: binding for binding in value.evidence_graph.requirement_support}
    if len(bindings) != len(value.evidence_graph.requirement_support):
        errors.append("Duplicate requirement support bindings")
    if set(requirements) != set(bindings):
        errors.append("Every draft requirement must have exactly one support binding; no extra bindings")
    used_nodes, used_steps = set(), set()
    for rid, binding in bindings.items():
        if not set(binding.node_ids) <= nodes.keys():
            errors.append(f"{rid}: unknown support node")
            continue
        if not acyclic or rid not in requirements:
            continue
        ancestors = set(binding.node_ids)
        for nid in binding.node_ids:
            ancestors.update(nx.ancestors(graph, nid))
        if any(nodes[nid].kind == "gap" for nid in ancestors):
            errors.append(f"{rid}: an unresolved gap cannot support the answer")
        supporting_steps = {c.step_id for nid in ancestors for c in nodes[nid].citations}
        if supporting_steps != set(requirements[rid].evidence_steps):
            errors.append(f"{rid}: graph evidence must match the requirement's selected steps exactly")
        used_nodes.update(ancestors)
        used_steps.update(supporting_steps)
    return {
        "structurally_valid": not errors,
        "semantic_status": "not_checked",
        "errors": errors,
        "node_count": len(nodes),
        "used_node_count": len(used_nodes),
        "gap_count": sum(node.kind == "gap" for node in nodes.values()),
        "used_evidence_steps": sorted(used_steps),
    }
