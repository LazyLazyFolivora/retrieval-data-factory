import json
from copy import deepcopy

import pytest
from factory.context import ContextManager
from factory.contracts import ProductionRequest, RunRequest
from factory.strategies import (
    STRATEGIES,
    InformationNeed,
    InvestigationBrief,
    StrategyQuestion,
    assess_strategy,
    catalog,
    extend_brief,
    next_need,
)
from pydantic import ValidationError
from test_context import SummaryFixture, history
from test_orchestration import linked_case


def agenda():
    return InvestigationBrief(
        strategy_id="comparative_investigation",
        strategy_reason="Compare complementary observed properties",
        focus="Compare two related entities under explicit conditions",
        integration_goal="Combine observed properties and conditions to compare candidates",
        aspects=[
            InformationNeed(
                aspect_id="compare",
                label="Comparison",
                inquiry="Compare the observed properties",
                depends_on=["left", "right"],
            ),
            InformationNeed(
                aspect_id="left", label="First entity", inquiry="Find relevant properties for the first entity"
            ),
            InformationNeed(
                aspect_id="right", label="Second entity", inquiry="Find relevant properties for the second entity"
            ),
        ],
    ).model_dump()


def test_scheduler_uses_dependencies_not_list_order_and_preserves_gaps():
    brief = agenda()
    assert next_need(brief, []) == 1
    findings = [{"aspect_id": "left", "status": "gap"}]
    assert next_need(brief, findings) == 2
    findings.append({"aspect_id": "right", "status": "evidence_collected"})
    assert next_need(brief, findings) == 0
    findings.append({"aspect_id": "compare", "status": "gap"})
    assert next_need(brief, findings) == 3


def test_need_revision_rejects_cycles_unknown_and_duplicate_ids():
    brief = agenda()
    new = InformationNeed(
        aspect_id="boundary",
        label="Boundary",
        inquiry="Check the boundary of observed evidence",
        depends_on=["compare"],
    )
    assert len(extend_brief(brief, [new])["aspects"]) == 4
    for updates in [{"aspect_id": "left"}, {"depends_on": ["missing"]}, {"depends_on": ["boundary"]}]:
        with pytest.raises(ValidationError):
            extend_brief(brief, [new.model_copy(update=updates)])
    assert len(brief["aspects"]) == 3


def test_catalog_checks_operations_without_provider_names():
    empty = {s["strategy_id"]: s["available"] for s in catalog([])}
    assert not empty["bridge_investigation"] and empty["comparative_investigation"]
    sources = [{"source_id": "another_graph", "capabilities": [{"capability_id": "graph.paths"}]}]
    assert next(s for s in catalog(sources) if s["strategy_id"] == "bridge_investigation")["available"]
    assert not next(s for s in catalog(sources) if s["strategy_id"] == "relation_discovery")["available"]


@pytest.mark.parametrize("mode", ["auto", *STRATEGIES])
def test_new_modes_require_integrative_direct_and_old_default_is_unchanged(mode):
    assert RunRequest(research_scope="scope").orchestration_mode == "general"
    assert RunRequest(research_scope="scope", orchestration_mode=mode)
    with pytest.raises(ValidationError):
        RunRequest(research_scope="scope", orchestration_mode=mode, research_mode="open")


def test_blueprint_and_requirements_are_produced_in_same_contract():
    _, draft, _, _ = linked_case()
    payload = draft.model_dump(exclude={"reference_plan", "alternative_plans"})
    payload["blueprint"] = {
        "objective": "Compare observed findings",
        "combination": "Combine distinct actual materials",
        "public_starting_information": "Two named entities",
    }
    assert StrategyQuestion.model_validate(payload)
    payload["requirements"][0]["aspect_ids"] = ["unknown"]
    with pytest.raises(ValidationError):
        StrategyQuestion.model_validate(payload)


def test_graph_strategy_requires_retained_relationship_evidence_not_resolution():
    _, _, steps, validation = linked_case()
    validation["audit"]["strategy_fit"] = True
    validation["audit"]["strategy_explanation"] = "Fixture: actual graph contribution and complementary evidence"
    brief = {"strategy_id": "relation_discovery"}
    assert not assess_strategy(brief, steps, validation)["eligible"]
    steps[0]["capability_id"] = "graph.resolve"
    assert not assess_strategy(brief, steps, validation)["eligible"]
    steps[0]["capability_id"] = "graph.neighbors"
    assert assess_strategy(brief, steps, validation)["eligible"]
    validation["audit"]["strategy_fit"] = False
    assert not assess_strategy(brief, steps, validation)["eligible"]


async def test_strategy_summary_omits_uncited_facts_without_losing_originals(store):
    run_id, session = history(store)
    request = deepcopy(store.run(run_id)["request"])
    request["orchestration_mode"] = "comparative_investigation"
    with store.connect() as db:
        db.execute("UPDATE runs SET request=%s WHERE id=%s", (json.dumps(request), run_id))
    original = store.messages(session)
    await ContextManager(store, SummaryFixture(store, ["foreign"])).prepare(run_id, session, "Research", [])
    memory = store.get(store.run(run_id)["cursor"]["memories"][session]["ref"])
    assert not memory["known_facts"]
    assert store.messages(session) == original
    assert any(e["kind"] == "context.invalid_facts_omitted" for e in store.events(run_id))


