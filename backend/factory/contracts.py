from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid(prefix: str = "") -> str:
    return prefix + uuid4().hex


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Budget(Contract):
    max_model_calls: int | None = None
    max_tool_calls: int | None = None
    max_total_tokens: int | None = None
    max_seconds: int | None = None
    max_candidates: int | None = None


StrategyName = Literal["relation_discovery", "bridge_investigation", "comparative_investigation", "evidence_applicability"]
OrchestrationMode = Literal["general", "identity_evidence", "auto", "relation_discovery", "bridge_investigation", "comparative_investigation", "evidence_applicability"]


class RunRequest(Contract):
    research_scope: str = Field(min_length=3, max_length=10000)
    discovery_seeds: list[dict[str, str]] = Field(default_factory=list, max_length=4)
    target_count: int = Field(default=3, ge=1, le=10000)
    source_ids: list[str] = Field(default_factory=list)
    time_range: str = Field(default="", max_length=120)
    budget: Budget = Field(default_factory=Budget)
    translate: bool = True
    allow_delegation: bool = False
    research_mode: Literal["integrative", "open"] = "integrative"
    target_basis: Literal["integrative", "usable"] = "integrative"
    composition_mode: Literal["direct", "evidence_graph", "attribution_first", "dependency_first"] = "direct"
    orchestration_mode: OrchestrationMode = "general"

    @model_validator(mode="after")
    def composition_requires_integration(self) -> RunRequest:
        if self.orchestration_mode != "general" and (self.research_mode != "integrative" or self.composition_mode != "direct"):
            raise ValueError("Strategy orchestration requires integrative research and direct composition")
        if self.composition_mode != "direct" and self.research_mode != "integrative":
            raise ValueError("Structured composition requires integrative research mode")
        return self


class ProductionRequest(Contract):
    domain: str = Field(
        default="Biomedical research across diseases, therapeutics, molecular biology and public health",
        min_length=3,
        max_length=3000,
    )
    source_ids: list[str] = Field(default_factory=list)
    discovery_source_ids: list[str] = Field(default_factory=list)
    topic_source: Literal["imported", "agent"] = "imported"
    composition_mode: Literal["direct", "dependency_first"] = "direct"
    concurrency: int = Field(default=2, ge=1, le=32)
    scope_batch_size: int = Field(default=4, ge=1, le=8)
    target_per_scope: int = Field(default=10, ge=1, le=100)
    target_total: int | None = Field(default=None, ge=1, le=1000000)
    daily_token_budget: int | None = None
    max_scopes: int = Field(default=0, ge=0, le=1000000)
    consecutive_empty_limit: int = Field(default=8, ge=2, le=100)
    translate: bool = True
    allowed_strategies: list[StrategyName] = Field(default_factory=list, max_length=4)
    budget: Budget = Field(default_factory=Budget)

    @model_validator(mode="after")
    def dependency_mode_uses_general_orchestration(self) -> ProductionRequest:
        if not set(self.discovery_source_ids) <= set(self.source_ids):
            raise ValueError("Discovery sources must be included in research sources")
        if self.composition_mode != "direct" and self.allowed_strategies:
            raise ValueError("Dependency composition requires general orchestration")
        return self


class ProposedScope(Contract):
    research_scope: str = Field(min_length=15, max_length=1500)
    field: str = Field(min_length=3, max_length=120)
    rationale: str = Field(min_length=10, max_length=1000)
    strategy_id: StrategyName | None = None
    seed_refs: list[str] = Field(default_factory=list, max_length=4)


class ScopeBatch(Contract):
    scopes: list[ProposedScope] = Field(min_length=1, max_length=8)


class ScopeImport(Contract):
    scopes: list[ProposedScope] = Field(min_length=1, max_length=500)


class ImportedProduction(Contract):
    config: ProductionRequest
    scopes: list[ProposedScope] = Field(min_length=1, max_length=500)


class DiscoveryQuery(Contract):
    source_id: Literal["pubmed", "web", "primekg", "ctd", "hgnc", "ncbi_gene", "fda_labels", "fda_approvals"]
    query: str = Field(min_length=2, max_length=300)


class DiscoveryPlan(Contract):
    searches: list[DiscoveryQuery] = Field(min_length=1, max_length=2)


class Condition(Contract):
    from_step: str
    path: list[str | int] = Field(default_factory=list)
    operator: Literal["empty", "not_empty", "equals"]
    value: Any = None


