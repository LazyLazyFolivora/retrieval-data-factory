from copy import deepcopy

import pytest
from factory.contracts import Action, RunRequest
from factory.evidence_plan import compile_evidence_plan
from factory.exporter import learning_views, materialize_input
from factory.orchestration import (
    IdentityBrief,
    LinkedGrounding,
    LinkedQuestion,
    contribution_report,
    identity_locator_issues,
)
from factory.synthesis import assess_integration, citation_options, evidence_units, material_identities
from factory.validation import assess
from pydantic import ValidationError
from test_synthesis import integrated_case
from test_trajectory import step_for


def brief_for(draft):
    return IdentityBrief(
        focus="Resolve identity and link evidence",
        integration_goal=draft.integration_goal,
        aspects=[
            {**a.model_dump(), "role": role, "depends_on": [] if i == 0 else [draft.aspects[0].aspect_id]}
            for i, (a, role) in enumerate(
                zip(draft.aspects, ["identity", "research_evidence", "official_context"], strict=True)
            )
        ],
    )


def linked_case():
    draft, steps, audit = integrated_case()
    for step, source in zip(steps, ["ncbi_gene", "pubmed", "fda_labels"], strict=True):
        step["source_id"] = source
    # The identity distinction participates in the joint obligation.
    draft.requirements[-1].aspect_ids = [a.aspect_id for a in draft.aspects]
    draft.requirements[-1].evidence_steps = ["r0", "r1", "r2"]
    audit.grounding[-1].support_sets = [["r0", "r1", "r2"]]
    audit.grounding[-1].citations.insert(0, deepcopy(audit.grounding[0].citations[0]))
    validation = assess(draft, steps, audit)
    validation["integration"] = assess_integration(draft, steps, audit, validation)
    validation["audit"]["identity_changes_answer"] = True
    validation["audit"]["identity_necessity_explanation"] = (
        "Fixture: resolving the target distinction is required by the public question."
    )
    return brief_for(draft).model_dump(), draft, steps, validation


def test_mode_is_optional_and_rejects_incompatible_configuration():
    assert RunRequest(research_scope="scope").orchestration_mode == "general"
    for changes in [{"research_mode": "open"}, {"composition_mode": "evidence_graph"}]:
        with pytest.raises(ValidationError):
            RunRequest(research_scope="scope", orchestration_mode="identity_evidence", **changes)


def test_information_needs_are_ordered_and_identity_is_required():
    brief, *_ = linked_case()
    brief["aspects"][1]["depends_on"] = []
    with pytest.raises(ValidationError):
        IdentityBrief.model_validate(brief)
    brief, *_ = linked_case()
    brief["aspects"].reverse()
    with pytest.raises(ValidationError):
        IdentityBrief.model_validate(brief)


def test_actual_contributions_qualify_and_provider_can_be_substituted():
    brief, draft, steps, validation = linked_case()
    assert contribution_report(brief, draft, steps, validation)["eligible"]
    steps[0]["source_id"] = "hgnc"
    assert contribution_report(brief, draft, steps, validation)["eligible"]
    steps[1]["source_id"] = "pubtator"
    assert contribution_report(brief, draft, steps, validation)["eligible"]


def test_unused_source_calls_or_unverified_quotes_do_not_qualify():
    brief, draft, steps, validation = linked_case()
    unused = deepcopy(steps[0])
    unused["local_id"] = "unused"
    steps[0]["source_id"] = "pubmed"
    assert not contribution_report(brief, draft, steps + [unused], validation)["eligible"]
    brief, draft, steps, validation = linked_case()
    validation["integration"]["verified_citations"] = [
        c for c in validation["integration"]["verified_citations"] if c["step_id"] != "r0"
    ]
    assert not contribution_report(brief, draft, steps, validation)["eligible"]


def test_identity_must_help_joint_requirement():
    brief, draft, steps, validation = linked_case()
    validation["integration"]["joint_requirements"][0]["aspect_ids"] = ["outcome", "constraint"]
    assert not contribution_report(brief, draft, steps, validation)["eligible"]


def test_private_identity_obligation_does_not_override_public_question_relevance():
    brief, draft, steps, validation = linked_case()
    validation["audit"]["identity_changes_answer"] = False
    assert not contribution_report(brief, draft, steps, validation)["eligible"]


