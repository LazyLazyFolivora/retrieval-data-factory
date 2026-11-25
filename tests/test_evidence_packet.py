from copy import deepcopy

import httpx
import pytest
from factory.contracts import Action, RunRequest, SynthesisQuestion
from factory.engine import Engine
from factory.evidence_packet import synthesis_packet
from factory.settings import Settings
from factory.sources.registry import Registry
from factory.store import canonical
from factory.synthesis import assess_integration
from factory.validation import assess
from test_engine import ScriptedGateway
from test_synthesis import integrated_case
from test_trajectory import step_for


def packet_case():
    steps = [
        step_for(
            Action(step_id=sid, capability_id="external.documents.read", source_id="pubmed"),
            {
                "records": [
                    {
                        "id": sid,
                        "abstract": "Observed only in mice; comparison was against vehicle, not standard therapy.",
                    }
                ]
            },
        )
        for sid in ["a0", "a1", "a2", "a3", "b0", "c0"]
    ]
    findings = [
        {
            "aspect_id": group,
            "label": group + " evidence",
            "finding": "UNSUPPORTED SUMMARY CLAIM",
            "evidence_step_ids": [s["local_id"] for s in steps if s["local_id"].startswith(group)],
        }
        for group in ["a", "b", "c"]
    ]
    return findings, steps


def test_full_packet_retains_earlier_evidence_and_excludes_derived_claims():
    findings, steps = packet_case()
    original = deepcopy(steps)
    packet = synthesis_packet("Bounded biomedical scope", findings, steps, 100000)
    assert [e["step_id"] for e in packet["actual_aspect_evidence"]] == ["a0", "b0", "c0", "a1", "a2", "a3"]
    assert packet["coverage"]["visible_step_count"] == 6
    assert "UNSUPPORTED SUMMARY CLAIM" not in canonical(packet)
    assert "research_agenda" not in packet and "aspect_findings" not in packet
    assert steps == original


def test_budget_keeps_whole_observations_across_aspects_and_reports_omissions():
    findings, steps = packet_case()
    full = synthesis_packet("A biomedical scope", findings, steps, 100000)
    budget = sum(len(canonical(e).encode("utf-8")) for e in full["actual_aspect_evidence"][:3])
    packet = synthesis_packet("A biomedical scope", findings, steps, budget)
    assert [e["step_id"] for e in packet["actual_aspect_evidence"]] == ["a0", "b0", "c0"]
    assert packet["coverage"]["omitted_step_ids"] == ["a1", "a2", "a3"]
    for entry in packet["actual_aspect_evidence"]:
        assert entry["observation"] == next(s["observation"] for s in steps if s["local_id"] == entry["step_id"])


def test_missing_failed_and_metadata_only_steps_cannot_become_findings():
    findings, steps = packet_case()
    steps[0]["status"] = "failed"
    steps[1]["observation"] = {"records": [{"id": "a1", "title": "An enticing but unread conclusion"}]}
    findings[0]["evidence_step_ids"].append("nonexistent")
    packet = synthesis_packet("A biomedical scope", findings, steps, 100000)
    assert set(packet["coverage"]["unavailable_step_ids"]) == {"a0", "a1", "nonexistent"}
    assert len(packet["actual_aspect_evidence"]) == 4


async def test_composition_cannot_select_a_record_not_in_its_visible_packet(store):
    draft, steps, _ = integrated_case()
    run = store.create_run(RunRequest(research_scope="Visible evidence fixture"))
    owner = "handoff-worker"
    store.claim(owner)
    for step in steps:
        store.save_step(run["id"], run["id"] + ":research", "construction", step)

    class Fixture(ScriptedGateway):
        async def ask(self, *args, **kwargs):
            return draft  # r2 was observed by research but not handed to composition.

    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        engine.change(
            run["id"],
            "compose",
            research_brief_ref=store.put({}),
            aspect_findings=[{"aspect_id": "one", "label": "First two records", "evidence_step_ids": ["r0", "r1"]}],
        )
        await engine.compose(run["id"])
    assert store.run(run["id"])["phase"] == "next"
    assert "unavailable steps: r2" in store.run(run["id"])["cursor"]["candidate_feedback"]["reason"]


async def test_honest_two_aspect_candidate_is_not_repaired_to_force_three(store):
    draft, steps, audit = integrated_case()
    draft = draft.model_copy(
        update={
            "aspects": draft.aspects[:2],
            "requirements": draft.requirements[:2],
            "reference_plan": draft.reference_plan[:2],
        }
    )
    proposed = SynthesisQuestion.model_validate(draft.model_dump(exclude={"reference_plan", "alternative_plans"}))
    assert not assess_integration(draft, steps[:2], audit, assess(draft, steps[:2], audit))["eligible"]
    calls = []

    class Fixture(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            calls.append(slot)
            return proposed

    run = store.create_run(RunRequest(research_scope="Honest smaller candidate fixture"))
    owner = "smaller-worker"
    store.claim(owner)
    for step in steps[:2]:
        store.save_step(run["id"], run["id"] + ":research", "construction", step)
    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        engine.change(
            run["id"],
            "compose",
            research_brief_ref=store.put({}),
            aspect_findings=[{"aspect_id": "one", "label": "Actual records", "evidence_step_ids": ["r0", "r1"]}],
        )
        await engine.compose(run["id"])
    assert calls == ["draft"]
    assert store.run(run["id"])["phase"] == "replay"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("empty", "No content-bearing discovery was supplied by research"),
        ("missing", "Cited steps contain no successful content-bearing discovery"),
        ("oversized", "No visible content-bearing discovery fits the composition input budget"),
    ],
)
async def test_empty_packet_records_actual_cause_without_calling_composer(store, case, expected):
    class Fixture(ScriptedGateway):
        async def ask(self, *args, **kwargs):
            pytest.fail("An empty evidence packet must not reach the composer")

    run = store.create_run(RunRequest(research_scope="Empty evidence attribution fixture"))
    owner = "empty-packet-worker"
    store.claim(owner)
    findings, steps = packet_case()
    findings = findings[:1]
    findings[0]["evidence_step_ids"] = [] if case == "empty" else ["a0"]
    if case == "oversized":
        steps[0]["observation"]["records"][0]["abstract"] = "Original study observation. " * 10000
        store.save_step(run["id"], run["id"] + ":research", "construction", steps[0])
    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        engine.change(run["id"], "compose", research_brief_ref=store.put({}), aspect_findings=findings)
        await engine.compose(run["id"])
    result = store.run(run["id"])
    assert result["phase"] == "next"
    assert result["cursor"]["candidate_feedback"]["reason"] == expected
