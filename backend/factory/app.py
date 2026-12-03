from __future__ import annotations

import asyncio
import json
import io
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .contracts import Action, Budget, ExportRequest, ImportedProduction, ProductionRequest, RunRequest, ScopeImport, uid, utcnow
from .exporter import export_dataset
from .production import Production
from .settings import Settings, load_settings, save_settings
from .store import Store, canonical
from .strategies import STRATEGIES
from .strategies import catalog as strategy_catalog
from .synthesis import count_integrative, is_integrative
from .worker import WorkerPool


class ResumeRequest(BaseModel):
    budget: Budget | None = None


class ResumeInterruptedRequest(BaseModel):
    production_id: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    initial = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(initial.workspace_path, initial.database)
        async with httpx.AsyncClient(
            trust_env=False,
            headers={"User-Agent": "RetrievalDataFactory/0.1"},
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        ) as client, httpx.AsyncClient(
            trust_env=False,
            proxy=initial.source_proxy or None,
            headers={"User-Agent": "RetrievalDataFactory/0.1"},
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        ) as source_client:
            pool = WorkerPool(initial, store, client, source_client=source_client)
            worker = pool.workers[0]
            app.state.settings, app.state.store, app.state.worker = initial, store, worker
            app.state.worker_pool = pool
            app.state.source_health = {}
            task = asyncio.create_task(pool.serve()) if initial.embedded_worker else None
            app.state.worker_task = task
            try:
                yield
            finally:
                await pool.stop()
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                store.close()

    app = FastAPI(
        title="Retrieval Data Factory",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=initial.allowed_origins,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type"],
    )

    def store() -> Store:
        return app.state.store

    def find_run(run_id: str) -> dict[str, Any]:
        try:
            return store().run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc

    @app.get("/api/health")
    async def health():
        task = app.state.worker_task
        return {
            "status": "worker_failed" if task and task.done() and not task.cancelled() else "ok",
            "version": "0.1.0",
            "workspace": str(store().root),
            "embedded_worker": app.state.settings.embedded_worker,
            "running": sum(r["status"] in {"running", "pausing"} for r in store().runs()),
        }

    @app.get("/api/model/health")
    async def model_health():
        return await app.state.worker.gateway.health()

    @app.get("/api/sources")
    async def sources():
        return [
            {**row, "health": app.state.source_health.get(row["source_id"])}
            for row in app.state.worker.registry.catalog()
        ]

    @app.post("/api/sources/{source_id}/check")
    async def check_source(source_id: str):
        catalog = app.state.worker.registry.catalog()
        profile = next((s for s in catalog if s["source_id"] == source_id), None)
        if not profile:
            raise HTTPException(404, "Unknown source")
        if not profile["configured"]:
            result = {"available": False, "status": "unavailable", "message": profile["configuration_message"]}
        else:
            checks = {
                "primekg": ("graph.resolve", {"name": "EGFR", "limit": 2}),
                "ctd": ("external.records.search", {"query": "aspirin", "limit": 1}),
                "pubmed": ("external.documents.search", {"query": "EGFR", "limit": 1}),
                "europe_pmc": ("external.documents.search", {"query": "EGFR", "limit": 1}),
                "hgnc": ("external.records.lookup", {"name": "EGFR"}),
                "ncbi_gene": ("external.records.lookup", {"id": "1956"}),
                "ensembl": ("external.records.lookup", {"id": "ENSG00000146648"}),
                "pubtator": ("external.documents.read", {"id": "33795871", "limit": 1}),
                "web": ("external.documents.search", {"query": "EGFR cancer research", "limit": 1}),
                "fda_labels": ("external.records.search", {"query": "osimertinib", "limit": 1}),
                "fda_approvals": ("external.records.search", {"query": "TAGRISSO", "limit": 1}),
                "doi_fulltext": ("external.documents.read", {"doi": "10.1371/journal.pone.0000001", "limit": 1}),
            }
            capability, args = checks[source_id]
            probe_owner = uid("probe_")
            probe = store().create_run(
                RunRequest(research_scope="Source connectivity check: " + source_id, target_count=1),
                status="checking",
                phase="source_check",
                lease_owner=probe_owner,
            )
            try:
                step = await app.state.worker.registry.execute(
                    Action(step_id="check", capability_id=capability, source_id=source_id, semantic_args=args),
                    probe["id"],
                    probe["id"] + ":check",
                    "source_check",
                    {},
                    [source_id],
                )
                result = {
                    "available": step["status"] in {"succeeded", "empty"},
                    "status": step["status"],
                    "probe_run_id": probe["id"],
                    "message": step["observation"].get("error", "Connection and response recorded"),
                }
                store().update_run(probe["id"], status="checked", stats=store().usage(probe["id"]))
            except asyncio.CancelledError:
                store().interrupt_calls(probe["id"], probe_owner)
                store().update_run(probe["id"], status="failed", error="Source check interrupted")
                raise
            except Exception as exc:
                result = {"available": False, "status": "failed", "message": str(exc)[:700]}
                store().update_run(probe["id"], status="failed", error=str(exc)[:1000])
            finally:
                store().release(probe["id"], probe_owner)
        app.state.source_health[source_id] = result
        return result

    @app.get("/api/settings")
    async def settings_view():
        return app.state.settings.model_dump()

    @app.put("/api/settings")
    async def settings_update(value: Settings):
        if any(p["status"] in {"running", "waiting_budget"} for p in Production(store(), app.state.settings).rows()):
            raise HTTPException(409, "Pause continuous productions before changing configuration")
        if any(r["status"] in {"running", "pausing", "queued", "checking"} for r in store().runs()):
            raise HTTPException(409, "Pause active/queued runs before changing source or model configuration")
        if value.workspace_path != store().root:
            raise HTTPException(409, "Changing workspace requires restarting the API/worker")
        if (
            value.embedded_worker != app.state.settings.embedded_worker
            or value.worker_concurrency != app.state.settings.worker_concurrency
            or value.allowed_origins != app.state.settings.allowed_origins
            or value.database != app.state.settings.database
        ):
            raise HTTPException(409, "Changing worker mode or allowed origins requires a restart")
        save_settings(value)
        app.state.settings = value
        for worker in app.state.worker_pool.workers:
            worker.settings = value
            worker.gateway.config = value.model
            worker.registry.settings = value
        app.state.source_health = {}
        return {"saved": True}

    def production() -> Production:
        return Production(store(), app.state.settings)

    @app.get("/api/productions")
    async def productions():
        service = production()
        rows = await asyncio.to_thread(service.rows)
        return [{**row, "config": json.loads(row["config"])} for row in rows]

    @app.get("/api/productions/export-summaries")
    async def production_export_summaries():
        return await asyncio.to_thread(production().export_summaries)

    @app.post("/api/productions", status_code=201)
    async def create_production(value: ProductionRequest):
        known = {p["source_id"] for p in app.state.worker.registry.catalog()}
        if not set(value.source_ids) <= known or not app.state.worker.registry.candidates(value.source_ids):
            raise HTTPException(422, "Select configured sources")
        available = {s["strategy_id"] for s in strategy_catalog(app.state.worker.registry.candidates(value.source_ids)) if s["available"]}
        if not set(value.allowed_strategies) <= available:
            raise HTTPException(422, "An allowed strategy requires capabilities missing from selected sources")
        try:
            return production().create(value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/productions/from-scopes", status_code=201)
    async def create_imported_production(value: ImportedProduction):
        if value.config.topic_source != "imported":
            raise HTTPException(422, "Imported production requires imported topics")
        known = {p["source_id"] for p in app.state.worker.registry.catalog()}
        if not set(value.config.source_ids) <= known or not app.state.worker.registry.candidates(value.config.source_ids):
            raise HTTPException(422, "Select configured sources")
        available = {s["strategy_id"] for s in strategy_catalog(app.state.worker.registry.candidates(value.config.source_ids)) if s["available"]}
        if not set(value.config.allowed_strategies) <= available:
            raise HTTPException(422, "An allowed strategy requires capabilities missing from selected sources")
        if any(scope.strategy_id and scope.strategy_id not in available for scope in value.scopes):
            raise HTTPException(422, "A topic strategy requires capabilities missing from selected sources")
        try:
            return production().create(value.config, value.scopes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/topic-skill/download")
    async def download_topic_skill():
        skill = Path(__file__).resolve().parents[2] / "skills" / "biomedical-topic-generation" / "SKILL.md"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.write(skill, "biomedical-topic-generation/SKILL.md")
        archive.seek(0)
        return StreamingResponse(archive, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="biomedical-topic-generation.zip"',
        })

    @app.get("/api/productions/{production_id}")
    async def production_detail(production_id: str):
        try:
            return await asyncio.to_thread(production().detail, production_id)
        except KeyError as exc:
            raise HTTPException(404, "Production not found") from exc

    @app.get("/api/productions/{production_id}/jobs")
    async def production_jobs(
        production_id: str, status: str = "all",
        page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
    ):
        try:
            return production().job_page(production_id, status, page, page_size)
        except KeyError as exc:
            raise HTTPException(404, "Production not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/productions/{production_id}/scopes")
    async def import_production_scopes(production_id: str, value: ScopeImport):
        try:
            config = ProductionRequest.model_validate(production().detail(production_id)["config"])
            available = {s["strategy_id"] for s in strategy_catalog(app.state.worker.registry.candidates(config.source_ids)) if s["available"]}
            if any(scope.strategy_id and scope.strategy_id not in available for scope in value.scopes):
                raise HTTPException(422, "A topic strategy requires capabilities missing from selected sources")
            return production().import_scopes(production_id, value.scopes)
        except KeyError as exc:
            raise HTTPException(404, "Production not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/productions/{production_id}/{action}")
    async def production_control(production_id: str, action: str):
        try:
            if action == "export":
                production().detail(production_id)
                ids = production().run_ids(production_id)
                if not ids:
                    raise ValueError("No research runs yet")
                config = ProductionRequest.model_validate(production().detail(production_id)["config"])
                return await asyncio.to_thread(
                    export_dataset,
                    store(),
                    ExportRequest(
                        run_ids=ids,
                        collections=["core", "incidental"],
                        languages=["en", "zh"] if config.translate else ["en"],
                        training_purpose="planner_minimal",
                        include_evidence=False,
                    ),
                )
            return production().control(production_id, action)
        except KeyError as exc:
            raise HTTPException(404, "Production not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/strategies")
    async def strategies(source_ids: Annotated[list[str] | None, Query()] = None):
        return strategy_catalog(app.state.worker.registry.candidates(source_ids))

    @app.post("/api/runs", status_code=201)
    async def create_run(value: RunRequest):
        known = {p["source_id"] for p in app.state.worker.registry.catalog()}
        if not set(value.source_ids) <= known:
            raise HTTPException(422, "Run selected an unknown source")
        if not app.state.worker.registry.candidates(value.source_ids):
            raise HTTPException(422, "No configured source selected")
        if value.orchestration_mode in STRATEGIES:
            options = strategy_catalog(app.state.worker.registry.candidates(value.source_ids))
            if not any(s["strategy_id"] == value.orchestration_mode and s["available"] for s in options):
                raise HTTPException(422, "Selected strategy requires an available graph capability")
        return store().create_run(value)

    @app.get("/api/runs")
    async def runs():
        return [r for r in store().runs() if r["phase"] != "source_check" and r["status"] != "checked"]

    @app.get("/api/runs/{run_id}")
    async def run_detail(run_id: str):
        run = find_run(run_id)
        samples = store().samples(run_id)
        run["usage"] = store().usage(run_id)
        run["counts"] = {
            key: sum(s["collection"] == key for s in samples) for key in ("core", "auxiliary", "incidental")
        }
        run["counts"]["integrative"] = count_integrative(store(), samples)
        brief_ref = run["cursor"].get("research_brief_ref")
        run["research_agenda"] = store().get(brief_ref) if brief_ref else None
        run["aspect_findings"] = run["cursor"].get("aspect_findings", [])
        run["translation_pending"] = sum(not s["translation_ref"] for s in samples)
        return run

    @app.post("/api/runs/{run_id}/pause")
    async def pause(run_id: str):
        run = find_run(run_id)
        if run["status"] == "queued":
            store().update_run(run_id, status="paused", pause_requested=1)
        elif run["status"] in {"running", "pausing"}:
            store().update_run(run_id, status="pausing", pause_requested=1)
        elif run["status"] != "paused":
            raise HTTPException(409, "Run is not active")
        return find_run(run_id)

    def resume_run(run_id: str, value: ResumeRequest | None = None) -> dict[str, Any]:
        run = find_run(run_id)
        if run["status"] not in {"paused", "failed", "budget_exhausted", "completed_with_gaps"}:
            raise HTTPException(409, "Run cannot be resumed from this state")
        cursor = run["cursor"]
        cursor["attempt"] = cursor.get("attempt", 0) + 1
        if run["status"] == "completed_with_gaps":
            run["phase"] = "research"
        request = RunRequest.model_validate(run["request"])
        if value and value.budget:
            request = request.model_copy(update={"budget": value.budget})
        with store().connect() as db:
            updated = db.execute(
                "UPDATE runs SET status='queued',pause_requested=0,lease_owner=NULL,lease_until=NULL,error=NULL,cursor=%s,phase=%s,request=%s,updated=%s WHERE id=%s AND status=%s",
                (canonical(cursor), run["phase"], request.model_dump_json(), utcnow(), run_id, run["status"]),
            ).rowcount
            if updated:
                db.execute(
                    "UPDATE productions SET status='running',updated=%s WHERE status='waiting_topics' "
                    "AND id IN (SELECT production_id FROM production_jobs WHERE run_id=%s)",
                    (utcnow(), run_id),
                )
        if not updated:
            raise HTTPException(409, "Run state changed; refresh before resuming")
        store().event(
            run_id,
            "run.resumed",
            {
                "new_attempt": cursor["attempt"],
                "notice": "Any uncertain read-only requests get a separately recorded attempt; completed observations are reused.",
            },
        )
        return find_run(run_id)

    @app.post("/api/runs/resume-interrupted")
    async def resume_interrupted(value: ResumeInterruptedRequest | None = None):
        production_id = value.production_id if value else None
        with store().connect() as db:
            if production_id:
                production = db.execute("SELECT status FROM productions WHERE id=%s", (production_id,)).fetchone()
                if not production:
                    raise HTTPException(404, "Production not found")
                if production["status"] in {"paused", "completed"}:
                    raise HTTPException(409, "Resume the paused production first; completed productions cannot be restarted")
                rows = db.execute(
                    "SELECT r.id FROM runs r JOIN production_jobs j ON j.run_id=r.id "
                    "WHERE j.production_id=%s AND r.status IN ('failed','budget_exhausted') ORDER BY r.created",
                    (production_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT r.id FROM runs r LEFT JOIN production_jobs j ON j.run_id=r.id "
                    "LEFT JOIN productions p ON p.id=j.production_id "
                    "WHERE r.status IN ('failed','budget_exhausted') AND r.phase!='source_check' "
                    "AND (p.id IS NULL OR p.status NOT IN ('paused','completed')) ORDER BY r.created"
                ).fetchall()
        resumed = []
        for row in rows:
            try:
                resume_run(row["id"])
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
            else:
                resumed.append(row["id"])
        return {"resumed": len(resumed), "run_ids": resumed}

    @app.post("/api/runs/{run_id}/resume")
    async def resume(run_id: str, value: ResumeRequest | None = None):
        return resume_run(run_id, value)

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, after: int = Query(default=0, ge=0)):
        find_run(run_id)
        values = store().events(run_id, after)
        return {"events": values, "cursor": values[-1]["id"] if values else after}

    @app.get("/api/runs/{run_id}/steps")
    async def steps(run_id: str):
        find_run(run_id)
        return store().steps(run_id)

    @app.get("/api/runs/{run_id}/contexts")
    async def contexts(run_id: str):
        find_run(run_id)
        return store().contexts(run_id)

    @app.get("/api/contexts/{context_id}")
    async def context_detail(context_id: str):
        with store().connect() as db:
            row = db.execute("SELECT * FROM contexts WHERE id=%s", (context_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Context not found")
        result = {**dict(row), "manifest": store().get(row["manifest_ref"])}
        result["messages"] = [
            {"role": m["role"], "content": store().get(m["content_ref"])} for m in result["manifest"]["messages"]
        ]
        return result

    @app.get("/api/samples")
    async def samples(run_id: str | None = None, collection: str | None = None,
                      integrative: bool = False, query: str = "",
                      page: int = Query(default=1, ge=1), page_size: int = Query(default=30, ge=1, le=100)):
        return await asyncio.to_thread(store().sample_page, run_id, collection, integrative, query, page, page_size)

    @app.get("/api/samples/counts")
    async def sample_counts():
        return await asyncio.to_thread(store().sample_counts_by_run)

    @app.get("/api/samples/{sample_id}")
    async def sample_detail(sample_id: str):
        try:
            return store().sample(sample_id)
        except KeyError as exc:
            raise HTTPException(404, "Sample not found") from exc

    @app.post("/api/samples/{sample_id}/translate")
    async def retry_translation(sample_id: str):
        try:
            sample = store().sample(sample_id)
        except KeyError as exc:
            raise HTTPException(404, "Sample not found") from exc
        if sample.get("translation"):
            return {"completed": True, "sample_id": sample_id}
        job = store().create_run(
            RunRequest(research_scope="Translate existing sample " + sample_id, target_count=1),
            phase="translate",
            cursor={"translation_only": True, "sample_id": sample_id},
        )
        return {"run_id": job["id"], "sample_id": sample_id}

    @app.post("/api/datasets/export")
    async def dataset_export(value: ExportRequest):
        return await asyncio.to_thread(export_dataset, store(), value)

    @app.get("/api/datasets")
    async def datasets():
        with store().connect() as db:
            return [
                json.loads(row["payload"]) for row in db.execute("SELECT payload FROM exports ORDER BY created DESC")
            ]

    @app.get("/api/datasets/{export_id}/download")
    async def download(export_id: str, filename: str = "dataset.zip"):
        with store().connect() as db:
            row = db.execute("SELECT payload FROM exports WHERE id=%s", (export_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Export not found")
        metadata = json.loads(row["payload"])
        if filename not in {"dataset.zip", "manifest.json", *metadata["files"].keys()}:
            raise HTTPException(404, "File is not part of this export")
        return FileResponse(store().root / "exports" / export_id / filename, filename=filename)

    @app.get("/api/materials/{content_digest}")
    async def material(content_digest: str):
        try:
            return store().get(content_digest)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(404, "Material not found") from exc

    return app
