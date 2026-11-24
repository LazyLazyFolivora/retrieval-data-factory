from copy import deepcopy

from factory.contracts import (
    Action,
    EvidenceCitation,
    Grounding,
    QuestionDraft,
    Requirement,
    ResearchAspect,
    TrajectoryAudit,
)
from factory.synthesis import (
    assess_integration,
    citation_options,
    evidence_units,
    material_identities,
    quote_matches,
    resolve_citations,
)
from factory.validation import assess
from test_trajectory import step_for


def test_excerpts_with_explicit_omissions_preserve_exact_words_and_order():
    text = "The treatment improved a recorded outcome. Further observations qualify applicability. Safety findings limit use."
    assert quote_matches("The treatment improved a recorded outcome... Safety findings limit use.", text)
    assert not quote_matches("Safety findings limit use... The treatment improved a recorded outcome.", text)
    assert not quote_matches("The treatment improved all outcomes... Safety findings limit use.", text)
    assert not quote_matches("The...use.", text)


def test_citation_cannot_wrap_from_json_representation_back_to_plain_text():
    draft, steps, audit = integrated_case()
    steps[0]["observation"]["records"][0]["abstract"] = "First finding from study. Second finding from study."
    audit.grounding[0].citations[0].quote = "Second finding from study...First finding from study."
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"]


def test_graph_paths_and_common_neighbor_witnesses_reuse_edge_identity():
    edge = {"record_id": "primekg:edge:42", "relation": "associated_with", "head": {"name": "A"}, "tail": {"name": "B"}}
    steps = [
        step_for(
            Action(step_id="path", capability_id="graph.paths", source_id="primekg", semantic_args={}),
            {"paths": [[edge]]},
        ),
        step_for(
            Action(step_id="common", capability_id="graph.common_neighbors", source_id="primekg", semantic_args={}),
            {"candidates": [{"witnesses": [edge]}]},
        ),
        step_for(
            Action(step_id="neighbor", capability_id="graph.neighbors", source_id="primekg", semantic_args={}),
            {"records": [edge]},
        ),
    ]
    identities = material_identities(steps)
    assert len({unit["id"] for step in steps for unit in evidence_units(step, identities)}) == 1
    assert all(evidence_units(step, identities) for step in steps)


def test_fda_studies_and_contraindications_are_substantive_content():
    step = step_for(
        Action(step_id="label", capability_id="external.records.lookup", source_id="fda_labels", semantic_args={}),
        {
            "records": [
                {
                    "id": "label-1",
                    "clinical_studies": ["Observed trial result."],
                    "contraindications": ["A recorded restriction."],
                }
            ]
        },
    )
    unit = evidence_units(step)[0]
    assert any(quote_matches("A recorded restriction.", text) for text in unit["texts"])


def test_selected_excerpt_ids_resolve_to_original_text_without_model_transcription():
    draft, steps, audit = integrated_case()
    options = citation_options(steps)
    by_step = {option["step_id"]: option for option in options}
    for row in audit.grounding:
        for citation in row.citations:
            citation.quote_id = by_step[citation.step_id]["quote_id"]
            citation.quote = ""
    resolved = resolve_citations(audit, options)
    result = assess_integration(draft, steps, resolved, assess(draft, steps, resolved))
    assert result["eligible"]
    assert not audit.grounding[0].citations[0].quote  # Original model record is immutable.
    resolved.grounding[0].citations[0].quote_id = by_step["r1"]["quote_id"]
    invalid = resolve_citations(resolved, options)
    assert not invalid.grounding[0].citations[0].quote
    assert not assess_integration(draft, steps, invalid, assess(draft, steps, invalid))["eligible"]
    assert not quote_matches("", "Actual source text")


