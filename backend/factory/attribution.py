"""Two-call, source-span-first composition inspired by Slobodkin et al. (ACL 2024).

This adaptation generates questions as well as answers; it is not a reproduction
of the paper. ID resolution guarantees provenance, not semantic entailment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field

from .contracts import Contract, Requirement, ResearchAspect, SynthesisQuestion
from .model import Gateway, ModelFailure, contract_messages
from .store import canonical, digest
from .synthesis import citation_options, evidence_units


class EvidenceSelection(Contract):
    quote_ids: list[str] = Field(min_length=1, max_length=24)


class AttributedRequirement(Contract):
    requirement_id: str
    description: str = Field(min_length=3, max_length=1500)
    aspect_ids: list[str] = Field(min_length=1, max_length=4)
    quote_ids: list[str] = Field(min_length=1, max_length=12)


class AnswerUnit(Contract):
    text: str = Field(min_length=3, max_length=2000)
    requirement_ids: list[str] = Field(min_length=1, max_length=12)
    quote_ids: list[str] = Field(min_length=1, max_length=12)


class AttributedQuestion(Contract):
    question: str = Field(min_length=15, max_length=12000)
    task_type: Literal["chain", "filter", "comparison", "branch_merge", "evidence_synthesis", "temporal"]
    aspects: list[ResearchAspect] = Field(min_length=1, max_length=4)
    integration_goal: str = Field(min_length=10, max_length=1500)
    requirements: list[AttributedRequirement] = Field(min_length=1, max_length=12)
    answer_units: list[AnswerUnit] = Field(min_length=1, max_length=12)


def selected_options(selection: EvidenceSelection, options: list[dict]) -> dict[str, dict]:
    available = {option["quote_id"]: option for option in options}
    if not set(selection.quote_ids) <= available.keys():
        raise ValueError("Selection references an unknown or omitted source excerpt")
    return {qid: available[qid] for qid in dict.fromkeys(selection.quote_ids)}


def compile_attributed(
    value: AttributedQuestion, selection: EvidenceSelection, options: list[dict]
) -> SynthesisQuestion:
    selected = selected_options(selection, options)
    requirements = {req.requirement_id: req for req in value.requirements}
    if len(requirements) != len(value.requirements):
        raise ValueError("Requirement IDs must be unique")
    for req in value.requirements:
        if not set(req.quote_ids) <= selected.keys():
            raise ValueError(f"{req.requirement_id}: requirement uses an unselected excerpt")
    covered = {rid: set() for rid in requirements}
    for unit in value.answer_units:
        if not set(unit.requirement_ids) <= requirements.keys():
            raise ValueError("Answer references an unknown requirement")
        allowed = {qid for rid in unit.requirement_ids for qid in requirements[rid].quote_ids}
        if not set(unit.quote_ids) <= allowed:
            raise ValueError("Answer citations do not belong to its requirements")
        for rid in unit.requirement_ids:
            citations = set(unit.quote_ids) & set(requirements[rid].quote_ids)
            if not citations:
                raise ValueError("Every requirement named by an answer unit needs a local citation")
            covered[rid].update(citations)
    if any(covered[rid] != set(req.quote_ids) for rid, req in requirements.items()):
        raise ValueError("Every requirement and its selected excerpts must be represented in the answer")
    return SynthesisQuestion(
        question=value.question,
        reference_answer="\n\n".join(unit.text for unit in value.answer_units),
        task_type=value.task_type,
        aspects=value.aspects,
        integration_goal=value.integration_goal,
        requirements=[
            Requirement(
                requirement_id=req.requirement_id,
                description=req.description,
                aspect_ids=req.aspect_ids,
                evidence_steps=list(dict.fromkeys(selected[qid]["step_id"] for qid in req.quote_ids)),
                quotes=list(dict.fromkeys(selected[qid]["quote"] for qid in req.quote_ids)),
            )
            for req in value.requirements
        ],
    )


async def compose_attributed(
    gateway: Gateway,
    run_id: str,
    session: str,
    scope: str,
    steps: list[dict],
    existing_questions: list[str],
    *,
    repair: bool = True,
) -> SynthesisQuestion:
    prompts = Path(__file__).parent / "prompts"
    groups: dict[str, list[dict]] = {}
    for option in citation_options(steps):
        groups.setdefault(option["step_id"], []).append(option)
    # If the working budget requires reduction, retain complete excerpts across sources.
    options = [
        group[index]
        for index in range(max(map(len, groups.values()), default=0))
        for group in groups.values()
        if index < len(group)
    ]
    original_count = len(options)

    def messages(name: str, payload: dict) -> list[dict]:
        return [
            {"role": "system", "content": (prompts / (name + ".md")).read_text(encoding="utf-8")},
            {"role": "user", "content": canonical(payload)},
        ]

    while options:
        selection_messages = messages(
            "attribute_select",
            {
                "research_scope": scope,
                "source_excerpts": options,
                "omitted_excerpt_count": original_count - len(options),
                "existing_questions": existing_questions,
            },
        )
        if (await gateway.count(contract_messages(EvidenceSelection, selection_messages)))[
            0
        ] <= gateway.config.input_capacity:
            break
        options = options[: len(options) // 2]
    if not options:
        raise ValueError("No source excerpt fits the attribution input budget")
    input_digest = digest(
        {
            "session": session,
            "messages": contract_messages(EvidenceSelection, selection_messages),
            "model": gateway.config.model_dump(),
        }
    )
    with gateway.store.connect() as db:
        checkpoint = db.execute(
            "SELECT payload_ref FROM artifacts WHERE run_id=%s AND kind=%s ORDER BY created DESC LIMIT 1",
            (run_id, "composition.attribution_selection"),
        ).fetchone()
    cached = gateway.store.get(checkpoint["payload_ref"]) if checkpoint else {}
    if cached.get("input_digest") == input_digest and cached.get("valid"):
        selection = EvidenceSelection.model_validate(cached["selection"])
    else:
        selection = await gateway.ask(
            run_id,
            session,
            "compose",
            "attribute_select",
            EvidenceSelection,
            selection_messages,
            output_tokens=8192,
            repair=repair,
        )
        selection_payload = {
            "input_digest": input_digest,
            "selection": selection.model_dump(),
            "options": options,
            "omitted_excerpt_count": original_count - len(options),
        }
        try:
            selected_options(selection, options)
        except ValueError:
            gateway.store.artifact(run_id, "composition.attribution_selection", {**selection_payload, "valid": False})
            raise
        gateway.store.artifact(run_id, "composition.attribution_selection", {**selection_payload, "valid": True})
    selected = selected_options(selection, options)
    selected_records = {(item["step_id"], item["record_id"]) for item in selected.values()}
    contexts = [
        {
            "step_id": step["local_id"],
            "record_id": unit["record_id"],
            "source_id": step["source_id"],
            "text": unit["texts"][-1],
        }
        for step in steps
        for unit in evidence_units(step)
        if (step["local_id"], unit["record_id"]) in selected_records
    ]
    original_context_count = len(contexts)
    while True:
        generation_messages = messages(
            "attribute_generate",
            {
                "research_scope": scope,
                "selected_excerpts": list(selected.values()),
                "source_context": contexts,
                "omitted_context_count": original_context_count - len(contexts),
                "existing_questions": existing_questions,
            },
        )
        if (await gateway.count(contract_messages(AttributedQuestion, generation_messages)))[
            0
        ] <= gateway.config.input_capacity:
            break
        if not contexts:
            raise ModelFailure("Selected excerpts and output schema exceed attribution working budget")
        contexts.pop()
    response = await gateway.ask(
        run_id,
        session,
        "compose",
        "attribute_generate",
        AttributedQuestion,
        generation_messages,
        output_tokens=8192,
        repair=repair,
    )
    payload = {
        "selection": selection.model_dump(),
        "response": response.model_dump(),
        "selected_excerpts": list(selected.values()),
        "semantic_status": "not_checked",
    }
    try:
        draft = compile_attributed(response, selection, options)
    except ValueError as exc:
        gateway.store.artifact(run_id, "composition.invalid_attribution", {**payload, "error": str(exc)})
        raise
    artifact_id = gateway.store.artifact(run_id, "composition.attribution", payload)
    gateway.store.event(
        run_id,
        "composition.attribution",
        {
            "artifact_id": artifact_id,
            "content_ref": gateway.store.put(payload),
            "semantic_status": "not_checked",
        },
    )
    return draft
