from types import SimpleNamespace

import pytest
from factory.contracts import Action
from factory.engine import Engine
from factory.strategies import InformationNeed, InvestigationDecision
from test_strategies import agenda
from test_trajectory import step_for


@pytest.mark.parametrize("add_need", [False, True])
@pytest.mark.parametrize("over_budget", [False, True])
async def test_source_gap_revision_is_bounded_and_queries_use_normal_research(add_need, over_budget):
    brief = agenda()
    findings = [{**n, "evidence_step_ids": ["read"]} for n in brief["aspects"]]
    state = {"candidate": 0, "aspect_findings": findings, "agenda_revised": False}
    action = Action(step_id="read", capability_id="external.documents.read", source_id="pubmed", semantic_args={"id": "123"})
    steps = [step_for(action, {"records": [{"id": "123", "abstract": "Observed outcome under condition A."}]})]
    stored = {}
    calls = []

    async def count(messages):
        return (100000 if over_budget else 100), "fixture"

    async def ask(*args, **kwargs):
        calls.append(args)
        return InvestigationDecision(kind="complete_aspect", additional_needs=[InformationNeed(
            aspect_id="new_property", label="Complement", inquiry="Find a relevant structured property",
            depends_on=["left"], candidate_sources=["ncbi_gene"], evidence_role="Compare property with the observed outcome"
        )] if add_need else [])

    def put(value):
        stored["brief"] = value
        return "revised"

    def change(run_id, phase, **updates):
        state.update(updates, phase=phase)

    host = SimpleNamespace(cursor=lambda _: state, session=lambda _: "research", change=change,
                           catalog=lambda _: [{"source_id": "pubmed"}, {"source_id": "ncbi_gene"}],
                           request=lambda _: SimpleNamespace(research_scope="Compare recorded properties and experimental outcomes"),
                           gateway=SimpleNamespace(ask=ask, count=count, config=SimpleNamespace(work_tokens=10000)),
                           store=SimpleNamespace(steps=lambda *args: steps, event=lambda *args: None, put=put))
    assert Engine.source_gap_repair_needed(host, "run")
    await Engine.repair_source_gap(host, "run", brief)
    assert not Engine.source_gap_repair_needed(host, "run")
    if over_budget:
        assert not calls and state["phase"] == "compose"
        return
    assert len(calls) == 1
    assert state["phase"] == ("research" if add_need else "compose")
    assert state["aspect_index"] == len(brief["aspects"])
    assert len(stored["brief"]["aspects"]) == len(brief["aspects"]) + int(add_need)
    assert len(steps) == 1  # The revision call never fabricates tool observations.