def integrated_case():
    aspects = [
        ResearchAspect(aspect_id=a, label=a + " evidence", inquiry="Investigate the " + a + " aspect")
        for a in ["mechanism", "outcome", "constraint"]
    ]
    texts = [
        "Mechanism evidence from an experiment.",
        "Outcome evidence from a different study.",
        "Applicability constraint from a registry.",
    ]
    actions = [
        Action(
            step_id=f"r{i}",
            capability_id="external.documents.search",
            source_id="europe_pmc",
            semantic_args={"query": a.label},
        )
        for i, a in enumerate(aspects)
    ]
    steps = [
        step_for(action, {"records": [{"id": str(i + 100), "pmid": str(i + 100), "abstract": text}]})
        for i, (action, text) in enumerate(zip(actions, texts, strict=True))
    ]
    requirements = [
        Requirement(
            requirement_id=a.aspect_id, description=a.inquiry, aspect_ids=[a.aspect_id], evidence_steps=[f"r{i}"]
        )
        for i, a in enumerate(aspects)
    ]
    requirements.append(
        Requirement(
            requirement_id="joint",
            description="Explain how the constraint qualifies the outcome.",
            aspect_ids=["outcome", "constraint"],
            evidence_steps=["r1", "r2"],
        )
    )
    draft = QuestionDraft(
        question="How do mechanism and observed outcome inform applicability under the recorded constraint?",
        reference_answer="A bounded synthesis of three independent records.",
        task_type="evidence_synthesis",
        aspects=aspects,
        integration_goal="Qualify the observed benefit using mechanism and applicability.",
        requirements=requirements,
        reference_plan=actions,
    )
    grounding = [
        Grounding(
            requirement_id=a.aspect_id,
            supported=True,
            support_sets=[[f"r{i}"]],
            citations=[EvidenceCitation(step_id=f"r{i}", quote=texts[i])],
        )
        for i, a in enumerate(aspects)
    ]
    grounding.append(
        Grounding(
            requirement_id="joint",
            supported=True,
            support_sets=[["r1", "r2"]],
            citations=[EvidenceCitation(step_id=f"r{i}", quote=texts[i]) for i in [1, 2]],
        )
    )
    audit = TrajectoryAudit(
        task_clear=True,
        sufficient=True,
        parameters_public=True,
        grounding=grounding,
        integration_coherent=True,
        integration_explanation="The constraint changes interpretation of the outcome.",
    )
    return draft, steps, audit


def test_three_complementary_aspects_with_joint_evidence_are_integrative():
    draft, steps, audit = integrated_case()
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert result["eligible"] and result["independent_aspects"] == 3
    assert result["material_count"] == 3 and result["joint_requirements"][0]["requirement_id"] == "joint"


def test_repeated_reads_of_one_paper_cannot_fake_distinct_aspects():
    draft, steps, audit = integrated_case()
    for step in steps:
        step["observation"]["records"][0]["pmid"] = "same-paper"
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and result["independent_aspects"] == 1


def test_hallucinated_quote_cannot_support_integration():
    draft, steps, audit = integrated_case()
    audit.grounding[0].citations[0].quote = "An invented statement which was never observed."
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and result["independent_aspects"] == 2
    assert any("quote not found" in error for error in result["issues"])


def test_three_independent_subquestions_need_a_real_joint_requirement():
    draft, steps, audit = integrated_case()
    draft.requirements.pop()
    audit.grounding.pop()
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and not result["joint_requirements"]


def test_metadata_and_relabelled_generic_synthesis_are_not_three_aspects():
    draft, steps, audit = integrated_case()
    metadata = deepcopy(steps[0])
    metadata["observation"] = {"records": [{"id": "100", "title": "A title is not a finding."}]}
    assert evidence_units(metadata) == []
    draft.requirements = draft.requirements[-1:]
    audit.grounding = audit.grounding[-1:]
    draft.requirements[0].aspect_ids = ["mechanism", "outcome", "constraint"]
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and result["independent_aspects"] == 0


def test_pmid_pmcid_and_doi_views_of_the_same_article_are_one_material():
    draft, steps, audit = integrated_case()
    steps[0]["observation"]["records"][0].update(pmid="123", pmcid="PMC456", doi="10.1234/article")
    steps[1]["source_id"] = "europe_pmc"
    steps[1]["observation"]["records"][0] = {"record_id": "pmcid:PMC456", "text": audit.grounding[1].citations[0].quote}
    steps[2]["source_id"] = "doi_fulltext"
    steps[2]["observation"]["records"][0] = {
        "doi": "https://doi.org/10.1234/ARTICLE",
        "text": audit.grounding[2].citations[0].quote,
    }
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and result["material_count"] == 1


def test_title_quotes_are_not_evidence_even_when_an_abstract_is_present():
    draft, steps, audit = integrated_case()
    for i, step in enumerate(steps):
        step["observation"]["records"][0]["title"] = audit.grounding[i].citations[0].quote
        step["observation"]["records"][0]["abstract"] = "Content unrelated to the quoted title."
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and result["independent_aspects"] == 0


def test_joint_support_must_cover_the_aspects_it_claims_to_combine():
    draft, steps, audit = integrated_case()
    audit.grounding[-1].support_sets = [["r0", "r1"]]
    audit.grounding[-1].citations = [audit.grounding[i].citations[0] for i in [0, 1]]
    result = assess_integration(draft, steps, audit, assess(draft, steps, audit))
    assert not result["eligible"] and not result["joint_requirements"]
