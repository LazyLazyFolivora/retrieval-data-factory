import pytest
from factory.context import ContextManager, MemoryFact, ResearchMemory
from factory.contracts import RunRequest
from factory.model import Gateway, ModelFailure
from factory.settings import ModelSettings
from pydantic import ValidationError


def test_optional_hypothesis_overflow_does_not_abort_context_compaction():
    payload = dict(goals_and_constraints=[], known_facts=[], unresolved=[], failed_queries=[])
    hypotheses = [f"Hypothesis {i}" for i in range(8)]
    memory = ResearchMemory(**payload, hypotheses=hypotheses)
    assert memory.hypotheses == hypotheses[:5]
    assert len(hypotheses) == 8
    with pytest.raises(ValidationError):
        ResearchMemory(**payload, hypotheses="not a list")


class SummaryFixture(Gateway):
    def __init__(self, store, references):
        super().__init__(ModelSettings(work_tokens=2000), store, None)
        self.references = references
        self.calls = 0

    async def count(self, messages):
        return (1800 if len(messages) > 7 else 900), "fixture"

    async def ask(self, *args, **kwargs):
        self.calls += 1
        return ResearchMemory(
            goals_and_constraints=["Compare the two observed mechanisms"],
            known_facts=[MemoryFact(statement="Recorded evidence", observation_ids=self.references)],
            unresolved=["Second mechanism remains unknown"],
            failed_queries=[],
        )


def history(store):
    run = store.create_run(RunRequest(research_scope="Context compaction fixture"))
    session = run["id"] + ":research"
    store.save_step(
        run["id"],
        session,
        "construction",
        {
            "id": "fixture-step",
            "local_id": "s1",
            "status": "succeeded",
            "capability_id": "external.documents.search",
            "source_id": "pubmed",
            "observation": {"text": "Recorded evidence"},
        },
    )
    for i in range(8):
        store.add_message(run["id"], session, "user", f"Visible history {i}")
    return run["id"], session


async def test_compaction_preserves_original_messages_and_recent_context(store):
    run_id, session = history(store)
    original = store.messages(session)
    gateway = SummaryFixture(store, ["s1"])
    prepared = await ContextManager(store, gateway).prepare(run_id, session, "Research", [])
    assert gateway.calls == 1
    assert store.messages(session) == original
    assert [m["content"] for m in prepared[-4:]] == [m["content"] for m in original[-4:]]
    memory = store.run(run_id)["cursor"]["memories"][session]
    assert memory["until"] == original[3]["id"]
    assert store.get(memory["ref"])["known_facts"][0]["observation_ids"] == ["s1"]
    assert any(e["kind"] == "context.compacted" for e in store.events(run_id))


@pytest.mark.parametrize("references", [[], ["another-session-step"]])
async def test_compaction_rejects_uncited_or_foreign_facts(store, references):
    run_id, session = history(store)
    with pytest.raises(ModelFailure):
        await ContextManager(store, SummaryFixture(store, references)).prepare(run_id, session, "Research", [])
    assert "memories" not in store.run(run_id)["cursor"]
    assert len(store.messages(session)) == 8
