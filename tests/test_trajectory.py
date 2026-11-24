import json
import zipfile

from factory.contracts import Action, ExportRequest, Grounding, QuestionDraft, Requirement, RunRequest, TrajectoryAudit
from factory.exporter import export_dataset, learning_views, materialize_input
from factory.store import digest
from factory.validation import assess, private_locator_issues


def draft_for(actions):
    return QuestionDraft(
        question="How do mechanisms A and B differ in the observed evidence?",
        reference_answer="A and B have distinct recorded effects.",
        task_type="comparison",
        reference_plan=actions,
        requirements=[
            Requirement(requirement_id="q1", description="Mechanism A", evidence_steps=["r1"]),
            Requirement(requirement_id="q2", description="Mechanism B", evidence_steps=["r2"]),
        ],
    )


def step_for(action, observation, status="succeeded", **extra):
    return {
        "id": action.step_id + ":success",
        "local_id": action.step_id,
        "status": status,
        "action": action.model_dump(),
        "capability_id": action.capability_id,
        "source_id": action.source_id or "fixture",
        "args_template": action.semantic_args,
        "args_resolved": action.semantic_args,
        "observation": observation,
        "depends_on": action.depends_on,
        **extra,
    }


def test_declared_dependency_cannot_make_redundant_step_necessary():
    actions = [
        Action(step_id="r1", capability_id="external.documents.search", semantic_args={"query": "A"}),
        Action(
            step_id="r2", capability_id="external.documents.search", semantic_args={"query": "B"}, depends_on=["r1"]
        ),
    ]
    steps = [step_for(a, {"records": []}) for a in actions]
    audit = TrajectoryAudit(
        task_clear=True,
        sufficient=True,
        parameters_public=True,
        grounding=[Grounding(requirement_id=q, supported=True, support_sets=[["r2"]]) for q in ["q1", "q2"]],
    )
    result = assess(draft_for(actions), steps, audit)
    assert result["pruned_steps"] == ["r1"]
    assert result["normalized_plan"][0]["depends_on"] == []
    assert not result["planning_eligible"]


def test_true_id_dependency_survives_and_latest_attempt_selected():
    actions = [
        Action(step_id="r1", capability_id="external.documents.search", semantic_args={"query": "A"}),
        Action(
            step_id="r2",
            capability_id="external.documents.read",
            semantic_args={"id": {"from_step": "r1", "path": ["records", 0, "id"]}},
        ),
    ]
    steps = [
        step_for(actions[0], {"records": [{"id": "12345678"}]}),
        step_for(actions[1], {}, "failed", id="old-failure"),
        step_for(actions[1], {"abstract": "A and B"}, args_resolved={"id": "12345678"}),
    ]
    audit = TrajectoryAudit(
        task_clear=True,
        sufficient=True,
        parameters_public=True,
        grounding=[Grounding(requirement_id=q, supported=True, support_sets=[["r2"]]) for q in ["q1", "q2"]],
    )
    result = assess(draft_for(actions), steps, audit)
    assert result["planning_eligible"]
    assert result["retained_execution_ids"] == ["r1:success", "r2:success"]
    assert result["necessity"][0]["execution_necessary"]
    assert not result["evidence_compositional"]


def test_context_read_requires_its_producer():
    actions = [
        Action(step_id="r1", capability_id="external.documents.search", semantic_args={"query": "A"}),
        Action(step_id="r2", capability_id="context.read", semantic_args={"step_id": "r1"}),
    ]
    steps = [
        step_for(actions[0], {"records": [{"abstract": "A and B"}]}),
        step_for(actions[1], {"text": "A and B"}, material_dependencies=["r1"]),
    ]
    audit = TrajectoryAudit(
        task_clear=True,
        sufficient=True,
        parameters_public=True,
        grounding=[Grounding(requirement_id=q, supported=True, support_sets=[["r2"]]) for q in ["q1", "q2"]],
    )
    result = assess(draft_for(actions), steps, audit)
    assert result["retained_step_ids"] == ["r1", "r2"]
    assert not result["planning_eligible"]


