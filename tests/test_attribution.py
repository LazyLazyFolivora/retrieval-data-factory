import json
from copy import deepcopy

import httpx
import pytest
from factory.attribution import (
    AttributedQuestion,
    EvidenceSelection,
    compile_attributed,
    compose_attributed,
)
from factory.contracts import RunRequest
from factory.engine import Engine
from factory.model import Gateway, ModelFailure
from factory.settings import Settings
from factory.sources.registry import Registry
from factory.synthesis import citation_options
from test_engine import ScriptedGateway
from test_synthesis import integrated_case


def attributed_case():
    draft, steps, _ = integrated_case()
    options = citation_options(steps)
    by_step = {o["step_id"]: o["quote_id"] for o in options}
    selection = EvidenceSelection(quote_ids=[o["quote_id"] for o in options])
    requirements = [
        {
            "requirement_id": r.requirement_id,
            "description": r.description,
            "aspect_ids": r.aspect_ids,
            "quote_ids": [by_step[s] for s in r.evidence_steps],
        }
        for r in draft.requirements
    ]
    answer = [
        {"text": r["description"], "requirement_ids": [r["requirement_id"]], "quote_ids": r["quote_ids"]}
        for r in requirements
    ]
    candidate = AttributedQuestion(
        question=draft.question,
        task_type=draft.task_type,
        aspects=draft.aspects,
        integration_goal=draft.integration_goal,
        requirements=requirements,
        answer_units=answer,
    )
    return selection, candidate, options, steps


def test_compiler_fills_original_quotes_and_steps_without_changing_sources():
    selection, candidate, options, _ = attributed_case()
    original = deepcopy(options)
    result = compile_attributed(candidate, selection, options)
    assert result.requirements[0].evidence_steps == ["r0"]
    assert result.requirements[0].quotes == [options[0]["quote"]]
    assert result.public_context == {}
    assert result.reference_answer == "\n\n".join(unit.text for unit in candidate.answer_units)
    assert options == original


@pytest.mark.parametrize(
    "defect",
    [
        "unknown_selection",
        "unknown_reference",
        "unselected_reference",
        "missing_answer",
        "extra_requirement",
        "wrong_answer_support",
        "missing_local_support",
    ],
)
def test_invalid_selection_or_answer_mapping_is_rejected(defect):
    selection, candidate, options, _ = attributed_case()
    if defect == "unknown_selection":
        selection.quote_ids.append("invented")
    elif defect == "unknown_reference":
        candidate.requirements[0].quote_ids = ["invented"]
    elif defect == "unselected_reference":
        selection.quote_ids = selection.quote_ids[1:]
    elif defect == "missing_answer":
        candidate.answer_units.pop(0)
    elif defect == "extra_requirement":
        candidate.answer_units[0].requirement_ids = ["invented"]
    elif defect == "missing_local_support":
        candidate.answer_units[0].requirement_ids.append(candidate.requirements[1].requirement_id)
    else:
        candidate.answer_units[0].quote_ids = candidate.requirements[1].quote_ids
    with pytest.raises(ValueError):
        compile_attributed(candidate, selection, options)


@pytest.mark.parametrize("invalid_selection", [False, True])
async def test_two_stage_composition_stops_on_invalid_selection_and_preserves_provenance(store, invalid_selection):
    selection, candidate, _, steps = attributed_case()
    if invalid_selection:
        selection.quote_ids.append("unknown")
    calls = []

    class Fixture(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            calls.append(slot)
            return selection if schema is EvidenceSelection else candidate

    run = store.create_run(RunRequest(research_scope="Attribution fixture", composition_mode="attribution_first"))
    async with httpx.AsyncClient() as client:
        gateway = Fixture(Settings().model, store, client)
        if invalid_selection:
            with pytest.raises(ValueError):
                await compose_attributed(gateway, run["id"], "fixture", "Attribution fixture", steps, [], repair=False)
        else:
            value = await compose_attributed(
                gateway, run["id"], "fixture", "Attribution fixture", steps, [], repair=False
            )
            assert value.question == candidate.question
    assert calls == (["attribute_select"] if invalid_selection else ["attribute_select", "attribute_generate"])


async def test_engine_runs_attribution_mode_without_extra_composition_or_graph_call(store):
    selection, candidate, _, steps = attributed_case()
    calls = []

    class Fixture(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            calls.append(slot)
            return selection if schema is EvidenceSelection else candidate

    run = store.create_run(
        RunRequest(research_scope="Attribution engine fixture", composition_mode="attribution_first")
    )
    owner = "attribution-worker"
    store.claim(owner)
    for step in steps:
        store.save_step(run["id"], run["id"] + ":research", "construction", step)
    settings = Settings()
    async with httpx.AsyncClient() as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        engine.change(
            run["id"],
            "compose",
            research_brief_ref=store.put({}),
            aspect_findings=[{"aspect_id": "one", "label": "Actual findings", "evidence_step_ids": ["r0", "r1", "r2"]}],
        )
        await engine.compose(run["id"])
    assert calls == ["attribute_select", "attribute_generate"]
    assert store.run(run["id"])["phase"] == "replay"


@pytest.mark.parametrize("changed_input", [False, True])
async def test_resume_reuses_successful_selection_only_for_same_input(store, changed_input):
    selection, candidate, _, steps = attributed_case()
    calls = []
    generate_count = 0

    def handler(request):
        nonlocal generate_count
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"count": 200})
        body = json.loads(request.content)
        schema = json.loads(body["messages"][0]["content"].split("\n", 1)[1].split("\n\n", 1)[0])
        selecting = schema["title"] == "EvidenceSelection"
        calls.append("select" if selecting else "generate")
        if not selecting:
            generate_count += 1
            if generate_count == 1:
                return httpx.Response(500, json={"error": {"message": "temporary fixture failure"}})
        value = selection if selecting else candidate
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": value.model_dump_json()}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            },
        )

    run = store.create_run(RunRequest(research_scope="Resume attribution fixture"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway = Gateway(Settings().model, store, client)
        with pytest.raises(ModelFailure):
            await compose_attributed(gateway, run["id"], "candidate1", "scope one", steps, [], repair=False)
        cursor = store.run(run["id"])["cursor"]
        store.update_run(run["id"], cursor={**cursor, "attempt": 1})
        result = await compose_attributed(
            gateway, run["id"], "candidate1", "scope two" if changed_input else "scope one", steps, [], repair=False
        )
    assert result.question == candidate.question
    assert calls == (
        ["select", "generate", "select", "generate"] if changed_input else ["select", "generate", "generate"]
    )
    assert store.usage(run["id"])["model_calls"] == len(calls)
