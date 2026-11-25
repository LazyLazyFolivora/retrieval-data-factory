from copy import deepcopy

import httpx
import pytest
from factory.app import create_app
from factory.contracts import RunRequest, SynthesisQuestion
from factory.engine import Engine
from factory.evidence_graph import EvidenceComposition, validate_evidence_graph
from factory.model import Gateway, contract_messages
from factory.settings import Settings
from factory.sources.registry import Registry
from pydantic import ValidationError
from test_engine import ScriptedGateway
from test_synthesis import integrated_case


def graph_case():
    draft, steps, _ = integrated_case()
    draft = SynthesisQuestion.model_validate(draft.model_dump(exclude={"reference_plan", "alternative_plans"}))
    nodes = [
        {
            "node_id": f"n{i}",
            "kind": "observation",
            "statement": step["observation"]["records"][0]["abstract"],
            "scope": "Limited to the study described in the source",
            "premise_ids": [],
            "citations": [{"step_id": step["local_id"], "quote": step["observation"]["records"][0]["abstract"]}],
        }
        for i, step in enumerate(steps)
    ]
    nodes.append(
        {
            "node_id": "joint",
            "kind": "synthesis",
            "statement": "Compare the measured outcome and applicability constraint without asserting causality.",
            "scope": "Cross-study comparison only",
            "premise_ids": ["n1", "n2"],
            "citations": [],
        }
    )
    support = [
        {"requirement_id": req.requirement_id, "node_ids": ["joint"] if len(req.evidence_steps) > 1 else [f"n{i}"]}
        for i, req in enumerate(draft.requirements)
    ]
    return EvidenceComposition.model_validate(
        {"evidence_graph": {"nodes": nodes, "requirement_support": support}, "draft": draft.model_dump()}
    ), steps


def test_shared_dependencies_keep_exact_material_mapping_without_claiming_semantic_verification():
    value, steps = graph_case()
    original = deepcopy(value.model_dump())
    report = validate_evidence_graph(value, steps)
    assert report["structurally_valid"]
    assert report["semantic_status"] == "not_checked"
    assert report["used_evidence_steps"] == ["r0", "r1", "r2"]
    assert value.model_dump() == original


@pytest.mark.parametrize(
    "defect",
    [
        "cycle",
        "unknown_node",
        "duplicate",
        "hidden_evidence",
        "fake_quote",
        "wrong_source",
        "missing_binding",
        "different_materials",
        "gap_used",
    ],
)
def test_graph_rejects_broken_support(defect):
    value, steps = graph_case()
    graph = value.evidence_graph
    if defect == "cycle":
        graph.nodes[1].kind = "synthesis"
        graph.nodes[1].premise_ids = ["joint", "n2"]
    elif defect == "unknown_node":
        graph.nodes[-1].premise_ids.append("unknown")
    elif defect == "duplicate":
        graph.nodes.append(graph.nodes[0].model_copy(deep=True))
    elif defect == "hidden_evidence":
        steps = steps[1:]
    elif defect == "fake_quote":
        graph.nodes[0].citations[0].quote = "Invented evidence that the source does not contain."
    elif defect == "wrong_source":
        graph.nodes[0].citations[0].step_id = "r1"
    elif defect == "missing_binding":
        graph.requirement_support.pop()
    elif defect == "different_materials":
        graph.requirement_support[0].node_ids = ["n1"]
    else:
        graph.nodes[0].kind = "gap"
        graph.nodes[0].citations = []
    assert not validate_evidence_graph(value, steps)["structurally_valid"]


def test_unused_gap_is_retained_without_becoming_answer_evidence():
    value, steps = graph_case()
    value.evidence_graph.nodes.append(
        value.evidence_graph.nodes[0].model_copy(update={"node_id": "gap", "kind": "gap", "citations": []})
    )
    report = validate_evidence_graph(value, steps)
    assert report["structurally_valid"] and report["gap_count"] == 1


def test_evidence_graph_is_opt_in_for_integrative_mode_only():
    assert RunRequest(research_scope="A scope").composition_mode == "direct"
    with pytest.raises(ValidationError):
        RunRequest(research_scope="A scope", research_mode="open", composition_mode="evidence_graph")