def test_hidden_document_locator_blocked_even_if_model_says_public():
    actions = [Action(step_id="r1", capability_id="external.documents.read", semantic_args={"id": "36849494"})]
    draft = draft_for(actions)
    assert private_locator_issues(draft)
    assert not private_locator_issues(draft.model_copy(update={"question": draft.question + " Use PMID 36849494."}))


def test_public_date_range_is_not_a_hidden_uid():
    action = Action(
        step_id="r1",
        capability_id="external.documents.search",
        semantic_args={"query": "EGFR AND 20160101:20261231[dp]"},
    )
    draft = draft_for([action]).model_copy(
        update={"question": "Compare EGFR evidence published from 2016 through 2026."}
    )
    assert not private_locator_issues(draft)
    action.semantic_args = {"query": "20261231[uid]"}
    assert private_locator_issues(draft)


def test_one_flat_alternative_is_normalized_without_dropping_actions():
    actions = [
        Action(step_id="r1", capability_id="external.documents.search", semantic_args={"query": "A"}),
        Action(step_id="r2", capability_id="external.documents.search", semantic_args={"query": "B"}),
    ]
    value = draft_for(actions).model_dump()
    value["alternative_plans"] = [a.model_dump() for a in actions]
    parsed = QuestionDraft.model_validate(value)
    assert len(parsed.alternative_plans) == 1
    assert parsed.alternative_plans[0] == actions


def test_export_shared_history_no_answer_leak_and_alternative_material(store):
    run = store.create_run(RunRequest(research_scope="Export integration fixture"), status="checked")
    actions = [
        Action(step_id="r1", capability_id="external.documents.search", semantic_args={"query": "A"}),
        Action(step_id="r2", capability_id="external.documents.search", semantic_args={"query": "B"}),
    ]
    steps = [step_for(a, {"records": [{"value": a.step_id}]}) for a in actions]
    raw = store.put({"alternative": "raw document"})
    sample = {
        "sample_id": "test_sample",
        "task_group_id": "test_group",
        "fingerprint": digest("export"),
        "collection": "core",
        "status": "accepted",
        "question": "Compare A and B",
        "public_context": {},
        "reference_answer": "PRIVATE ANSWER",
        "reference_plan": [a.model_dump() for a in actions],
        "steps": steps,
        "catalog_views": {"all": []},
        "environment": {},
        "alternatives": [{"steps": [{"raw_refs": [raw]}]}],
    }
    store.save_sample(run["id"], sample)
    filtered = export_dataset(store, ExportRequest(languages=["en"], integrative_only=True))
    assert filtered["independent_samples"] == 0 and filtered["excluded"]["not_integrative"] == 1
    empty = export_dataset(store, ExportRequest())
    assert empty["independent_samples"] == 0 and empty["excluded"]["translation_pending"] == 1
    store.set_translation(
        "test_sample", {"question": "比较 A 和 B", "reference_answer": "中文回答", "public_context": {}}
    )
    result = export_dataset(store, ExportRequest())
    assert result["independent_samples"] == 1 and result["files"] == {"dataset.jsonl": 1, "dataset.zh.jsonl": 1}
    with zipfile.ZipFile(store.root / "exports" / result["export_id"] / "dataset.zip") as archive:
        assert "evidence/" + raw + ".json" in archive.namelist()
        en = json.loads(archive.read("dataset.jsonl"))
        zh = json.loads(archive.read("dataset.zh.jsonl"))
        assert en["split"] == zh["split"] and en["sample_id"] == zh["sample_id"]
    transitions = learning_views(sample)["state_to_action"]
    public = materialize_input(sample, transitions[1])
    assert "reference_answer" not in public
    assert [o["step_id"] for o in public["observations"]] == ["r1"]
    assert transitions[0]["input"]["observation_step_ids"] == []
