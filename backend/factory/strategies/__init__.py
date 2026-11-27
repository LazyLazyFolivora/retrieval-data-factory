"""Shared information-need planning, with strategies independent of source providers."""

from __future__ import annotations

from dataclasses import asdict, dataclass

import networkx as nx
from pydantic import Field, model_validator

from ..contracts import (
    Contract,
    Decision,
    Requirement,
    ResearchAspect,
    ResearchBrief,
    StrategyName,
    SynthesisQuestion,
    TrajectoryAudit,
)
from ..orchestration import LinkedGrounding
from ..synthesis import evidence_units, material_identities


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    label: str
    purpose: str
    structure: str
    graph_operations: tuple[str, ...] = ()
    version: str = "4"


STRATEGIES = {
    spec.strategy_id: spec
    for spec in [
        StrategySpec(
            "relation_discovery",
            "关联发现与证据解释",
            "Discover a meaningful relation between biomedical entities, then establish its evidence and limits.",
            "Use graph neighbors, relations or common neighbors to discover candidate relations. Select a relation from actual results; investigate complementary original evidence about it and its conditions. Preserve what the graph uniquely contributes; do not merely repeat a paper.",
            ("graph.neighbors", "graph.relations", "graph.common_neighbors"),
        ),
        StrategySpec(
            "bridge_investigation",
            "多跳连接",
            "Investigate connections between two endpoints via observed intermediate entities.",
            "Discover paths or shared intermediate nodes. Follow the important edges with actual evidence, then combine the witnesses under their stated conditions. A graph path is a recorded connection, not proof of causation.",
            ("graph.paths", "graph.common_neighbors"),
        ),
        StrategySpec(
            "comparative_investigation",
            "多实体比较与条件筛选",
            "Compare or filter related entities against a common research objective.",
            "Discover a candidate set, investigate complementary properties of at least two entities, then compare on shared explicit criteria. Branches can run independently. Do not concatenate unrelated entity summaries or demand a nonexistent head-to-head trial.",
        ),
        StrategySpec(
            "evidence_applicability",
            "研究证据与适用边界",
            "Investigate how findings apply under specific populations, conditions, dates or limitations.",
            "Begin with an observed finding; investigate details and boundaries using suitable primary materials or structured records. Regulatory documents only when the question is regulatory. Identity lookup only when ambiguous. Do not equate trial exclusions with approval restrictions.",
        ),
    ]
}


def catalog(sources: list[dict]) -> list[dict]:
    capabilities = {c["capability_id"] for source in sources for c in source.get("capabilities", [])}
    return [
        {**asdict(s), "available": not s.graph_operations or bool(set(s.graph_operations) & capabilities)}
        for s in STRATEGIES.values()
    ]


class InformationNeed(ResearchAspect):
    entities: list[str] = Field(default_factory=list, max_length=12)
    depends_on: list[str] = Field(default_factory=list, max_length=6)
    candidate_capabilities: list[str] = Field(default_factory=list, max_length=8)
    candidate_sources: list[str] = Field(default_factory=list, max_length=8)
    evidence_role: str = Field(default="", max_length=1000)


class InvestigationBrief(ResearchBrief):
    strategy_id: StrategyName
    strategy_reason: str = Field(min_length=10, max_length=1000)
    aspects: list[InformationNeed] = Field(min_length=2, max_length=6)

    @model_validator(mode="after")
    def valid_graph(self):
        ids = {a.aspect_id for a in self.aspects}
        graph = nx.DiGraph()
        graph.add_nodes_from(ids)
        for need in self.aspects:
            if not set(need.depends_on) <= ids:
                raise ValueError("Information dependency refers to an unknown need")
            graph.add_edges_from((dep, need.aspect_id) for dep in need.depends_on)
        if not nx.is_directed_acyclic_graph(graph):
            raise ValueError("Information needs must form an acyclic graph")
        return self


class InvestigationDecision(Decision):
    additional_needs: list[InformationNeed] = Field(default_factory=list, max_length=2)


