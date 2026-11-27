"""Experimental evidence-dependency-first composition on frozen observations."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field

from .contracts import Contract, SynthesisQuestion
from .model import Gateway, contract_messages
from .store import canonical
from .synthesis import citation_options, evidence_units, material_identities


class EvidenceRole(Contract):
    quote_id: str
    role: Literal["candidate", "criterion", "outcome", "applicability", "comparison", "other"]


class DependencyProposal(Contract):
    public_start: str = Field(min_length=5, max_length=700)
    retrieval_unknown: str = Field(min_length=5, max_length=700)
    joint_operation: str = Field(min_length=8, max_length=900)
    roles: list[EvidenceRole] = Field(min_length=2, max_length=6)


def source_options(steps: list[dict]) -> list[dict]:
    """Supply stable source excerpts and machine-owned provenance, not copied model claims."""
    by_step = {step["local_id"]: step for step in steps}
    identities = material_identities(steps)
    material_by_record = {
        (step["local_id"], unit["record_id"]): unit["id"]
        for step in steps
        for unit in evidence_units(step, identities)
    }
    return [
        {
            **option,
            "source_id": by_step[option["step_id"]]["source_id"],
            "capability_id": by_step[option["step_id"]]["capability_id"],
            "material_id": material_by_record[(option["step_id"], option["record_id"])],
        }
        for option in citation_options(steps)
    ]


def validate_proposal(proposal: DependencyProposal, options: list[dict]) -> dict:
    available = {option["quote_id"]: option for option in options}
    ids = [role.quote_id for role in proposal.roles]
    if len(set(ids)) != len(ids) or any(qid not in available for qid in ids):
        raise ValueError("Dependency proposal contains duplicate or unavailable excerpt IDs")
    chosen = [available[qid] for qid in ids]
    if len({option["material_id"] for option in chosen}) < 2:
        raise ValueError("Dependency proposal needs at least two distinct observed materials")
    return {
        "selected_quotes": chosen,
        "selected_steps": sorted({option["step_id"] for option in chosen}),
        "selected_sources": sorted({option["source_id"] for option in chosen}),
        "selected_materials": sorted({option["material_id"] for option in chosen}),
        "semantic_status": "not_checked",
    }


def validate_draft(draft: SynthesisQuestion, selection: dict) -> dict:
    selected = set(selection["selected_steps"])
    used = {step for req in draft.requirements for step in req.evidence_steps}
    if not used or not used <= selected:
        raise ValueError("Draft references observations outside the selected dependency")
    by_step = {option["step_id"]: option["source_id"] for option in selection["selected_quotes"]}
    sources = {by_step[step] for step in used}
    joint = [req for req in draft.requirements if len({by_step[step] for step in req.evidence_steps}) > 1]
    return {
        "used_sources": sorted(sources),
        "has_cross_source_requirement": bool(joint),
        "unused_selected_steps": sorted(selected - used),
        "semantic_status": "not_checked",
    }


async def compose_dependency(
    gateway: Gateway,
    run_id: str,
    session: str,
    scope: str,
    steps: list[dict],
) -> tuple[SynthesisQuestion, dict]:
    directory = Path(__file__).parent / "prompts"
    options = source_options(steps)
    original_count = len(options)
    if len({option["material_id"] for option in options}) < 2:
        raise ValueError("Frozen observations contain fewer than two distinct materials")

    while options:
        selection_messages = [
            {"role": "system", "content": (directory / "dependency_select.md").read_text(encoding="utf-8")},
            {"role": "user", "content": canonical({
                "research_scope": scope,
                "source_excerpts": options,
                "omitted_excerpt_count": original_count - len(options),
            })},
        ]
        if (await gateway.count(contract_messages(DependencyProposal, selection_messages)))[0] <= gateway.config.input_capacity:
            break
        options = options[: len(options) // 2]
    if not options:
        raise ValueError("No evidence excerpts fit the model input budget")

    proposal = await gateway.ask(
        run_id, session, "compose", "dependency_select", DependencyProposal,
        selection_messages, output_tokens=8192, repair=False,
    )
    selection = validate_proposal(proposal, options)
    record_keys = {(option["step_id"], option["record_id"]) for option in selection["selected_quotes"]}
    contexts = [
        {
            "step_id": step["local_id"],
            "source_id": step["source_id"],
            "record_id": unit["record_id"],
            "text": unit["texts"][-1],
        }
        for step in steps
        for unit in evidence_units(step)
        if (step["local_id"], unit["record_id"]) in record_keys
    ]
    original_context_count = len(contexts)
    while True:
        generation_messages = [
            {"role": "system", "content": (directory / "dependency_generate.md").read_text(encoding="utf-8")},
            {"role": "user", "content": canonical({
                "research_scope": scope,
                "dependency_proposal": proposal.model_dump(),
                "selected_excerpts": selection["selected_quotes"],
                "source_context": contexts,
                "omitted_context_count": original_context_count - len(contexts),
            })},
        ]
        if (await gateway.count(contract_messages(SynthesisQuestion, generation_messages)))[0] <= gateway.config.input_capacity:
            break
        if not contexts:
            raise ValueError("Selected excerpts and schema exceed the model input budget")
        contexts.pop()
    draft = await gateway.ask(
        run_id, session, "compose", "dependency_generate", SynthesisQuestion,
        generation_messages, output_tokens=8192, repair=False,
    )
    return draft, {"proposal": proposal.model_dump(), "selection": selection, "draft_validation": validate_draft(draft, selection),
                   "omitted_excerpt_count": original_count - len(options), "omitted_context_count": original_context_count - len(contexts)}
