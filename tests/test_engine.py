import httpx
from factory.contracts import (
    Action,
    AnswerReview,
    Decision,
    Grounding,
    QuestionDraft,
    Requirement,
    ResearchBrief,
    RunRequest,
    TrajectoryAudit,
    Translation,
)
from factory.engine import Engine
from factory.model import Gateway
from factory.settings import Settings
from factory.sources.registry import Registry


class ScriptedGateway(Gateway):
    """Deterministic contract fixture, never used in the production application."""

    async def count(self, messages):
        return 200, "fixture"

    async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
        actions = [
            Action(
                step_id="r1",
                capability_id="external.documents.search",
                source_id="europe_pmc",
                semantic_args={"query": "A"},
            ),
            Action(
                step_id="r2",
                capability_id="external.documents.search",
                source_id="europe_pmc",
                semantic_args={"query": "B"},
            ),
        ]
        if role == "research":
            return Decision(kind="plan", actions=actions) if slot == "0" else Decision(kind="compose")
        if role == "compose":
            return QuestionDraft(
                question="What distinguishes the recorded mechanisms of A and B?",
                reference_answer="A has effect alpha; B has effect beta.",
                task_type="comparison",
                requirements=[
                    Requirement(requirement_id="q1", description="A effect", evidence_steps=["r1"]),
                    Requirement(requirement_id="q2", description="B effect", evidence_steps=["r2"]),
                ],
                reference_plan=actions,
            )
        if role == "trajectory_audit":
            return TrajectoryAudit(
                task_clear=True,
                sufficient=True,
                parameters_public=True,
                grounding=[Grounding(requirement_id=f"q{i}", supported=True, support_sets=[[f"r{i}"]]) for i in [1, 2]],
            )
        if role == "answer_review":
            return AnswerReview(quality="evidence_consistent")
        if role == "translation":
            return Translation(question="A 与 B 的机制有何区别？", reference_answer="A 对应 alpha；B 对应 beta。")
        raise AssertionError(role)


async def test_pipeline_persists_steps_samples_translation_and_checkpoints(store):
    settings = Settings()

    def respond(request):
        query = request.url.params["query"]
        return httpx.Response(
            200,
            json={
                "hitCount": 1,
                "resultList": {
                    "result": [
                        {
                            "id": "1" if query == "A" else "2",
                            "source": "MED",
                            "title": query,
                            "abstractText": "alpha" if query == "A" else "beta",
                        }
                    ]
                },
            },
        )

    run = store.create_run(
        RunRequest(
            research_scope="Test-only pipeline fixture", target_count=1, source_ids=["europe_pmc"], research_mode="open"
        )
    )
    owner = "fixture-worker"
    store.claim(owner)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        engine = Engine(
            store,
            ScriptedGateway(settings.model, store, client, owner),
            Registry(settings, store, client, owner),
            owner,
        )
        await engine.process(run["id"])
    assert store.run(run["id"])["status"] == "completed"
    rows = store.samples(run["id"])
    assert len(rows) == 1
    sample = store.sample(rows[0]["id"])
    assert sample["collection"] == "core" and sample["translation"]["language"] == "zh"
    assert len(sample["steps"]) == 2 and all(s.get("reused_from") for s in sample["steps"])
    assert store.usage(run["id"])["physical_requests"] == 2
    assert len(store.steps(run["id"])) == 4


