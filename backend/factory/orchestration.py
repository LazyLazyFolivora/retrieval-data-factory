"""Optional investigation strategies; all evidence still comes from executed tools."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, model_validator

from .contracts import Grounding, Requirement, ResearchAspect, ResearchBrief, SynthesisQuestion, TrajectoryAudit


class LinkedAspect(ResearchAspect):
    role: Literal["identity", "research_evidence", "official_context"]
    depends_on: list[str] = Field(default_factory=list)


class IdentityBrief(ResearchBrief):
    aspects: list[LinkedAspect] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def ordered_needs(self):
        roles = {a.role: a for a in self.aspects}
        if set(roles) != {"identity", "research_evidence", "official_context"}:
            raise ValueError("Use one identity, research_evidence and official_context need")
        identity = roles["identity"]
        if identity.depends_on:
            raise ValueError("Identity must be the root information need")
        seen = set()
        for aspect in self.aspects:
            if not set(aspect.depends_on) <= seen:
                raise ValueError("Needs must be ordered after their dependencies")
            if aspect is not identity and identity.aspect_id not in aspect.depends_on:
                raise ValueError("Evidence needs must depend on identity resolution")
            seen.add(aspect.aspect_id)
        return self


class LinkedGrounding(Grounding):
    @model_validator(mode="after")
    def supported_requires_citations(self):
        if self.supported and (not self.citations or not self.support_sets):
            raise ValueError("A supported requirement needs support_sets and actual citation_options quotes/quote_ids")
        return self


class IdentityAudit(TrajectoryAudit):
    grounding: list[LinkedGrounding]
    identity_changes_answer: bool
    identity_necessity_explanation: str = Field(min_length=10, max_length=1500)


class LinkedRequirement(Requirement):
    aspect_ids: list[str] = Field(min_length=1, max_length=3)


class LinkedQuestion(SynthesisQuestion):
    requirements: list[LinkedRequirement] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def known_aspects(self):
        known = {a.aspect_id for a in self.aspects}
        if any(not set(r.aspect_ids) <= known for r in self.requirements):
            raise ValueError("Every requirement must map to an aspect included in the question")
        return self


AUDIT_INSTRUCTIONS = """Also evaluate identity_changes_answer against the PUBLIC QUESTION,
not merely the author's private requirements. Does the structured identity evidence settle
a substantive ambiguity, target property or entity distinction that changes the requested
answer? Hold all other actual observations fixed and remove the identity-source observation.
Name the public-question obligation that becomes undetermined and cite the identity excerpt
that supplies it; do not confuse useful background with necessary information.
If the question can be fully answered by its literature and label evidence alone,
an extra requirement to list GeneID/aliases does not make identity evidence necessary.
Set false for identity padding or a generic introductory gene definition that the question
does not need. Explain the specific missing answer component, or why none is missing.
This is a bounded semantic assessment of the observed evidence, not global optimality.
"""


INSTRUCTIONS = """Identity-to-evidence investigation mode.
Design a natural biomedical research question around a meaningful identity distinction:
aliases, gene versus variant, fusion versus duplication, or biomarker versus eligibility.
Do not append an arbitrary identifier question to force source diversity.
Make the substantive identity distinction visible in the public question: resolving an
ambiguity, distinguishing targets or establishing a biological property needed for the
interpretation. Merely adding an unasked GeneID/alias requirement is not sufficient.
Use exactly three ordered information needs: identity, research_evidence, official_context.
The identity inquiry must be answerable by gene nomenclature/function records: for example
distinguish two related targets' biological properties. Do not assign IHC thresholds,
trial efficacy or approval criteria to NCBI Gene; these belong to the later evidence needs.
Preserve their aspect IDs through composition. Later needs depend on the identity need.
Resolve the entity using a substantive HGNC, NCBI Gene or Ensembl record (one is enough).
Use exact symbols/aliases and species filters, inspect returned records before choosing one.
Use resolved identities to retrieve primary research evidence and FDA label/approval records.
The official record must settle a real applicability, population, indication or date question.
HGNC/NCBI are interchangeable when they answer the same need; a graph can supply useful
relations but merely calling a source or collecting IDs is not an evidence contribution.
Choose actions dynamically from the available catalog. Never invent IDs or observations.
On an unavailable source, try a relevant alternative within the existing budget, then record
the gap honestly. Do not replace missing official or identity evidence with speculation.
Compose from actual observations only: include individual supported obligations and a joint
obligation where the identity distinction changes how research and official evidence relate.
If a meaningful molecular comparison was investigated, preserve that comparison in the
public question rather than silently dropping it and keeping only clinical eligibility.
Use natural wording, no mandatory source names or recurring question template. Keep private
research instructions out of public_context. Preserve exact populations, dates and uncertainty.
Do not turn a biological comparison into an unsupported causal claim that it explains why
a drug was approved or outperforms another drug. Combine the molecular comparison, observed
clinical findings and actual scope of use without claiming a causal link absent from evidence.
An exclusion from a clinical trial in the Clinical Studies section is NOT an explicit
regulatory exclusion or contraindication. Distinguish observed trial populations from the
Indications and Usage text. Do not infer lack of benefit in unstudied alterations.
This strategy is an investigation scaffold, not a claim that its route is globally optimal.
"""

ROLE_SOURCES = {
    "identity": {"hgnc", "ncbi_gene", "ensembl"},
    "research_evidence": {"pubmed", "europe_pmc", "doi_fulltext", "pubtator"},
    "official_context": {"fda_labels", "fda_approvals"},
}

RESEARCH_INSTRUCTIONS = """Work ONLY on current_aspect in the supplied agenda.
The three information needs are separate stages, not three actions to repeat each turn.
First inspect existing observations. If they answer this aspect, return complete_aspect
with their actual content-bearing step IDs; do not search again. Cite only this aspect's
evidence. Complete with an honest gap when unavailable, without inventing facts.
For identity: a single correct NCBI Gene/HGNC/Ensembl record is enough. For NCBI Gene,
use an exact symbol query such as SYMBOL[Gene Name] with species Homo sapiens; a broad
unfielded search may return unrelated genes. Check the returned name before selecting.
Never look up a remembered numeric ID: discover IDs in actual returns and use from_step/path.
For research_evidence: retrieve primary paper abstracts/full text, not search titles.
For official_context: retrieve FDA labels/approvals. Read actual indications/study criteria.
If approval search by generic name is empty, try label search or observed brand name.
Do not assume a paper's eligibility, outcomes and a label's approval population are identical.
Use fresh step IDs for NEW actions; do not resubmit previously executed actions.
"""


def identity_locator_issues(actions, history: list[dict], public_scope: str) -> list[str]:
    """Catch remembered identity IDs before spending a call on an unrelated record."""

    def values(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"id", "hgnc_id", "record_id"} and isinstance(item, (int, str)):
                    yield str(item)
                yield from values(item)
        elif isinstance(value, list):
            for item in value:
                yield from values(item)

    issues = []
    for action in actions:
        if action.source_id is None and "id" in action.semantic_args:
            issues.append(
                f"{action.step_id}: select source_id explicitly for an ID lookup so its identifier namespace can be checked."
            )
            continue
        if action.source_id not in ROLE_SOURCES["identity"]:
            continue
        locator = action.semantic_args.get("id")
        if not isinstance(locator, (str, int)):
            continue
        seen = {
            value
            for step in history
            if step["source_id"] == action.source_id and step["status"] == "succeeded"
            for value in values(step["observation"])
        }
        public = re.search(r"(?<!\w)" + re.escape(str(locator)) + r"(?!\w)", public_scope, re.I)
        if str(locator) not in seen and not public:
            issues.append(
                f"{action.step_id}: identity ID {locator} was not observed. Use external.records.search with an exact symbol query, then select the matching returned record; do not guess IDs."
            )
    return issues


def contribution_report(brief: dict, draft, steps: list[dict], validation: dict) -> dict:
    """Require retained, quote-backed individual obligations, not tool-call quotas."""
    by_step = {s["local_id"]: s for s in steps if s["local_id"] in validation["retained_step_ids"]}
    integration = validation["integration"]
    citations = integration["verified_citations"]
    grounding = {r["requirement_id"]: r for r in validation["audit"]["grounding"]}
    contributions = []
    for need in brief["aspects"]:
        accepted = []
        for req in draft.requirements:
            if req.aspect_ids != [need["aspect_id"]]:
                continue
            row = grounding.get(req.requirement_id, {})
            if not row.get("supported"):
                continue
            cited_ids = {c["step_id"] for c in citations if c["requirement_id"] == req.requirement_id}
            supported_ids = set().union(
                *(
                    set(group)
                    for group in row.get("support_sets", [])
                    if group and set(group) <= cited_ids and set(group) <= by_step.keys()
                )
            )
            for sid in sorted(supported_ids):
                step = by_step[sid]
                if step["source_id"] in ROLE_SOURCES[need["role"]]:
                    accepted.append(
                        {
                            "requirement_id": req.requirement_id,
                            "step_id": sid,
                            "source_id": step["source_id"],
                            "description": req.description,
                        }
                    )
        contributions.append({**need, "contributions": accepted})
    issues = [
        f"No retained, quote-backed contribution for {n['role']}" for n in contributions if not n["contributions"]
    ]
    if not validation["audit"].get("identity_changes_answer", False):
        issues.append("Public question does not establish a substantive need for identity evidence")
    identity = next(n for n in contributions if n["role"] == "identity")
    identity_steps = {c["step_id"] for c in identity["contributions"]}
    if not any(
        identity["aspect_id"] in joint["aspect_ids"]
        and any(identity_steps & set(group) for group in joint["support_sets"])
        for joint in integration["joint_requirements"]
    ):
        issues.append("Identity evidence does not participate in a supported joint requirement")
    # Joint obligations may connect all three needs directly or via two linked pairs.
    links = []
    for joint in integration["joint_requirements"]:
        for group in joint["support_sets"]:
            linked = {
                need["role"]
                for need in contributions
                if need["aspect_id"] in joint["aspect_ids"]
                and any(c["step_id"] in group for c in need["contributions"])
            }
            if len(linked) >= 2:
                links.append(linked)
    connected = {"identity"}
    for _ in range(3):
        for link in links:
            if connected & link:
                connected.update(link)
    if connected != set(ROLE_SOURCES):
        issues.append("Joint obligations do not connect identity, research evidence and official context")
    return {
        "mode": "identity_evidence",
        "eligible": bool(integration["eligible"] and not issues),
        "needs": contributions,
        "issues": issues,
        "identity_necessity_explanation": validation["audit"].get("identity_necessity_explanation", "Not assessed"),
        "verification": "single_model_semantic_assessment_plus_original_quotes; not proof of necessity or global optimality",
    }