class Action(Contract):
    step_id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
    capability_id: str
    source_id: str | None = None
    semantic_args: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    condition: Condition | None = None
    information_need: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def canonicalize_read_action(self) -> Action:
        if self.capability_id == "external.documents.fetch":
            self.capability_id = "external.documents.read"
        if self.source_id in {"fda_labels", "fda_approvals"} and self.capability_id == "external.documents.read" and "id" in self.semantic_args:
            self.capability_id = "external.records.lookup"
        if self.source_id in {"pubmed", "fda_labels", "fda_approvals"} and self.capability_id in {"external.documents.read", "external.records.lookup"}:
            if "offset" not in self.semantic_args or self.semantic_args["offset"] == 0 or self.semantic_args["offset"] == "0":
                self.semantic_args = {key: value for key, value in self.semantic_args.items() if key not in {"limit", "offset"}}
        return self

    @field_validator("semantic_args")
    @classmethod
    def reference_shape(cls, args: dict[str, Any]) -> dict[str, Any]:
        def visit(value: Any) -> None:
            if isinstance(value, str) and "${" in value:
                raise ValueError(
                    'Result references must be JSON objects, e.g. {"from_step":"r1","path":["records",0,"id"]}; never ${...} strings.'
                )
            if isinstance(value, dict):
                if "from_step" in value and (
                    set(value) != {"from_step", "path"} or not isinstance(value["path"], list)
                ):
                    raise ValueError("A result reference requires exactly from_step and path (an array).")
                for item in value.values():
                    visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)

        visit(args)
        return args


class Decision(Contract):
    kind: Literal["plan", "compose", "stop", "delegate", "complete_aspect"]
    note: str = Field(default="", max_length=2500)
    actions: list[Action] = Field(default_factory=list, max_length=8)
    subtask: str = Field(default="", max_length=3000)
    evidence_step_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def normalize_step_whitespace(cls, value: Any) -> Any:
        if not isinstance(value, dict) or not isinstance(value.get("actions"), list):
            return value
        actions = value["actions"]
        ids = [action.get("step_id") for action in actions if isinstance(action, dict)]
        valid = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
        used = {step_id for step_id in ids if isinstance(step_id, str) and valid.fullmatch(step_id)}
        renamed: dict[str, str] = {}
        for step_id in ids:
            if not isinstance(step_id, str) or ids.count(step_id) != 1:
                continue
            candidate = re.sub(r"\s+", "_", step_id.strip())
            if candidate != step_id and valid.fullmatch(candidate) and candidate not in used:
                renamed[step_id] = candidate
                used.add(candidate)
        if not renamed:
            return value

        def references(item: Any) -> Any:
            if isinstance(item, dict):
                return {key: renamed.get(child, child) if key == "from_step" and isinstance(child, str)
                        else references(child) for key, child in item.items()}
            if isinstance(item, list):
                return [references(child) for child in item]
            return item

        result = copy.deepcopy(value)
        for action in result["actions"]:
            if not isinstance(action, dict):
                continue
            step_id = action.get("step_id")
            if isinstance(step_id, str):
                action["step_id"] = renamed.get(step_id, step_id)
            if isinstance(action.get("depends_on"), list):
                action["depends_on"] = [renamed.get(item, item) if isinstance(item, str) else item
                                        for item in action["depends_on"]]
            action["semantic_args"] = references(action.get("semantic_args", {}))
            action["condition"] = references(action.get("condition"))
        if isinstance(result.get("evidence_step_ids"), list):
            result["evidence_step_ids"] = [renamed.get(item, item) if isinstance(item, str) else item
                                           for item in result["evidence_step_ids"]]
        return result

    @field_validator("actions")
    @classmethod
    def unique_steps(cls, actions: list[Action]) -> list[Action]:
        if len({a.step_id for a in actions}) != len(actions):
            raise ValueError("step_id must be unique within a plan")
        return actions


class ResearchAspect(Contract):
    aspect_id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    label: str = Field(min_length=3, max_length=180)
    inquiry: str = Field(min_length=10, max_length=1000)


class ResearchBrief(Contract):
    focus: str = Field(min_length=10, max_length=1500)
    integration_goal: str = Field(min_length=10, max_length=1500)
    aspects: list[ResearchAspect] = Field(min_length=2, max_length=4)

    @field_validator("aspects")
    @classmethod
    def distinct_aspects(cls, values: list[ResearchAspect]) -> list[ResearchAspect]:
        if len({a.aspect_id for a in values}) != len(values):
            raise ValueError("Research aspects need unique IDs")
        return values


class Requirement(Contract):
    requirement_id: str
    description: str
    evidence_steps: list[str] = Field(min_length=1)
    quotes: list[str] = Field(default_factory=list)
    aspect_ids: list[str] = Field(default_factory=list)


