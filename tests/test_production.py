import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from factory.contracts import Budget, ProductionRequest, ProposedScope, RunRequest, ScopeBatch, uid, utcnow
from factory.engine import Engine
from factory.model import BudgetExceeded, Gateway, ModelFailure
from factory.production import Production, scope_fingerprint
from factory.settings import Settings
from factory.sources.registry import Registry


def seed_scopes(store, key, count=4):
    with store.connect() as db:
        for index in range(count):
            scope = ProposedScope(
                research_scope=f"Distinct biomedical research scope {index}",
                field=f"field {index}",
                rationale="Independent evidence needs for this field",
            )
            db.execute(
                "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s)",
                (uid("scope_"), key, scope_fingerprint(scope.research_scope), scope.model_dump_json(), utcnow()),
            )


def test_concurrent_schedulers_admit_one_planner_and_bounded_research(store):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=3))["id"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: service.tick(), range(2)))
    jobs = service.jobs(key)
    assert len(jobs) == 1 and jobs[0]["kind"] == "planner"
    store.update_run(jobs[0]["run_id"], status="completed")
    seed_scopes(store, key, 3)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: service.tick(), range(2)))
    detail = service.detail(key)
    assert detail["counts"]["active_scopes"] == 2
    assert detail["counts"]["pending_scopes"] == 1
    research = [j for j in service.jobs(key) if j["kind"] == "research"]
    store.update_run(research[0]["run_id"], status="failed", error="Unsupported evidence")
    service.tick()
    assert service.detail(key)["counts"]["dispatched_scopes"] == 3
    assert service.detail(key)["counts"]["active_scopes"] == 2
    for job in service.jobs(key):
        store.update_run(job["run_id"], status="completed_with_gaps")
    service.tick()
    assert service.detail(key)["status"] == "completed"


def test_pause_resume_fences_dispatch_and_rejects_inflight_pause_race(store):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=2))["id"]
    seed_scopes(store, key, 2)
    service.tick()
    active = store.claim("worker")
    service.control(key, "pause")
    service.tick()
    assert service.detail(key)["counts"]["dispatched_scopes"] == 2
    with pytest.raises(ValueError, match="still pausing"):
        service.control(key, "resume")
    assert service.detail(key)["status"] == "paused"
    store.worker_update(active["id"], "worker", status="paused")
    store.release(active["id"], "worker")
    service.control(key, "resume")
    assert all(store.run(j["run_id"])["pause_requested"] == 0 for j in service.jobs(key))
    assert all(store.run(j["run_id"])["cursor"]["attempt"] == 1 for j in service.jobs(key))


@pytest.mark.parametrize("call_status", ["indeterminate", "failed"])
def test_daily_admission_retains_unknown_dispatched_cost_and_resets_next_day(store, call_status):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=2, daily_token_budget=1200000))["id"]
    seed_scopes(store, key, 2)
    service.tick()
    detail = service.detail(key)
    assert detail["status"] == "waiting_budget"
    assert detail["counts"]["active_scopes"] == 1
    run_id = service.jobs(key)[0]["run_id"]
    store.start_call("uncertain", run_id, "model", "fixture", {})
    store.finish_call("uncertain", call_status, usage={"physical_requests": 1, "usage_unknown": True})
    store.update_run(run_id, status="failed")
    service.tick()
    assert service.detail(key)["counts"]["dispatched_scopes"] == 1
    assert service.detail(key)["usage"]["reserved_tokens"] > 800000
    with store.connect() as db:
        db.execute("UPDATE calls SET started='2000-01-01T00:00:00+00:00' WHERE id='uncertain'")
    service.tick()
    assert service.detail(key)["counts"]["dispatched_scopes"] == 2


def test_successful_planners_do_not_hide_empty_research_streak(store):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(consecutive_empty_limit=2))["id"]
    seed_scopes(store, key, 2)
    service.tick()
    for job in service.jobs(key):
        store.update_run(job["run_id"], status="completed" if job["kind"] == "planner" else "completed_with_gaps")
    service.tick()
    assert service.detail(key)["status"] == "paused"
    assert "Consecutive" in service.detail(key)["error"]
    service.control(key, "resume")
    service.tick()
    assert service.detail(key)["status"] == "running"
    assert any(j["status"] == "queued" for j in service.jobs(key))


