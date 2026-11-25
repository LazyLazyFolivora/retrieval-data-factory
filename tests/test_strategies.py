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
    source_evidence_inventory,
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


def test_strategy_adherence_is_reported_separately_from_cross_source_target():
    _, _, steps, validation = linked_case()
    validation["audit"]["strategy_fit"] = True
    validation["audit"]["strategy_explanation"] = "Fixture: actual graph contribution and complementary evidence"
    brief = {"strategy_id": "relation_discovery"}
    assert assess_strategy(brief, steps, validation)["eligible"]
    assert not assess_strategy(brief, steps, validation)["strategy_match"]
    steps[0]["capability_id"] = "graph.resolve"
    assert not assess_strategy(brief, steps, validation)["strategy_match"]
    steps[0]["capability_id"] = "graph.neighbors"
    assert assess_strategy(brief, steps, validation)["eligible"]
    assert assess_strategy(brief, steps, validation)["strategy_match"]
    validation["audit"]["strategy_fit"] = False
    assert assess_strategy(brief, steps, validation)["eligible"]
    assert not assess_strategy(brief, steps, validation)["strategy_match"]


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
    report = assess_strategy({"strategy_id": "relation_discovery"}, steps, validation)
    assert not report["strategy_match"]
    assert "locator" not in {item["step_id"] for item in report["contributions"]}


@pytest.mark.parametrize("repair_case", [False, True])
async def test_shared_engine_runs_strategy_blueprint_replay_and_private_supervision(store, repair_case):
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
                            "retrieval_unknowns": [{"requirement_id": r.requirement_id, "missing_information": r.description,
                                "evidence_role": "Provides evidence for the comparison", "evidence_steps": r.evidence_steps} for r in draft.requirements],
                        },
                    }
                )
            if role == "trajectory_audit":
                return StrategyAudit.model_validate(
                    {
                        **audit.model_dump(),
                        "strategy_fit": True,
                        "strategy_explanation": "Fixture: actual complementary comparison",
                        "unknown_checks": [{"requirement_id": r.requirement_id,
                            "requested_by_question": not repair_case or ":repair1:" in session_id,
                            "answer_given_in_question": False, "covered": True,
                            "explanation": "Fixture scope mismatch requires a local revision"} for r in draft.requirements],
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
            budget={"max_candidates": 1},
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
    assert store.run(run["id"])["status"] == "completed_with_gaps"
    sample = store.sample(store.samples(run["id"])[0]["id"])
    assert not sample["validation"]["orchestration"]["eligible"]
    assert not sample["validation"]["orchestration"]["cross_source_requirements"]
    assert sample["semantic_task"]["blueprint"]["objective"] == "Compare complementary materials"
    assert sample["semantic_task"]["supervision_only"]
    assert sample["construction"]["composition_revision"] == int(repair_case)
    repairs = [e for e in store.events(run["id"]) if e["kind"] == "composition.repair_requested"]
    assert len(repairs) == int(repair_case)
    if repair_case:
        assert all(":repair1:" in step["session_id"] for step in sample["steps"])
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


def test_source_inventory_tracks_actual_evidence_without_promoting_summaries():
    _, _, steps, _ = linked_case()
    findings = [{"aspect_id": "need", "evidence_step_ids": [steps[0]["local_id"]], "finding": "UNVERIFIED CLAIM"}]
    steps[1]["status"] = "failed"
    inventory = source_evidence_inventory(steps, findings)
    assert inventory["contributing_sources"] == ["fda_labels", "ncbi_gene"]
    assert inventory["observed_evidence"][0]["aspect_ids"] == ["need"]
    assert "UNVERIFIED CLAIM" not in json.dumps(inventory)


def test_cross_source_target_needs_a_joint_requirement_not_separate_source_mentions():
    _, _, steps, validation = linked_case()
    validation["audit"].update(strategy_fit=True, strategy_explanation="Combine distinct observed properties")
    brief = {"strategy_id": "comparative_investigation"}
    report = assess_strategy(brief, steps, validation)
    assert report["eligible"] and report["cross_source_requirements"]
    validation["integration"]["joint_requirements"] = []
    assert not assess_strategy(brief, steps, validation)["eligible"]


def test_cross_source_target_does_not_count_mirrors_of_the_same_material():
    _, _, steps, validation = linked_case()
    validation["audit"].update(strategy_fit=True, strategy_explanation="Combine distinct observed properties")
    for citation in validation["integration"]["verified_citations"]:
        citation["material_ids"] = ["pmid:same-paper"]
    report = assess_strategy({"strategy_id": "comparative_investigation"}, steps, validation)
    assert not report["eligible"]
    assert not report["cross_source_requirements"]


def test_inventory_is_bounded_and_does_not_copy_large_material_identifiers():
    _, _, original, _ = linked_case()
    steps = []
    for index in range(32):
        step = deepcopy(original[0])
        step["local_id"] = f"step{index}"
        step["observation"]["records"][0]["record_id"] = "large-identifier-" * 100
        steps.append(step)
    inventory = source_evidence_inventory(steps, [])
    assert len(inventory["observed_evidence"]) == 16
    assert inventory["omitted_step_count"] == 16
    assert "large-identifier" not in json.dumps(inventory)