class EvidenceQuestion(Contract):
    question: str = Field(min_length=15, max_length=12000)
    reference_answer: str = Field(default="", max_length=20000)
    public_context: dict[str, Any] = Field(default_factory=dict)
    task_type: Literal["chain", "filter", "comparison", "branch_merge", "evidence_synthesis", "temporal"]
    requirements: list[Requirement] = Field(min_length=1, max_length=12)
    construction_note: str = Field(default="", max_length=2000)
    aspects: list[ResearchAspect] = Field(default_factory=list, max_length=6)
    integration_goal: str = Field(default="", max_length=1500)

    @field_validator("requirements")
    @classmethod
    def unique_requirements(cls, requirements: list[Requirement]) -> list[Requirement]:
        if len({r.requirement_id for r in requirements}) != len(requirements):
            raise ValueError("requirement_id must be unique")
        return requirements


class SynthesisQuestion(EvidenceQuestion):
    # Honest simpler candidates may be retained, but do not meet integration targets.
    aspects: list[ResearchAspect] = Field(min_length=1, max_length=6)
    integration_goal: str = Field(min_length=10, max_length=1500)


class QuestionDraft(EvidenceQuestion):
    reference_plan: list[Action] = Field(min_length=1, max_length=20)
    alternative_plans: list[list[Action]] = Field(default_factory=list, max_length=1)

    @field_validator("alternative_plans", mode="before")
    @classmethod
    def one_alternative_shape(cls, value):
        # Some model responses omit the outer array for one alternative.
        # Preserve all actions; the raw response remains in the model ledger.
        if isinstance(value, list) and value and all(isinstance(a, dict) and "step_id" in a for a in value):
            return [value]
        return value


class EvidenceCitation(Contract):
    step_id: str
    record_id: str = ""
    quote: str = Field(default="", max_length=800)
    quote_id: str = ""


class Grounding(Contract):
    requirement_id: str
    supported: bool
    support_sets: list[list[str]] = Field(default_factory=list)
    explanation: str = ""
    citations: list[EvidenceCitation] = Field(default_factory=list)


class TrajectoryAudit(Contract):
    task_clear: bool
    sufficient: bool
    parameters_public: bool
    alternative_answer_supported: bool = False
    grounding: list[Grounding]
    parameter_issues: list[str] = Field(default_factory=list)
    note: str = ""
    integration_coherent: bool = False
    integration_explanation: str = ""

    @model_validator(mode="before")
    @classmethod
    def place_root_citations(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "citations" not in value:
            return value
        citations = value["citations"]
        rows = value.get("grounding")
        if not isinstance(citations, list) or not isinstance(rows, list):
            return value
        result = {key: item for key, item in value.items() if key != "citations"}
        result["grounding"] = [dict(row) if isinstance(row, dict) else row for row in rows]
        unresolved = False
        for citation in citations:
            if not isinstance(citation, dict):
                unresolved = True
                continue
            requirement_id = citation.get("requirement_id")
            candidates = [row for row in result["grounding"] if isinstance(row, dict) and (
                row.get("requirement_id") == requirement_id if requirement_id else
                any(citation.get("step_id") in support for support in (
                    row.get("support_sets") if isinstance(row.get("support_sets"), list) else []
                ) if isinstance(support, list))
            )]
            if len(candidates) != 1 and not requirement_id and len(result["grounding"]) == 1:
                candidates = [result["grounding"][0]]
            if len(candidates) != 1 or not isinstance(candidates[0], dict):
                unresolved = True
                continue
            placed = {key: item for key, item in citation.items() if key != "requirement_id"}
            if candidates[0].get("citations") is None:
                candidates[0]["citations"] = []
            if not isinstance(candidates[0]["citations"], list):
                candidates[0]["citations"] = []
                unresolved = True
            candidates[0]["citations"].append(placed)
        if unresolved:
            result["sufficient"] = False
            result["note"] = (str(result.get("note", "")) + " Unassigned top-level citations require review.").strip()
        return result


class AnswerReview(Contract):
    quality: Literal["evidence_consistent", "needs_review"]
    question_supported: bool = True
    issues: list[str] = Field(default_factory=list)
    revised_answer: str | None = None


class Translation(Contract):
    question: str
    reference_answer: str
    public_context: dict[str, Any] = Field(default_factory=dict)


class ExportRequest(Contract):
    run_ids: list[str] = Field(default_factory=list)
    collections: list[Literal["core", "auxiliary", "incidental"]] = Field(default_factory=lambda: ["core"])
    languages: list[Literal["en", "zh"]] = Field(default_factory=lambda: ["en", "zh"])
    include_evidence: bool = True
    integrative_only: bool = False
    training_purpose: Literal["all", "planner_reference", "planner_minimal", "planner", "planner_weak", "answer"] = "all"
    include_task_variants: bool = False

    @model_validator(mode="after")
    def canonical_minimal_planner_export(self) -> ExportRequest:
        if self.training_purpose == "planner_minimal":
            self.collections = ["core", "incidental"]
            self.languages = ["en"]
            self.include_evidence = False
            self.include_task_variants = False
            self.integrative_only = False
        return self