async def test_scope_selector_is_an_agent_with_source_and_history_context_and_dedup(store):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=2))["id"]
    service.tick()
    run = store.claim("selector")
    item = ProposedScope(
        research_scope="Autoimmune neuroinflammation and functional biomarkers",
        field="neuroimmunology",
        rationale="Connect independent mechanistic and clinical information",
    )

    class Selector:
        async def ask(self, run_id, session_id, role, slot, schema, messages, **kwargs):
            assert role == "scope_selection"
            payload = json.loads(messages[1]["content"])
            assert payload["count"] == 2
            assert "available_sources" in payload and "recent_results" in payload
            return ScopeBatch(scopes=[item, item.model_copy(update={"research_scope": item.research_scope.upper()})])

    await service.select_scopes(run["id"], Selector(), Registry(Settings(), store, None), "selector")
    store.release(run["id"], "selector")
    assert store.run(run["id"])["status"] == "completed"
    assert service.detail(key)["counts"]["pending_scopes"] == 1
    service.tick()
    assert service.detail(key)["counts"]["dispatched_scopes"] == 1
    assert len([j for j in service.jobs(key) if j["kind"] == "planner"]) == 2


def test_only_system_interrupted_jobs_resume_automatically(store):
    service = Production(store, Settings())
    key = service.create(ProductionRequest(max_scopes=2))["id"]
    seed_scopes(store, key, 2)
    service.tick()
    jobs = service.jobs(key)
    store.update_run(jobs[0]["run_id"], status="paused", pause_requested=1, error="Worker stopped; resume explicitly")
    store.update_run(jobs[1]["run_id"], status="paused", pause_requested=1, error=None)
    service.tick()
    assert store.run(jobs[0]["run_id"])["status"] == "queued"
    assert store.run(jobs[1]["run_id"])["status"] == "paused"


async def test_model_capacity_is_shared_across_gateway_instances(store):
    settings = Settings()
    active, peak = 0, 0
    batch = ScopeBatch(
        scopes=[
            ProposedScope(
                research_scope="A biomedical scope from actual agent fixture",
                field="biology",
                rationale="Bounded capacity fixture output",
            )
        ]
    )

    async def respond(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.08)
        active -= 1
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": batch.model_dump_json()}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300},
            },
        )

    class CountedGateway(Gateway):
        async def count(self, messages):
            return 200, "fixture"

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runs = [store.create_run(RunRequest(research_scope=f"capacity fixture {i}")) for i in range(4)]
        await asyncio.gather(
            *(
                CountedGateway(settings.model, store, client).ask(r["id"], r["id"], "fixture", "1", ScopeBatch, [])
                for r in runs
            )
        )
    assert peak == 2
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM resource_leases").fetchone()["n"] == 0


def test_source_pacing_is_shared_across_threads(store):
    with ThreadPoolExecutor(3) as pool:
        waits = sorted(pool.map(lambda _: store.pace_request("eutils.ncbi.nlm.nih.gov", 0.4), range(3)))
    assert waits[0] < 0.15
    assert waits[1] > 0.2
    assert waits[2] > 0.55


async def test_each_unknown_model_attempt_consumes_estimated_budget(store):
    settings = Settings()
    service = Production(store, settings)
    key = service.create(ProductionRequest(max_scopes=1, budget=Budget(max_total_tokens=2000)))["id"]
    seed_scopes(store, key, 1)
    service.tick()
    run_id = service.jobs(key)[0]["run_id"]

    class CountedGateway(Gateway):
        async def count(self, messages):
            return 200, "fixture"

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500))) as client:
        gateway = CountedGateway(settings.model, store, client)
        for attempt in range(2):
            store.update_run(run_id, cursor={"attempt": attempt})
            with pytest.raises(ModelFailure):
                await gateway.ask(run_id, run_id, "fixture", "one", ScopeBatch, [], output_tokens=1024)
        store.update_run(run_id, cursor={"attempt": 2})
        with pytest.raises(BudgetExceeded):
            await gateway.ask(run_id, run_id, "fixture", "one", ScopeBatch, [], output_tokens=1024)
    assert store.usage(run_id)["estimated_tokens"] == 2448
    assert store.usage(run_id)["total_tokens"] == 0
    store.update_run(run_id, status="failed")
    assert service.detail(key)["usage"]["today_estimated_tokens"] == 2448
    assert service.detail(key)["usage"]["reserved_tokens"] == 0


async def test_parallel_research_initializes_fresh_checkpoint_schema(store):
    class EmptyResearch(Engine):
        async def research(self, run_id):
            self.write(run_id, status="completed")

    for i in range(2):
        store.create_run(RunRequest(research_scope=f"Fresh checkpoint concurrency {i}"))
    runs = [store.claim(f"owner-{i}") for i in range(2)]
    await asyncio.gather(*(EmptyResearch(store, None, None, r["lease_owner"]).process(r["id"]) for r in runs))
    assert all(store.run(r["id"])["status"] == "completed" for r in runs)
