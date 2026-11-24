import pytest
from factory.contracts import Action, Condition, EvidenceQuestion, Requirement
from factory.evidence_plan import compile_evidence_plan
from factory.sources.registry import resolve_refs
from factory.validation import private_locator_issues
from test_trajectory import step_for


def evidence_question(step_id):
    return EvidenceQuestion(
        question="What mechanisms explain the response of EGFR-mutant cancer?",
        reference_answer="The recorded experiment supports a qualified explanation.",
        task_type="evidence_synthesis",
        requirements=[
            Requirement(requirement_id="mechanism", description="Mechanistic evidence", evidence_steps=[step_id])
        ],
    )


def test_reuses_exact_query_and_nonfirst_discovered_record():
    search = Action(
        step_id="find",
        capability_id="external.documents.search",
        source_id="pubmed",
        semantic_args={"query": "EGFR resistance", "limit": 3},
    )
    read = Action(
        step_id="read", capability_id="external.documents.read", source_id="pubmed", semantic_args={"id": "27633186"}
    )
    metadata = {"records": [{"id": "11111111", "title": "Other"}, {"id": "27633186", "title": "Selected"}]}
    history = [
        step_for(search, metadata),
        step_for(read, {"records": [{"id": "27633186", "abstract": "Observed mechanistic evidence."}]}),
    ]
    draft = compile_evidence_plan(evidence_question("read"), history)
    assert draft.reference_plan[0] == search
    assert draft.reference_plan[1].semantic_args == {"id": {"from_step": "find", "path": ["records", 1, "id"]}}
    assert resolve_refs(draft.reference_plan[1].semantic_args, {"find": metadata}) == read.semantic_args
    assert not private_locator_issues(draft)


def test_unobserved_metadata_or_failed_evidence_cannot_be_selected():
    action = Action(
        step_id="find", capability_id="external.documents.search", source_id="pubmed", semantic_args={"query": "EGFR"}
    )
    for history in [
        [],
        [step_for(action, {"records": [{"id": "1", "title": "Only title"}]})],
        [step_for(action, {"text": "Unavailable result"}, "failed")],
    ]:
        with pytest.raises(ValueError, match="actual content-bearing"):
            compile_evidence_plan(evidence_question("find"), history)


def test_private_locator_is_not_bound_to_future_or_other_provider_results():
    read = Action(
        step_id="read", capability_id="external.documents.read", source_id="pubmed", semantic_args={"id": "27633186"}
    )
    wrong = Action(
        step_id="other", capability_id="external.records.search", source_id="ncbi_gene", semantic_args={"query": "EGFR"}
    )
    future = Action(
        step_id="future", capability_id="external.documents.search", source_id="pubmed", semantic_args={"query": "EGFR"}
    )
    history = [
        step_for(wrong, {"records": [{"id": "27633186"}]}),
        step_for(read, {"records": [{"id": "27633186", "abstract": "Observed mechanistic evidence."}]}),
        step_for(future, {"records": [{"id": "27633186"}]}),
    ]
    draft = compile_evidence_plan(evidence_question("read"), history)
    assert len(draft.reference_plan) == 1
    assert private_locator_issues(draft)


def test_selected_observation_keeps_transitive_argument_dependencies():
    find = Action(step_id="find", capability_id="graph.resolve", source_id="primekg", semantic_args={"name": "EGFR"})
    neighbor = Action(
        step_id="neighbors",
        capability_id="graph.neighbors",
        source_id="primekg",
        semantic_args={"entity_ref": {"from_step": "find", "path": ["candidates", 0, "entity_ref"]}},
    )
    read = Action(
        step_id="relation",
        capability_id="graph.neighbors",
        source_id="primekg",
        semantic_args={"entity_ref": {"from_step": "neighbors", "path": ["records", 0, "entity_ref"]}},
    )
    history = [
        step_for(find, {"candidates": [{"entity_ref": "primekg:1"}]}),
        step_for(neighbor, {"records": [{"entity_ref": "primekg:2", "relation": "interacts"}]}),
        step_for(read, {"records": [{"relation": "associated_with", "head": "A", "tail": "B"}]}),
    ]
    draft = compile_evidence_plan(evidence_question("relation"), history)
    assert [a.step_id for a in draft.reference_plan] == ["find", "neighbors", "relation"]


def test_graph_literal_entity_and_explicit_global_pmid_bind_to_prior_returns():
    for source, key, value, record_key, producer_source in [
        ("primekg", "entity", "primekg:gene:1", "entity_ref", "primekg"),
        ("pubtator", "id", "27633186", "pmid", "pubmed"),
    ]:
        find = Action(
            step_id="find",
            capability_id="graph.resolve" if source == "primekg" else "external.documents.search",
            source_id=producer_source,
            semantic_args={"name": "EGFR"},
        )
        read = Action(
            step_id="read",
            capability_id="graph.neighbors" if source == "primekg" else "external.documents.read",
            source_id=source,
            semantic_args={key: value},
        )
        history = [
            step_for(find, {"records": [{record_key: value}]}),
            step_for(read, {"text": "Observed actual evidence content."}),
        ]
        draft = compile_evidence_plan(evidence_question("read"), history)
        assert len(draft.reference_plan) == 2
        assert draft.reference_plan[1].semantic_args[key] == {"from_step": "find", "path": ["records", 0, record_key]}


def test_empty_result_needed_by_successful_fallback_is_preserved():
    find = Action(
        step_id="find",
        capability_id="external.documents.search",
        source_id="europe_pmc",
        semantic_args={"query": "Narrow query"},
    )
    fallback = Action(
        step_id="fallback",
        capability_id="external.documents.search",
        source_id="europe_pmc",
        semantic_args={"query": "Broader query"},
        condition=Condition(from_step="find", path=["records"], operator="empty"),
    )
    history = [
        step_for(find, {"records": []}, "empty"),
        step_for(fallback, {"records": [{"abstract": "Evidence from broader query."}]}),
    ]
    draft = compile_evidence_plan(evidence_question("fallback"), history)
    assert [a.step_id for a in draft.reference_plan] == ["find", "fallback"]
