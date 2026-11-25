from copy import deepcopy

from factory.contracts import Action, ExportRequest, RunRequest
from factory.exporter import export_dataset, learning_views, materialize_input
from factory.store import digest
from factory.training_handoff import assess_handoff, qualifications, route_fingerprint, trajectory_lineage
from test_trajectory import step_for


def validated():
    blueprint = {"retrieval_unknowns": [{"requirement_id": "r"}]}
    validation = {
        "planning_eligible": True,
        "sufficiency": True,
        "integration": {"eligible": True},
        "audit": {
            "integration_coherent": True, "integration_explanation": "Distinct evidence supports the comparison",
            "grounding": [{"requirement_id": "r"}],
            "unknown_checks": [
                {
                    "requirement_id": "r",
                    "requested_by_question": True, "answer_given_in_question": False,
                    "covered": True,
                    "explanation": "Observed and requested",
                }
            ],
        },
    }
    return blueprint, validation


def test_missing_checks_are_unassessed_and_not_qualified():
    blueprint, validation = validated()
    validation["audit"]["unknown_checks"] = []
    validation["audit"]["integration_coherent"] = None
    validation["handoff"] = assess_handoff(blueprint, validation)
    assert validation["handoff"]["status"] == "not_assessed"
    result = qualifications({"validation": validation, "answer_supervision_eligible": True})
    assert not result["planner_supervision"]
    assert result["answer_supervision"]


def test_given_answer_or_missing_detail_prevents_planner_qualification():
    for field in ["requested_by_question", "covered"]:
        blueprint, validation = validated()
        validation["audit"]["unknown_checks"][0][field] = False
        validation["handoff"] = assess_handoff(blueprint, validation)
        assert validation["handoff"]["status"] == "assessed"
        assert not qualifications({"validation": validation})["planner_supervision"]


def test_complete_assessment_and_real_integration_are_both_needed():
    blueprint, validation = validated()
    validation["handoff"] = assess_handoff(blueprint, validation)
    assert qualifications({"validation": validation})["planner_supervision"]
    validation["integration"]["eligible"] = False
    assert not qualifications({"validation": validation})["planner_supervision"]
    validation["audit"]["unknown_checks"] *= 2
    assert not assess_handoff(blueprint, validation)["eligible"]


def test_lineage_is_private_and_does_not_rewrite_research():
    action = Action(step_id="s1", capability_id="external.documents.search", semantic_args={"query": "public"})
    step = step_for(action, {"records": [{"id": "1", "text": "observed"}]})
    history = [step, {**deepcopy(step), "local_id": "exploration"}]
    before = deepcopy(history)
    lineage = trajectory_lineage(history, [step], [action.model_dump()])
    assert lineage["omitted_construction_step_ids"] == ["exploration"]
    sample = {
        "question": "Public",
        "public_context": {},
        "catalog_views": {},
        "environment": {},
        "collection": "core",
        "steps": [step],
        "reference_plan": [action.model_dump()],
        "trajectory_lineage": lineage,
        "semantic_task": {"secret": "construction answer"},
    }
    public = materialize_input(sample, learning_views(sample)["state_to_action"][0])
    assert set(public) == {"question", "public_context", "catalog_views", "environment", "observations"}
    assert history == before