async def test_integrative_agenda_resumes_after_an_aspect_and_counts_only_synthesis(store):
    from test_synthesis import integrated_case
    from test_trajectory import step_for

    draft, observed, audit = integrated_case()

    class IntegrativeGateway(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            if role == "research_design":
                return ResearchBrief(
                    focus=draft.question, integration_goal=draft.integration_goal, aspects=draft.aspects
                )
            if role == "research":
                index = int(slot) // 2
                if int(slot) % 2 == 0:
                    return Decision(kind="plan", actions=[draft.reference_plan[index]])
                return Decision(
                    kind="complete_aspect", evidence_step_ids=[f"r{index}"], note="Recorded actual fixture content"
                )
            if role == "compose":
                return draft
            if role == "trajectory_audit":
                return audit
            return await super().ask(run_id, session_id, role, slot, schema, messages, **kwargs)

    def respond(request):
        index = next(i for i, a in enumerate(draft.aspects) if a.label == request.url.params["query"])
        record = observed[index]["observation"]["records"][0]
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
        RunRequest(research_scope="Integrated pipeline fixture", target_count=1, source_ids=["europe_pmc"])
    )
    owner = "integration-worker"
    store.claim(owner)
    settings = Settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        def instance():
            return Engine(
                store,
                IntegrativeGateway(settings.model, store, client, owner),
                Registry(settings, store, client, owner),
                owner,
            )

        engine = instance()
        await engine.research(run["id"])
        store.save_step(
            run["id"],
            run["id"] + ":research",
            "construction",
            step_for(draft.reference_plan[0], {}, "failed", id="prior-failed-attempt"),
        )
        await engine.execute(run["id"])
        await engine.research(run["id"])
        assert store.run(run["id"])["cursor"]["aspect_index"] == 1
        assert store.run(run["id"])["cursor"]["aspect_start"] == 2
        assert engine.target_progress(run["id"]) == 0
        # Recreate the engine: the agenda and completed aspect are persisted.
        await instance().process(run["id"])
    assert store.run(run["id"])["status"] == "completed"
    assert len([e for e in store.events(run["id"]) if e["kind"] == "research.agenda"]) == 1
    assert len([e for e in store.events(run["id"]) if e["kind"] == "research.aspect_completed"]) == 3
    sample = store.sample(store.samples(run["id"])[0]["id"])
    assert sample["validation"]["integration"]["eligible"]
    assert sample["validation"]["integration"]["independent_aspects"] == 3
    assert len(store.steps(run["id"], run["id"] + ":research")) == 4


async def test_rejected_evidence_replaces_stale_feedback_in_next_agenda(store):
    import json

    from test_synthesis import integrated_case

    draft, _, _ = integrated_case()
    captured = []

    class GatewayFixture(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            if role == "compose":
                return draft
            if role == "research_design":
                captured.append(json.loads(messages[1]["content"]))
                return ResearchBrief(
                    focus=draft.question, integration_goal=draft.integration_goal, aspects=draft.aspects
                )
            raise AssertionError(role)

    run = store.create_run(RunRequest(research_scope="Rejected evidence feedback fixture", target_count=1))
    owner = "feedback-worker"
    store.claim(owner)
    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(
            store, GatewayFixture(settings.model, store, client, owner), Registry(settings, store, client, owner), owner
        )
        engine.change(run["id"], "compose", research_brief_ref=store.put({}), candidate_feedback={"reason": "stale"})
        await engine.compose(run["id"])  # The proposed steps were never observed.
        assert store.run(run["id"])["phase"] == "next"
        await engine.next_candidate(run["id"])
        await engine.prepare_agenda(run["id"])
    feedback = captured[0]["previous_candidate_feedback"]
    assert feedback["rejected"] and "content-bearing discovery" in feedback["reason"]
    assert "stale" not in feedback["reason"]


async def test_question_evidence_mismatch_cannot_count_as_integrative(store):
    from factory.synthesis import assess_integration
    from factory.validation import assess
    from test_synthesis import integrated_case

    draft, steps, audit = integrated_case()
    validation = assess(draft, steps, audit)
    validation["integration"] = assess_integration(draft, steps, audit, validation)
    assert validation["integration"]["eligible"]

    class ReviewFixture(ScriptedGateway):
        async def ask(self, *args, **kwargs):
            return AnswerReview(
                quality="needs_review",
                question_supported=False,
                issues=["The trial concerns a different intervention than the question."],
            )

    run = store.create_run(
        RunRequest(research_scope="Question scope mismatch fixture", target_count=1, translate=False)
    )
    owner = "scope-review-worker"
    store.claim(owner)
    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(
            store, ReviewFixture(settings.model, store, client, owner), Registry(settings, store, client, owner), owner
        )
        engine.change(
            run["id"],
            "review",
            draft_ref=store.put(draft.model_dump()),
            registry_ref=store.put([]),
            variant_refs=[
                store.put(
                    {
                        "variant": 0,
                        "plan": [a.model_dump() for a in draft.reference_plan],
                        "steps": steps,
                        "validation": validation,
                    }
                )
            ],
        )
        await engine.review(run["id"])
    sample = store.sample(store.samples(run["id"])[0]["id"])
    assert sample["collection"] == "auxiliary"
    assert not sample["validation"]["integration"]["eligible"]
    assert not sample["validation"]["planning_eligible"]
    assert engine.target_progress(run["id"]) == 0
    assert store.run(run["id"])["cursor"]["candidate_feedback"]["question_evidence_issues"]