class RetrievalUnknown(Contract):
    requirement_id: str
    missing_information: str = Field(min_length=5, max_length=1000)
    evidence_role: str = Field(min_length=5, max_length=1000)
    evidence_steps: list[str] = Field(min_length=1, max_length=20)


class Blueprint(Contract):
    objective: str = Field(min_length=10, max_length=1500)
    combination: str = Field(min_length=10, max_length=1500)
    public_starting_information: str = Field(min_length=3, max_length=1500)
    retrieval_unknowns: list[RetrievalUnknown] = Field(default_factory=list, max_length=12)
    unresolved_gaps: list[str] = Field(default_factory=list, max_length=12)


class StrategyRequirement(Requirement):
    aspect_ids: list[str] = Field(min_length=1, max_length=6)


class StrategyQuestion(SynthesisQuestion):
    blueprint: Blueprint
    aspects: list[ResearchAspect] = Field(min_length=2, max_length=6)
    requirements: list[StrategyRequirement] = Field(min_length=2, max_length=12)

    @model_validator(mode="after")
    def mapped_needs(self):
        ids = {a.aspect_id for a in self.aspects}
        if len(ids) != len(self.aspects) or any(not set(r.aspect_ids) <= ids for r in self.requirements):
            raise ValueError("Every requirement must refer to a distinct declared information need")
        requirements = {r.requirement_id: r for r in self.requirements}
        unknowns = self.blueprint.retrieval_unknowns
        if len({u.requirement_id for u in unknowns}) != len(unknowns):
            raise ValueError("Retrieval unknowns must have unique requirement IDs")
        for unknown in unknowns:
            if unknown.requirement_id not in requirements or not set(unknown.evidence_steps) <= set(requirements[unknown.requirement_id].evidence_steps):
                raise ValueError("Retrieval unknown must map to a declared requirement and its actual evidence steps")
        return self


class UnknownCheck(Contract):
    requirement_id: str
    requested_by_question: bool = Field(description="Does the PUBLIC question ask the solver to establish this information? Ignore whether tool results contain it.")
    answer_given_in_question: bool = Field(description="Does the PUBLIC question or public_context already STATE the answer to this requirement? Tool observations and private blueprint are NOT public premises.")
    public_answer_quote: str = Field(default="", max_length=1000, description="If answer_given_in_question is true, quote the exact answer-bearing words from question/public_context, never from evidence. Otherwise empty.")
    covered: bool = Field(description="Do the actual TOOL observations cover the requested information? This is separate from what the question already states.")
    explanation: str = Field(min_length=5, max_length=1200)


class StrategyAudit(TrajectoryAudit):
    grounding: list[LinkedGrounding]
    strategy_fit: bool
    strategy_explanation: str = Field(min_length=10, max_length=2000)
    integration_coherent: bool | None = None
    integration_explanation: str = ""
    unknown_checks: list[UnknownCheck] = Field(default_factory=list, max_length=12)


def next_need(brief: dict, findings: list[dict]) -> int:
    completed = {f["aspect_id"] for f in findings}
    for index, need in enumerate(brief["aspects"]):
        if need["aspect_id"] not in completed and set(need.get("depends_on", [])) <= completed:
            return index
    return len(brief["aspects"])


def extend_brief(brief: dict, needs: list[InformationNeed]) -> dict:
    return InvestigationBrief.model_validate(
        {**brief, "aspects": [*brief["aspects"], *[n.model_dump() for n in needs]]}
    ).model_dump()


def source_evidence_inventory(steps: list[dict], findings: list[dict]) -> dict:
    """Expose observed coverage without treating agent summaries as evidence."""
    identities = material_identities(steps)
    entries = []
    for step in steps:
        units = evidence_units(step, identities)
        if not units:
            continue
        entries.append({
            "step_id": step["local_id"],
            "source_id": step["source_id"],
            "capability_id": step["capability_id"],
            "material_count": len({u["id"] for u in units}),
            "aspect_ids": [f["aspect_id"] for f in findings if step["local_id"] in f.get("evidence_step_ids", [])],
        })
    return {
        "contributing_sources": sorted({e["source_id"] for e in entries}),
        "observed_evidence": entries[-16:],
        "omitted_step_count": max(0, len(entries) - 16),
        "instruction": "Coverage is not sufficiency. Find complementary information for the SAME research objective. Repeated papers through different services do not add a new contribution. Select missing information by source capabilities; do not pad with identity lookups.",
    }