def test_export_groups_variants_and_separates_explicit_qualifications(store):
    import json

    run = store.create_run(RunRequest(research_scope="Training export fixture"), status="checked")
    action = Action(step_id="s1", capability_id="external.documents.search", semantic_args={"query": "public"})
    sample = {
        "sample_id": "old",
        "task_group_id": "group",
        "fingerprint": digest("old"),
        "collection": "core",
        "status": "accepted",
        "question": "Old wording", "requirements": [{"description": "Establish the comparison"}],
        "public_context": {},
        "reference_answer": "answer",
        "reference_plan": [action.model_dump()],
        "steps": [step_for(action, {"records": []})],
        "catalog_views": {},
        "environment": {},
    }
    store.save_sample(run["id"], sample)
    sample = {
        **sample,
        "sample_id": "new",
        "fingerprint": digest("new"),
        "question": "New wording",
        "training_qualification": {"planner_supervision": True, "answer_supervision": False},
    }
    store.save_sample(run["id"], sample)
    request = ExportRequest(languages=["en"], include_evidence=False)
    result = export_dataset(store, request)
    assert result["independent_samples"] == result["sample_variants"] == 1
    assert result["excluded"]["task_variant"] == 1
    data = (store.root / "exports" / result["export_id"] / "dataset.jsonl").read_text()
    assert json.loads(data)["sample_id"] == "new"
    variants = export_dataset(store, request.model_copy(update={"include_task_variants": True}))
    assert variants["independent_samples"] == 1 and variants["sample_variants"] == 2
    rows = [
        json.loads(line)
        for line in (store.root / "exports" / variants["export_id"] / "dataset.jsonl").read_text().splitlines()
    ]
    assert sum(r["training_weight"] for r in rows) == 1
    assert len({r["split"] for r in rows}) == 1
    planner = export_dataset(store, request.model_copy(update={"training_purpose": "planner"}))
    assert planner["sample_variants"] == 1 and planner["excluded"]["not_qualified_for_planner"] == 1


def test_exact_route_identity_ignores_labels_not_arguments():
    a = Action(step_id="s1", capability_id="external.documents.search", semantic_args={"query": "public"}).model_dump()
    renamed = {**a, "step_id": "other", "information_need": "different explanation"}
    assert route_fingerprint([a]) == route_fingerprint([renamed])
    renamed["semantic_args"] = {"query": "different"}
    assert route_fingerprint([a]) != route_fingerprint([renamed])


def test_route_identity_normalizes_context_read_pointer():
    source = Action(step_id="s", capability_id="external.documents.search", semantic_args={"query": "public"}).model_dump()
    read = Action(step_id="v", capability_id="context.read", semantic_args={"step_id": "s"}).model_dump()
    assert route_fingerprint([source, read]) == route_fingerprint([
        {**source, "step_id": "renamed"}, {**read, "step_id": "view", "semantic_args": {"step_id": "renamed"}}
    ])


def test_public_answer_leak_requires_quote_from_question_not_evidence():
    blueprint, validation = validated()
    check = validation["audit"]["unknown_checks"][0]
    check.update(answer_given_in_question=True, public_answer_quote="X acts via Y")
    report = assess_handoff(blueprint, validation, "Given X acts via Y, compare its effects.")
    assert report["status"] == "assessed" and not report["eligible"]
    report = assess_handoff(blueprint, validation, "Which pathway mediates X?")
    assert report["status"] == "not_assessed" and not report["eligible"]


def test_empty_integration_explanation_is_unassessed():
    blueprint, validation = validated()
    validation["audit"]["integration_explanation"] = ""
    assert assess_handoff(blueprint, validation)["status"] == "not_assessed"


def test_two_supporting_steps_do_not_automatically_make_a_joint_requirement():
    blueprint, validation = validated()
    blueprint["retrieval_unknowns"][0]["evidence_steps"] = ["a", "b"]
    validation["audit"]["grounding"].append({"requirement_id": "omitted", "support_sets": [["a", "b"]]})
    assert not assess_handoff(blueprint, validation)["eligible"]
    validation["integration"]["joint_requirements"] = [{"requirement_id": "omitted"}]
    assert assess_handoff(blueprint, validation)["eligible"]


def test_same_evidence_different_requirements_are_not_deleted():
    from factory.training_handoff import task_variant_key

    action = Action(step_id="s", capability_id="external.documents.search", semantic_args={"query": "public"}).model_dump()
    sample = {"sample_id": "a", "task_group_id": "same-material", "reference_plan": [action],
              "requirements": [{"description": "Compare trial populations"}]}
    different = {**sample, "sample_id": "b", "requirements": [{"description": "Compare observed outcomes"}]}
    rewrite = {**sample, "sample_id": "c", "question": "Another wording"}
    assert task_variant_key(sample) != task_variant_key(different)
    assert task_variant_key(sample) == task_variant_key(rewrite)
    assert task_variant_key(sample) != task_variant_key({**sample, "task_group_id": "different-materials"})