@pytest.mark.parametrize("invalid", [False, True])
async def test_engine_uses_one_composition_call_and_persists_graph_without_public_leakage(store, invalid):
    composition, steps = graph_case()
    if invalid:
        composition.evidence_graph.nodes[0].citations[0].quote = "This result was never present in the observed source."
    calls = []

    class Fixture(ScriptedGateway):
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            calls.append(slot)
            assert schema is EvidenceComposition
            return composition

    owner = "graph-worker"
    settings = Settings(embedded_worker=False)
    async with httpx.AsyncClient() as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        app = create_app(settings)
        app.state.store, app.state.worker = store, engine
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            response = await api.post(
                "/api/runs",
                json={"research_scope": "Evidence graph composition fixture", "composition_mode": "evidence_graph"},
            )
            assert response.status_code == 201
            run = response.json()
            assert run["request"]["composition_mode"] == "evidence_graph"
        store.claim(owner)
        for step in steps:
            store.save_step(run["id"], run["id"] + ":research", "construction", step)
        engine.change(
            run["id"],
            "compose",
            research_brief_ref=store.put({}),
            aspect_findings=[
                {"aspect_id": "one", "label": "Observed study findings", "evidence_step_ids": ["r0", "r1", "r2"]}
            ],
        )
        await engine.compose(run["id"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            events = (await api.get(f"/api/runs/{run['id']}/events")).json()["events"]
            event = next(e for e in events if e["kind"] == "composition.evidence_graph")
            graph_material = await api.get("/api/materials/" + event["data"]["content_ref"])
            assert graph_material.status_code == 200
            assert graph_material.json()["validation"]["structurally_valid"] != invalid
    assert calls == ["draft"]
    result = store.run(run["id"])
    assert result["phase"] == ("next" if invalid else "replay")
    with store.connect() as db:
        artifact = db.execute(
            "SELECT payload_ref FROM artifacts WHERE run_id=%s AND kind=%s", (run["id"], "composition.evidence_graph")
        ).fetchone()
    assert artifact is not None
    saved = store.get(artifact["payload_ref"])
    assert saved["validation"]["structurally_valid"] != invalid
    if not invalid:
        assert "evidence_graph" not in store.get(result["cursor"]["draft_ref"])


async def test_composition_budget_counts_schema_before_dispatch_with_fallback_tokenizer(store):
    _, steps = graph_case()
    for step in steps:
        record = step["observation"]["records"][0]
        step["observation"]["records"] = [
            {**record, "id": f"record{i}", "abstract": "Observed condition. " + "x" * 2981} for i in range(4)
        ]
    settings = Settings()
    settings.model.context_window = (
        settings.model.work_tokens + settings.model.output_tokens + settings.model.safety_tokens
    )
    run = store.create_run(RunRequest(research_scope="Schema budget fixture", composition_mode="evidence_graph"))
    owner = "budget-worker"
    store.claim(owner)
    for step in steps:
        store.save_step(run["id"], run["id"] + ":research", "construction", step)
    counts = []

    class ReachedComposer(Exception):
        pass

    class Fixture(Gateway):
        async def count(self, messages):
            result = await super().count(messages)
            assert result[1] == "conservative_utf8_estimate"
            counts.append(result[0])
            return result

        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            tokens, _ = await self.count(contract_messages(schema, messages))
            assert tokens <= self.config.work_tokens
            assert tokens + self.config.output_tokens + self.config.safety_tokens <= self.config.context_window
            raise ReachedComposer

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
        engine = Engine(store, Fixture(settings.model, store, client, owner), Registry(settings, store, client), owner)
        engine.change(
            run["id"],
            "compose",
            research_brief_ref=store.put({}),
            aspect_findings=[
                {"aspect_id": "one", "label": "Observed evidence", "evidence_step_ids": ["r0", "r1", "r2"]}
            ],
        )
        with pytest.raises(ReachedComposer):
            await engine.compose(run["id"])
    assert counts[0] > settings.model.work_tokens
    assert counts[-1] < counts[0]