def test_production_allowed_strategies_do_not_change_legacy_default():
    assert ProductionRequest().allowed_strategies == []
    assert ProductionRequest(allowed_strategies=list(STRATEGIES))
    with pytest.raises(ValidationError):
        ProductionRequest(allowed_strategies=["unknown"])


def test_unused_graph_citation_cannot_inflate_strategy_contribution():
    _, _, steps, validation = linked_case()
    validation["audit"]["strategy_fit"] = True
    graph = deepcopy(steps[0])
    graph["local_id"] = "locator"
    graph["capability_id"] = "graph.neighbors"
    steps.append(graph)
    validation["retained_step_ids"].append("locator")
    citation = deepcopy(validation["integration"]["verified_citations"][0])
    citation["step_id"] = "locator"
    validation["integration"]["verified_citations"].append(citation)
    assert not assess_strategy({"strategy_id": "relation_discovery"}, steps, validation)["eligible"]


async def test_shared_engine_runs_strategy_blueprint_replay_and_private_supervision(store):
    import httpx
    from factory.engine import Engine
    from factory.settings import Settings
    from factory.sources.registry import Registry
    from factory.strategies import InvestigationDecision, StrategyAudit
    from test_engine import ScriptedGateway
    from test_synthesis import integrated_case

    draft, observations, audit = integrated_case()

    class FixtureGateway(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            if role == "research_design":
                return InvestigationBrief(
                    strategy_id="comparative_investigation",
                    strategy_reason="Compare actual complementary materials",
                    focus=draft.question,
                    integration_goal=draft.integration_goal,
                    aspects=[InformationNeed(**a.model_dump()) for a in draft.aspects],
                )
            if role == "research":
                index = int(slot) // 2
                if int(slot) % 2 == 0:
                    return InvestigationDecision(kind="plan", actions=[draft.reference_plan[index]])
                return InvestigationDecision(
                    kind="complete_aspect", evidence_step_ids=[f"r{index}"], note="Actual fixture observation"
                )
            if role == "compose":
                return StrategyQuestion.model_validate(
                    {
                        **draft.model_dump(exclude={"reference_plan", "alternative_plans"}),
                        "blueprint": {
                            "objective": "Compare complementary materials",
                            "combination": "Combine evidence with applicability constraints",
                            "public_starting_information": "Two named entities",
                        },
                    }
                )
            if role == "trajectory_audit":
                return StrategyAudit.model_validate(
                    {
                        **audit.model_dump(),
                        "strategy_fit": True,
                        "strategy_explanation": "Fixture: actual complementary comparison",
                    }
                )
            return await super().ask(run_id, session_id, role, slot, schema, messages, **kwargs)

    def respond(request):
        index = next(i for i, a in enumerate(draft.aspects) if a.label == request.url.params["query"])
        record = observations[index]["observation"]["records"][0]
        return httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [
                        {
                            "id": record["id"],
                            "source": "MED",
                            "title": draft.aspects[index].label,
                            "abstractText": record["abstract"],
                        }
                    ]
                }
            },
        )

    run = store.create_run(
        RunRequest(
            research_scope="Strategy pipeline fixture",
            orchestration_mode="comparative_investigation",
            target_count=1,
            translate=False,
            source_ids=["europe_pmc"],
        )
    )
    owner = "strategy-fixture"
    store.claim(owner)
    settings = Settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        engine = Engine(
            store, FixtureGateway(settings.model, store, client, owner), Registry(settings, store, client, owner), owner
        )
        await engine.process(run["id"])
    assert store.run(run["id"])["status"] == "completed"
    sample = store.sample(store.samples(run["id"])[0]["id"])
    assert sample["validation"]["orchestration"]["eligible"]
    assert sample["semantic_task"]["blueprint"]["objective"] == "Compare complementary materials"
    assert sample["semantic_task"]["supervision_only"]
    assert sample["construction"]["orchestration_mode"] == "comparative_investigation"


def test_production_dispatch_carries_selected_strategy_and_counts_coverage(store):
    from factory.contracts import ProposedScope, uid, utcnow
    from factory.production import Production, scope_fingerprint
    from factory.settings import Settings

    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=1, allowed_strategies=["comparative_investigation"]))["id"]
    scope = ProposedScope(
        research_scope="Compare two molecular candidate classes",
        field="molecular biology",
        rationale="Complementary information warrants comparison",
        strategy_id="comparative_investigation",
    )
    with store.connect() as db:
        db.execute(
            "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s)",
            (uid("scope_"), key, scope_fingerprint(scope.research_scope), scope.model_dump_json(), utcnow()),
        )
    service.tick()
    jobs = service.jobs(key)
    assert len(jobs) == 1
    assert store.run(jobs[0]["run_id"])["request"]["orchestration_mode"] == "comparative_investigation"
    assert service.strategy_coverage(key)[0]["attempts"] == 1


def test_dispatch_balances_ready_strategies_without_rewriting_their_scopes():
    from factory.production import fair_scopes
    scopes = [{"id": index, "payload": json.dumps({"strategy_id": mode})}
              for index, mode in enumerate(["bridge_investigation", "bridge_investigation", "comparative_investigation", "relation_discovery"])]
    assert [s["id"] for s in fair_scopes(scopes, {}, 2)] == [0, 2]
    assert [s["id"] for s in fair_scopes(scopes, {"bridge_investigation": 5}, 2)] == [2, 3]
    assert len(scopes) == 4