def instructions(strategy_id: str, phase: str) -> str:
    spec = STRATEGIES.get(strategy_id)
    strategy = (
        f"Strategy: {spec.purpose}\n{spec.structure}"
        if spec
        else "Select ONE available strategy appropriate to the scope, evidence opportunities and capability catalog."
    )
    shared = """Use an information-needs DAG, not a mandatory provider sequence. The target is a coherent question requiring complementary evidence from multiple sources, not repeated literature summaries. No fixed provider list, identity requirement or FDA requirement. Use actual tool observations as facts. Select providers by the information gap. A missing or failed source is not evidence of absence. Preserve comparisons, populations and uncertainty. Do not invent identifiers: discover them from public concept searches and use result references. Retain useful ordinary questions honestly when the strategy cannot be fulfilled."""
    phases = {
        "design": "Design 2-4 complementary needs (maximum 6), with entities, dependencies and suggested capabilities. A synthesis itself is not an independent evidence need. Select a feasible research direction; never predeclare the answer. For graph strategies start with relationship discovery rather than a generic gene identity lookup.",
        "research": "Work on current_aspect only. Inspect existing observations first; complete_aspect with real content-bearing IDs when sufficient. Complete with a gap when unavailable. Fetch abstracts after metadata search. Propose NEW step IDs only; reuse prior observations without querying again. You may add at most two necessary needs in additional_needs ONCE per candidate when observations reveal a new gap. Never relabel an unobserved assertion as a fact. Independent queries may be batched; result-dependent queries need explicit references.",
        "compose": "Produce blueprint and question in this same response, using original visible evidence only. The public question must actually ask for the information in requirements and blueprint. Preserve meaningful comparisons or bridge entities found during research. Do not invent a causal explanation to glue unrelated facts. Requirements use original aspect IDs where appropriate and actual evidence_steps; include a joint requirement that combines complementary observations. Use natural varied wording without a strategy-specific template or unasked identifiers. Do not add a retrieval plan: it is compiled from actual execution.",
        "audit": "Assess the public question against the chosen strategy. Set strategy_fit only if observed information genuinely realizes that strategy's semantic structure. Judge necessity with other observations held fixed; unrelated appended obligations do not qualify. Select actual citation_options for supported requirements. Missing graph contributions cannot be replaced by calling graph.resolve or listing tool names. This is a bounded semantic assessment, not proof of global optimality.",
    }
    graph_guidance = ""
    if phase == "audit":
        graph_guidance += (
            " This strategy uses TWO OR MORE complementary aspects; this overrides the generic three-aspect instruction. "
            "Explicitly output integration_coherent and integration_explanation; omitted judgment is unassessed. "
            "For EVERY blueprint.retrieval_unknowns requirement output one unknown_checks entry: requirement_id, "
            "requested_by_question, answer_given_in_question, public_answer_quote, covered and explanation. "
            "For the first two judgments inspect ONLY question and public_context, NOT the evidence, requirements or blueprint. "
            "For example 'Which pathway mediates X?' requests a pathway without giving it, even when an abstract below names the pathway: "
            "requested_by_question=true, answer_given_in_question=false. 'Given X acts through pathway Y' DOES disclose Y; quote those public words. "
            "Only covered examines tool observations. Do not confuse discoverable in observations with already given in the public question. "
        )
    if spec and spec.graph_operations:
        graph_guidance += (
            "Graph workflow: graph.resolve takes name (one entity), and returns candidates, not records or a top-level entity_ref. "
            "Select the matching entity_type, then reference candidates[index].entity_ref. "
            "common_neighbors takes entities; paths takes start and target. Use target_type when studying a specific intermediate class. "
            "Choose an observed intermediate and inspect BOTH endpoint witnesses before searching for evidence about that particular connection. "
            "Do not drift from the observed bridge into a generic disease literature review. "
            "For composition, candidate selection or the specific endpoint-intermediate relation must be a substantive public-question obligation. "
            "Combine that structural finding with evidence that adds a different property, condition or limitation; do not replace the discovery obligation with a familiar clinical question. "
            "Keep natural wording; do not add the phrase 'knowledge graph' solely as a routing cue."
        )
    if phase == "research":
        graph_guidance += (
            " Inspect source_evidence_inventory and current_aspect.evidence_role. "
            "Use the candidate sources when their capabilities answer this need; source substitution must preserve the information role. "
            "If the existing sources already answer this need, reuse them and seek a different, genuinely missing property for the overall question. "
            "Use additional_needs once for such a complementary gap if the agenda otherwise yields only overlapping literature. "
            "Do not repeat broad review searches or infer facts from inventory metadata."
            " Whenever using graph.resolve, the result is candidates[index].entity_ref, not entity or records. "
            "Select the actual matching candidate and use that returned reference for neighbors/relations. "
            "A drug_protein edge may concern metabolism or transport, not a therapeutic target; verify its role before interpreting it."
        )
    return "\n".join([strategy, shared, phases[phase], graph_guidance])