def test_official_context_cannot_be_an_unconnected_appendix():
    brief, draft, steps, validation = linked_case()
    joint = validation["integration"]["joint_requirements"][0]
    joint["aspect_ids"] = ["mechanism", "outcome"]
    joint["support_sets"] = [["r0", "r1"]]
    assert not contribution_report(brief, draft, steps, validation)["eligible"]
    validation["integration"]["joint_requirements"].append(
        {"aspect_ids": ["outcome", "constraint"], "support_sets": [["r1", "r2"]]}
    )
    assert contribution_report(brief, draft, steps, validation)["eligible"]


def test_linked_question_requires_explicit_information_need_mapping():
    _, draft, _, _ = linked_case()
    payload = draft.model_dump(exclude={"reference_plan", "alternative_plans"})
    assert LinkedQuestion.model_validate(payload)
    payload["requirements"][0]["aspect_ids"] = []
    with pytest.raises(ValidationError):
        LinkedQuestion.model_validate(payload)


def test_supported_identity_audit_rows_cannot_silently_omit_citations():
    with pytest.raises(ValidationError):
        LinkedGrounding(requirement_id="need", supported=True, support_sets=[["s1"]])
    assert LinkedGrounding(requirement_id="need", supported=False)


def test_structured_identity_fields_are_evidence_but_search_titles_are_not():
    step = step_for(
        Action(step_id="identity", capability_id="external.records.lookup", source_id="hgnc"),
        {"records": [{"hgnc_id": "HGNC:7132", "symbol": "KMT2A", "alias_symbol": ["MLL"], "entrez_id": 4297}]},
    )
    assert evidence_units(step)
    assert "4297" in citation_options([step])[0]["quote"]
    step["source_id"] = "pubmed"
    assert not evidence_units(step)


def test_semantic_supervision_and_future_observations_are_not_planner_input():
    _, draft, steps, _ = linked_case()
    sample = {
        "question": draft.question,
        "public_context": {},
        "catalog_views": {},
        "environment": {},
        "reference_plan": [a.model_dump() for a in draft.reference_plan],
        "steps": steps,
        "collection": "core",
        "semantic_task": {"secret": "future needs"},
    }
    views = learning_views(sample)
    first = materialize_input(sample, views["state_to_action"][0])
    assert "semantic_task" not in first and first["observations"] == []
    second = materialize_input(sample, views["state_to_action"][1])
    assert [s["step_id"] for s in second["observations"]] == ["r0"]


def test_hgnc_search_fetch_share_identity_and_bind_observed_locator():
    search = Action(
        step_id="search", capability_id="external.records.search", source_id="hgnc", semantic_args={"query": "KMT2A"}
    )
    lookup = Action(
        step_id="lookup", capability_id="external.records.lookup", source_id="hgnc", semantic_args={"id": "HGNC:7132"}
    )
    steps = [
        step_for(search, {"records": [{"hgnc_id": "HGNC:7132", "symbol": "KMT2A", "score": 10}]}),
        step_for(lookup, {"records": [{"hgnc_id": "HGNC:7132", "symbol": "KMT2A", "alias_symbol": ["MLL"]}]}),
    ]
    identities = material_identities(steps)
    assert len({u["id"] for step in steps for u in evidence_units(step, identities)}) == 1
    _, draft, _, _ = linked_case()
    draft.requirements = [draft.requirements[0].model_copy(update={"evidence_steps": ["lookup"]})]
    compiled = compile_evidence_plan(draft, steps)
    assert [a.step_id for a in compiled.reference_plan] == ["search", "lookup"]
    assert compiled.reference_plan[1].semantic_args["id"] == {"from_step": "search", "path": ["records", 0, "hgnc_id"]}


def test_identity_lookup_requires_public_or_observed_id():
    action = Action(
        step_id="gene", capability_id="external.records.lookup", source_id="ncbi_gene", semantic_args={"id": "4297"}
    )
    assert identity_locator_issues([action], [], "KMT2A research")
    assert not identity_locator_issues([action], [], "Gene ID 4297 research")
    previous = step_for(action, {"records": [{"id": "4297"}]})
    assert not identity_locator_issues([action], [previous], "KMT2A research")
    previous["source_id"] = "pubmed"
    assert identity_locator_issues([action], [previous], "KMT2A research")
    assert identity_locator_issues([action.model_copy(update={"source_id": None})], [], "KMT2A research")
    assert identity_locator_issues([action.model_copy(update={"semantic_args": {"id": "4"}})], [], "KMT2A since 2024")
