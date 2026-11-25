from copy import deepcopy

import pytest
from factory.contracts import Action
from factory.plan_recovery import recover_plan


def search(step_id="search", query="gene"):
    return Action(
        step_id=step_id, capability_id="external.documents.search", source_id="pubmed", semantic_args={"query": query}
    )


def history(action, status="succeeded"):
    return [
        {"local_id": action.step_id, "status": status, "action": action.model_dump(), "observation": {"records": []}}
    ]


def test_reuses_observation_and_rebinds_new_plan_references():
    prior = history(search())
    before = deepcopy(prior)
    read = Action(
        step_id="read",
        capability_id="external.documents.read",
        source_id="pubmed",
        semantic_args={"id": {"from_step": "again", "path": ["records", 0, "id"]}},
        depends_on=["again"],
    )
    result = recover_plan([search("again"), read], prior, 3)
    assert result.reused == {"again": "search"}
    assert len(result.actions) == 1
    assert result.actions[0].semantic_args["id"]["from_step"] == "search"
    assert result.actions[0].depends_on == ["search"]
    assert prior == before


def test_conflicting_unreferenced_id_gets_new_identity_without_overwrite():
    result = recover_plan([search(query="different")], history(search()), 4)
    assert result.actions[0].step_id == "search_r4_0"
    assert result.renamed == {"search": "search_r4_0"}


def test_conflicting_referenced_id_is_not_silently_rebound():
    read = Action(
        step_id="read",
        capability_id="external.documents.read",
        semantic_args={"id": {"from_step": "search", "path": ["records", 0, "id"]}},
    )
    with pytest.raises(ValueError, match="ambiguous"):
        recover_plan([search(query="different"), read], history(search()), 4)


def test_empty_result_is_reused_but_failed_call_is_not():
    assert not recover_plan([search()], history(search(), "empty"), 1).actions
    assert recover_plan([search()], history(search(), "failed"), 1).actions[0].step_id != "search"


def test_matching_another_call_does_not_hide_ambiguous_collision():
    prior = history(search()) + history(search("other", "different"))
    read = Action(step_id="read", capability_id="context.read", semantic_args={"step_id": "search"})
    with pytest.raises(ValueError, match="ambiguous"):
        recover_plan([search(query="different"), read], prior, 2)


def test_reuse_is_independent_of_valid_dag_array_order():
    read = Action(
        step_id="read",
        capability_id="external.documents.read",
        semantic_args={"id": {"from_step": "search", "path": ["records", 0, "id"]}},
    )
    prior = history(search()) + history(read)
    changed = read.model_copy(update={"semantic_args": {"id": {"from_step": "again", "path": ["records", 0, "id"]}}})
    view = Action(step_id="view", capability_id="context.read", semantic_args={"step_id": "read"})
    result = recover_plan([changed, search("again"), view], prior, 2)
    assert result.reused == {"again": "search", "read": "read"}
    assert [a.step_id for a in result.actions] == ["view"]


def test_finishing_a_need_resets_its_no_progress_counter():
    from types import SimpleNamespace

    from factory.contracts import Decision
    from factory.engine import Engine

    state = {"research_brief_ref": "brief", "aspect_index": 0, "aspect_findings": [], "plan_stalls": 2}
    brief = {"aspects": [{"aspect_id": "first"}, {"aspect_id": "second"}]}

    def change(run_id, phase, **updates):
        state.update(updates)

    host = SimpleNamespace(
        cursor=lambda _: state,
        session=lambda _: "research",
        strategy=lambda _: None,
        change=change,
        store=SimpleNamespace(
            get=lambda _: brief, steps=lambda *args: [], event=lambda *args: None, add_message=lambda *args: None
        ),
    )
    Engine.finish_aspect(host, "run", Decision(kind="complete_aspect", note="No evidence available"))
    assert state["aspect_index"] == 1 and state["plan_stalls"] == 0


def test_context_search_runs_again_after_new_material_arrives():
    first = Action(step_id="find_old", capability_id="context.search", semantic_args={"query": "TNF"})
    material = search("new_material", "TNF signaling")
    prior = history(first, "empty") + history(material)
    repeated = first.model_copy(update={"step_id": "find_new"})
    result = recover_plan([repeated], prior, 3)
    assert [a.step_id for a in result.actions] == ["find_new"]
    assert not result.reused
    assert not result.renamed


def test_context_search_collision_does_not_reuse_stale_result():
    first = Action(step_id="find", capability_id="context.search", semantic_args={"query": "TNF"})
    result = recover_plan([first], history(first), 4)
    assert [a.step_id for a in result.actions] == ["find_r4_0"]
    assert result.renamed == {"find": "find_r4_0"}
    read = Action(step_id="view", capability_id="context.read", semantic_args={"step_id": "find"})
    with pytest.raises(ValueError, match="ambiguous"):
        recover_plan([first, read], history(first), 4)