def assess_strategy(brief: dict, steps: list[dict], validation: dict) -> dict:
    spec = STRATEGIES[brief["strategy_id"]]
    integration = validation["integration"]
    retained = set(validation["retained_step_ids"])
    supported = set()
    for row in validation["audit"]["grounding"]:
        if not row["supported"]:
            continue
        cited = {
            c["step_id"] for c in integration["verified_citations"] if c["requirement_id"] == row["requirement_id"]
        }
        for group in row["support_sets"]:
            if group and set(group) <= retained & cited:
                supported.update(group)
    actual = [s for s in steps if s["local_id"] in supported]
    by_id = {s["local_id"]: s for s in actual}
    cross_source_requirements = []
    for requirement in integration.get("joint_requirements", []):
        for group in requirement["support_sets"]:
            if set(group) <= by_id.keys():
                material_sources: dict[str, set[str]] = {}
                for citation in integration["verified_citations"]:
                    if citation["requirement_id"] == requirement["requirement_id"] and citation["step_id"] in group:
                        for material in citation["material_ids"]:
                            material_sources.setdefault(material, set()).add(by_id[citation["step_id"]]["source_id"])
                sources = sorted({next(iter(owners)) for owners in material_sources.values() if len(owners) == 1})
                if len(sources) >= 2:
                    cross_source_requirements.append({
                        "requirement_id": requirement["requirement_id"],
                        "step_ids": group,
                        "source_ids": sources,
                    })
    issues = []
    if not cross_source_requirements:
        issues.append("No joint question requirement combines verified evidence from different sources")
    strategy_issues = []
    if not validation["audit"].get("strategy_fit"):
        strategy_issues.append("Public question and observed evidence do not establish the chosen strategy")
    if spec.graph_operations and not any(s["capability_id"] in spec.graph_operations for s in actual):
        strategy_issues.append("No retained, quote-backed graph relationship contribution")
    return {
        "mode": spec.strategy_id,
        "version": spec.version,
        "eligible": bool(integration["eligible"] and not issues),
        "issues": issues,
        "strategy_match": not strategy_issues,
        "strategy_issues": strategy_issues,
        "explanation": validation["audit"].get("strategy_explanation", ""),
        "cross_source_requirements": cross_source_requirements,
        "contributions": [
            {"step_id": s["local_id"], "source_id": s["source_id"], "capability_id": s["capability_id"]} for s in actual
        ],
        "verification": "semantic_assessment_and_original_evidence; not global optimality",
    }
