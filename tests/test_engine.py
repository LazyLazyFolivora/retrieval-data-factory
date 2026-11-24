import httpx
from factory.contracts import (
    Action,
    AnswerReview,
    Decision,
    Grounding,
    QuestionDraft,
    Requirement,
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
        RunRequest(research_scope="Test-only pipeline fixture", target_count=1, source_ids=["europe_pmc"])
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
