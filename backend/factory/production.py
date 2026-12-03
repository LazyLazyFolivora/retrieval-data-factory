from __future__ import annotations

import json
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .contracts import (
    Action,
    Budget,
    DiscoveryPlan,
    ProductionRequest,
    ProposedScope,
    RunRequest,
    ScopeBatch,
    uid,
    utcnow,
)
from .model import Gateway, ModelFailure
from .settings import Settings
from .store import LeaseLost, Store, canonical, digest
from .strategies import catalog as strategy_catalog
from .synthesis import is_integrative
from .training_handoff import task_variant_key

ACTIVE = {"queued", "running", "pausing", "paused"}
PLANNER_BUDGET = Budget()
DISCOVERY_SOURCES = ("primekg", "ctd", "hgnc", "ncbi_gene", "fda_labels", "fda_approvals", "pubmed", "web")


def scope_fingerprint(scope: str) -> str:
    return digest(" ".join(unicodedata.normalize("NFKC", scope).casefold().split()))


def fair_scopes(scopes: list[dict], counts: dict[str, int], slots: int) -> list[dict]:
    """Prefer underrepresented strategies among ready scopes; preserve age on ties."""
    counts = dict(counts)
    pending, chosen = list(scopes), []
    while pending and len(chosen) < max(0, slots):
        index = min(range(len(pending)), key=lambda i: counts.get(json.loads(pending[i]["payload"]).get("strategy_id") or "general", 0))
        scope = pending.pop(index)
        strategy = json.loads(scope["payload"]).get("strategy_id") or "general"
        counts[strategy] = counts.get(strategy, 0) + 1
        chosen.append(scope)
    return chosen


def discovery_seed(source_id: str, record: dict) -> dict | None:
    if not isinstance(record, dict):
        return None
    names = record.get("openfda") or {}
    if not isinstance(names, dict):
        names = {}
    generic_names = names.get("generic_name") or []
    brand_names = names.get("brand_name") or []
    if isinstance(generic_names, str):
        generic_names = [generic_names]
    if isinstance(brand_names, str):
        brand_names = [brand_names]
    title = next((value for value in (
        record.get("title"), record.get("name"), record.get("symbol"),
        record.get("chemical_name"), record.get("disease_name"),
        generic_names[0] if generic_names else None,
        brand_names[0] if brand_names else None,
    ) if isinstance(value, str) and value.strip()), None)
    if not title:
        return None
    if source_id == "ctd" and record.get("chemical_name") and record.get("disease_name"):
        title = f"{record['chemical_name']} — {record['disease_name']}"
    reference = (record.get("record_id") or record.get("entity_ref") or record.get("hgnc_id")
                 or record.get("application_number") or record.get("id")
                 or f"{source_id}:{digest(record)[:16]}")
    snippet = (record.get("snippet") or record.get("summary") or record.get("description")
               or record.get("indications_and_usage") or "")
    if source_id == "ctd":
        snippet = {"direct_evidence": record.get("direct_evidence"),
                   "inference_genes": record.get("inference_genes"),
                   "pubmed_ids": record.get("pubmed_ids")}
    return {
        "seed_ref": str(reference)[:120], "source_id": source_id, "title": title[:300],
        "date": str(record.get("pub_date") or record.get("effective_time") or "")[:40],
        "snippet": str(snippet)[:700], "url": str(record.get("url") or "")[:500],
    }


class Production:
    """Persistent scope selection and bounded job admission; research stays in Engine."""

    def __init__(self, store: Store, settings: Settings):
        self.store, self.settings = store, settings

    def create(self, config: ProductionRequest, scopes: list[ProposedScope] | None = None) -> dict:
        key, now = uid("production_"), utcnow()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO productions(id,config,status,created,updated,error) VALUES(%s,%s,'running',%s,%s,NULL)",
                (key, config.model_dump_json(), now, now),
            )
            for scope in scopes or []:
                payload = {**scope.model_dump(), "origin": "imported"}
                db.execute(
                    "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s) "
                    "ON CONFLICT(production_id,fingerprint) DO NOTHING",
                    (uid("scope_"), key, scope_fingerprint(scope.research_scope), canonical(payload), now),
                )
        return self.detail(key)

    def import_scopes(self, key: str, scopes: list[ProposedScope]) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT config,status FROM productions WHERE id=%s FOR UPDATE", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            config = ProductionRequest.model_validate_json(row["config"])
            if config.topic_source != "imported":
                raise ValueError("This production uses Agent-selected directions")
            if row["status"] == "completed":
                raise ValueError("Completed production cannot accept more directions")
            inserted = 0
            for scope in scopes:
                payload = {**scope.model_dump(), "origin": "imported"}
                inserted += db.execute(
                    "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s) "
                    "ON CONFLICT(production_id,fingerprint) DO NOTHING",
                    (uid("scope_"), key, scope_fingerprint(scope.research_scope), canonical(payload), utcnow()),
                ).rowcount
            if inserted and row["status"] == "waiting_topics":
                db.execute("UPDATE productions SET status='running',updated=%s,error=NULL WHERE id=%s", (utcnow(), key))
        return {"inserted": inserted, "duplicates": len(scopes) - inserted, "production": self.detail(key)}

    def rows(self) -> list[dict]:
        with self.store.connect() as db:
            return list(db.execute("SELECT * FROM productions ORDER BY created DESC LIMIT 50"))

    def export_summaries(self) -> list[dict]:
        """Small export-picker payload with exact deduplicated trainable task counts."""
        with self.store.connect() as db:
            return list(db.execute("""
                WITH recent AS (
                  SELECT id,created FROM productions ORDER BY created DESC LIMIT 50
                ), keys AS (
                  SELECT j.production_id,t.key
                  FROM production_jobs j JOIN recent p ON p.id=j.production_id
                  CROSS JOIN LATERAL jsonb_array_elements_text(
                    COALESCE(j.result::jsonb->'trainable_task_keys','[]'::jsonb)) AS t(key)
                  WHERE j.kind='research'
                  UNION ALL
                  SELECT j.production_id,s.trainable_task_key
                  FROM samples s JOIN production_jobs j ON j.run_id=s.run_id
                  JOIN runs r ON r.id=s.run_id
                  JOIN recent p ON p.id=j.production_id
                  WHERE j.kind='research' AND s.collection IN ('core','incidental')
                    AND r.status IN ('queued','running','pausing','paused')
                    AND s.trainable_task_key IS NOT NULL AND s.trainable_task_key!=''
                )
                SELECT p.id,p.created,COUNT(DISTINCT k.key) AS trainable
                FROM recent p LEFT JOIN keys k ON k.production_id=p.id
                GROUP BY p.id,p.created ORDER BY p.created DESC
            """))

    def jobs(self, key: str, limit: int = 100) -> list[dict]:
        with self.store.connect() as db:
            return list(
                db.execute(
                    "SELECT j.*,r.status,r.research_scope,r.error,r.created,r.updated,COALESCE(r.request::jsonb->>'orchestration_mode','general') AS strategy_id FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s ORDER BY r.created DESC LIMIT %s",
                    (key, limit),
                )
            )

    def job_page(self, key: str, status: str = "all", page: int = 1, page_size: int = 20) -> dict:
        states = {
            "active": ("queued", "running", "pausing"),
            "queued": ("queued",), "running": ("running", "pausing"),
            "failed": ("failed", "budget_exhausted"),
            "finished": ("completed", "completed_with_gaps"),
            "paused": ("paused",),
        }
        if status != "all" and status not in states:
            raise ValueError("Unknown job status filter")
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM productions WHERE id=%s", (key,)).fetchone():
                raise KeyError(key)
            where = "j.production_id=%s"
            args: list = [key]
            if status != "all":
                where += " AND r.status=ANY(%s)"
                args.append(list(states[status]))
            total = db.execute(
                "SELECT count(*) AS n FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE " + where,
                args,
            ).fetchone()["n"]
            rows = db.execute(
                "SELECT j.run_id,j.kind,j.result,r.research_scope,r.status,r.phase,r.error,r.created,r.updated,"
                "s.phase AS last_step_phase,s.capability_id AS last_step_capability,"
                "s.source_id AS last_step_source,s.created AS last_step_at,"
                "c.kind AS last_call_kind,c.status AS last_call_status,COALESCE(c.finished,c.started) AS last_call_at,"
                "CASE WHEN r.status='queued' THEN (SELECT count(*) FROM runs q WHERE q.status='queued' "
                "AND (q.created,q.id)<=(r.created,r.id)) ELSE NULL END AS queue_position "
                "FROM production_jobs j JOIN runs r ON r.id=j.run_id "
                "LEFT JOIN LATERAL (SELECT phase,capability_id,source_id,created FROM steps "
                "WHERE run_id=r.id ORDER BY sequence DESC LIMIT 1) s ON true "
                "LEFT JOIN LATERAL (SELECT kind,status,started,finished FROM calls "
                "WHERE run_id=r.id ORDER BY started DESC LIMIT 1) c ON true "
                "WHERE " + where + " ORDER BY r.created DESC,r.id DESC LIMIT %s OFFSET %s",
                (*args, page_size, (page - 1) * page_size),
            ).fetchall()
        return {"total": total, "page": page, "page_size": page_size,
                "jobs": [{**row, "result": json.loads(row["result"]) if row["result"] else None} for row in rows]}

    def strategy_coverage(self, key: str) -> list[dict]:
        with self.store.connect() as db:
            return list(db.execute(
                """SELECT COALESCE(r.request::jsonb->>'orchestration_mode','general') AS strategy_id,
                COUNT(*) AS attempts,
                COUNT(*) FILTER(WHERE r.status='failed') AS failed,
                COUNT(*) FILTER(WHERE r.status IN ('queued','running','pausing','paused')) AS active,
                COALESCE(SUM(COALESCE((j.result::jsonb->>'usable')::int,(j.result::jsonb->>'core')::int,0)),0) AS target_samples,
                COALESCE(SUM(u.tokens),0) AS total_tokens
                FROM production_jobs j JOIN runs r ON r.id=j.run_id
                LEFT JOIN LATERAL (SELECT SUM((usage::jsonb->>'total_tokens')::bigint) AS tokens
                                   FROM calls WHERE run_id=r.id) u ON true
                WHERE j.production_id=%s AND j.kind='research'
                GROUP BY COALESCE(r.request::jsonb->>'orchestration_mode','general')""", (key,)))

    def accounting(self, db, key: str) -> dict:
        day = utcnow()[:10]
        usage = db.execute(
            """SELECT COALESCE(SUM((c.usage::jsonb->>'total_tokens')::bigint),0) AS total_tokens,
              COALESCE(SUM((c.usage::jsonb->>'total_tokens')::bigint) FILTER(WHERE c.started>=%s),0) AS today_tokens,
              COALESCE(SUM((c.usage::jsonb->>'estimated_tokens')::bigint) FILTER(WHERE c.started>=%s),0) AS today_estimated_tokens,
              COUNT(*) FILTER(WHERE c.kind='model') AS model_calls,
              COUNT(*) FILTER(WHERE c.kind='tool') AS tool_calls,
              COUNT(*) FILTER(WHERE c.status='indeterminate') AS indeterminate_calls
              FROM calls c JOIN production_jobs j ON j.run_id=c.run_id WHERE j.production_id=%s""",
            (day, day, key),
        ).fetchone()
        # Reserve remaining budgets for every in-flight job, including work crossing midnight.
        # Uncertain dispatched requests retain the unused reservation for their current UTC day.
        held = db.execute(
            """SELECT COALESCE(SUM(GREATEST(0,j.reserved_tokens-COALESCE(u.used,0))),0) AS held
              FROM production_jobs j JOIN runs r ON r.id=j.run_id
              LEFT JOIN LATERAL (
                SELECT SUM(COALESCE((usage::jsonb->>'total_tokens')::bigint,0)+COALESCE((usage::jsonb->>'estimated_tokens')::bigint,0)) AS used,
                  BOOL_OR(kind='model' AND COALESCE((usage::jsonb->>'estimated_tokens')::bigint,0)=0 AND (status='indeterminate' OR (usage::jsonb->>'usage_unknown')::boolean IS TRUE) AND started>=%s) AS uncertain
                FROM calls WHERE run_id=j.run_id
              ) u ON TRUE WHERE j.production_id=%s AND (r.status=ANY(%s) OR u.uncertain)""",
            (day, key, list(ACTIVE)),
        ).fetchone()["held"]
        return {**{k: int(v) for k, v in usage.items()}, "reserved_tokens": int(held), "budget_day": day}

    def _trainable_keys(self, db, key: str) -> set[str]:
        keys = {row["key"] for row in db.execute(
            "SELECT DISTINCT t.key FROM production_jobs j "
            "CROSS JOIN LATERAL jsonb_array_elements_text(COALESCE(j.result::jsonb->'trainable_task_keys','[]'::jsonb)) AS t(key) "
            "WHERE j.production_id=%s AND j.kind='research'", (key,),
        )}
        active_samples = db.execute(
            "SELECT s.trainable_task_key FROM samples s JOIN production_jobs j ON j.run_id=s.run_id "
            "JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.kind='research' "
            "AND r.status=ANY(%s) AND s.collection IN ('core','incidental') "
            "AND s.trainable_task_key IS NOT NULL AND s.trainable_task_key!=''",
            (key, list(ACTIVE)),
        ).fetchall()
        for row in active_samples:
            keys.add(row["trainable_task_key"])
        return keys

    def detail(self, key: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM productions WHERE id=%s", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            config = ProductionRequest.model_validate_json(row["config"])
            usage = self.accounting(db, key)
            counts = db.execute(
                """SELECT COUNT(*) FILTER(WHERE kind='research') AS dispatched_scopes,
                  COUNT(*) FILTER(WHERE kind='research' AND r.status=ANY(%s)) AS active_scopes,
                  COUNT(*) FILTER(WHERE kind='research' AND j.result IS NOT NULL AND NOT(r.status=ANY(%s))) AS finished_scopes,
                  COUNT(*) FILTER(WHERE kind='research' AND COALESCE((j.result::jsonb->>'usable')::int,(j.result::jsonb->>'core')::int,0)>0) AS productive_scopes,
                  COALESCE(SUM(COALESCE((j.result::jsonb->>'usable')::int,(j.result::jsonb->>'core')::int,0)),0) AS usable,
                  COALESCE(SUM((j.result::jsonb->>'trainable')::int),0) AS trainable,
                  COALESCE(SUM((j.result::jsonb->>'integrative')::int),0) AS integrative,
                  COALESCE(SUM((j.result::jsonb->>'core')::int),0) AS core,
                  COALESCE(SUM((j.result::jsonb->>'incidental')::int),0) AS incidental,
                  COALESCE(SUM((j.result::jsonb->>'auxiliary')::int),0) AS auxiliary
                  FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s""",
                (list(ACTIVE), list(ACTIVE), key),
            ).fetchone()
            counts["trainable"] = len(self._trainable_keys(db, key))
            live_samples = db.execute(
                "SELECT collection,count(*) AS n FROM samples s JOIN production_jobs j ON j.run_id=s.run_id "
                "WHERE j.production_id=%s AND j.kind='research' GROUP BY collection", (key,),
            ).fetchall()
            by_collection = {item["collection"]: item["n"] for item in live_samples}
            for collection in ("core", "incidental", "auxiliary"):
                counts[collection] = by_collection.get(collection, 0)
            counts["usable"] = counts["core"] + counts["incidental"]
            pending = db.execute(
                "SELECT count(*) AS n FROM production_scopes s WHERE production_id=%s AND NOT EXISTS(SELECT 1 FROM production_jobs j WHERE j.scope_id=s.id)",
                (key,),
            ).fetchone()["n"]
            scopes = list(db.execute(
                "SELECT s.id,s.payload,s.created,j.run_id FROM production_scopes s "
                "LEFT JOIN production_jobs j ON j.scope_id=s.id WHERE s.production_id=%s "
                "ORDER BY s.created DESC,s.id DESC LIMIT 30", (key,),
            ))
            counts["last_hour_integrative"] = db.execute(
                "SELECT count(*) AS n FROM production_jobs j CROSS JOIN LATERAL jsonb_array_elements_text(COALESCE(j.result::jsonb->'integrative_created','[]'::jsonb)) AS t(created) WHERE j.production_id=%s AND t.created>=%s",
                (key, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
            ).fetchone()["n"]
            counts["last_hour_usable"] = db.execute(
                "SELECT count(*) AS n FROM samples s JOIN production_jobs j ON j.run_id=s.run_id "
                "WHERE j.production_id=%s AND j.kind='research' AND s.collection IN ('core','incidental') "
                "AND s.created>=%s",
                (key, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
            ).fetchone()["n"]
        return {
            **row,
            "config": config.model_dump(),
            "usage": usage,
            "counts": {**counts, "pending_scopes": pending},
            "scopes": [{"id": scope["id"], "created": scope["created"], "run_id": scope["run_id"],
                        **json.loads(scope["payload"])} for scope in scopes],
            "jobs": [
                {**job, "result": json.loads(job["result"]) if job["result"] else None} for job in self.jobs(key, 30)
            ],
            "strategy_coverage": self.strategy_coverage(key),
            "model_concurrency": self.settings.model.max_concurrent_requests,
            "worker_slots": self.settings.worker_concurrency,
        }

    def control(self, key: str, action: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM productions WHERE id=%s FOR UPDATE", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if action == "pause":
                if row["status"] == "completed":
                    raise ValueError("Production has already completed")
                db.execute("UPDATE productions SET status='paused',updated=%s,error=NULL WHERE id=%s", (utcnow(), key))
                db.execute(
                    """UPDATE runs SET status=CASE WHEN status='queued' THEN 'paused' ELSE 'pausing' END,pause_requested=1
                    WHERE id IN (SELECT run_id FROM production_jobs WHERE production_id=%s) AND status IN ('queued','running','pausing')""",
                    (key,),
                )
            elif action == "resume":
                if row["status"] == "completed":
                    raise ValueError("This bounded production has completed; create another production")
                if db.execute(
                    "SELECT 1 FROM runs r JOIN production_jobs j ON j.run_id=r.id WHERE j.production_id=%s AND r.status='pausing' LIMIT 1",
                    (key,),
                ).fetchone():
                    raise ValueError("Tasks are still pausing; wait for their current requests to finish")
                db.execute(
                    "UPDATE productions SET status='running',updated=%s,reset_at=%s,error=NULL WHERE id=%s",
                    (utcnow(), utcnow(), key),
                )
                paused = db.execute(
                    "SELECT r.* FROM runs r JOIN production_jobs j ON j.run_id=r.id WHERE j.production_id=%s AND r.status='paused' FOR UPDATE OF r",
                    (key,),
                ).fetchall()
                for run in paused:
                    self._resume(db, run)
            else:
                raise ValueError("Unknown production action")
        return self.detail(key)

    @staticmethod
    def _resume(db, run: dict) -> None:
        cursor = json.loads(run["cursor"])
        cursor["attempt"] = cursor.get("attempt", 0) + 1
        db.execute(
            "UPDATE runs SET status='queued',pause_requested=0,lease_owner=NULL,lease_until=NULL,error=NULL,cursor=%s,updated=%s WHERE id=%s",
            (canonical(cursor), utcnow(), run["id"]),
        )

    def _finalize(self, db, key: str) -> None:
        rows = db.execute(
            "SELECT j.*,r.status,r.error,r.cursor FROM production_jobs j JOIN runs r ON r.id=j.run_id "
            "WHERE j.production_id=%s AND NOT(r.status=ANY(%s)) AND "
            "(j.result IS NULL OR COALESCE((j.result::jsonb->>'attempt')::int,-1) "
            "<> COALESCE((r.cursor::jsonb->>'attempt')::int,0))",
            (key, list(ACTIVE)),
        ).fetchall()
        for row in rows:
            samples = self.store.samples(row["run_id"])
            accepted = [
                s for s in samples if s["collection"] == "core" and is_integrative(self.store.get(s["payload_ref"]))
            ]
            usable = [s for s in samples if s["collection"] in {"core", "incidental"}]
            trainable = [s for s in usable if self.store.get(s["payload_ref"]).get(
                "training_qualification", {}).get("planner_reference_supervision", False)]
            result = {
                "usable": len(usable),
                "trainable": len(trainable),
                "trainable_task_keys": sorted({task_variant_key(self.store.get(s["payload_ref"])) for s in trainable}),
                "usable_created": [s["created"] for s in usable],
                "integrative": len(accepted),
                "integrative_created": [s["created"] for s in accepted],
                "core": sum(s["collection"] == "core" for s in samples),
                "incidental": sum(s["collection"] == "incidental" for s in samples),
                "auxiliary": sum(s["collection"] == "auxiliary" for s in samples),
                "status": row["status"],
                "attempt": json.loads(row["cursor"]).get("attempt", 0),
                "error": (row["error"] or "")[:1000],
            }
            db.execute("UPDATE production_jobs SET result=%s WHERE run_id=%s", (canonical(result), row["run_id"]))

    def _enqueue(self, db, key: str, config: ProductionRequest, scope: dict | None) -> None:
        planner = scope is None
        payload = json.loads(scope["payload"]) if scope else {}
        request = RunRequest(
            research_scope=config.domain if planner else payload["research_scope"],
            discovery_seeds=[] if planner else payload.get("discovery_seeds", []),
            target_count=config.target_per_scope,
            target_basis="usable" if not planner else "integrative",
            source_ids=config.source_ids,
            composition_mode=config.composition_mode if not planner else "direct",
            translate=config.translate,
            orchestration_mode=payload.get("strategy_id") or "general",
            budget=PLANNER_BUDGET if planner else config.budget,
        )
        run = self.store.create_run(
            request, phase="select_scopes" if planner else "research", cursor={"production_id": key}, connection=db
        )
        db.execute(
            "INSERT INTO production_jobs(run_id,production_id,kind,scope_id,budget_day,reserved_tokens) VALUES(%s,%s,%s,%s,%s,%s)",
            (
                run["id"],
                key,
                "planner" if planner else "research",
                scope["id"] if scope else None,
                utcnow()[:10],
                0,
            ),
        )

    def tick(self) -> None:
        with self.store.connect() as db:
            keys = [
                r["id"] for r in db.execute("SELECT id FROM productions WHERE status IN ('running','waiting_budget')")
            ]
        for key in keys:
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM productions WHERE id=%s FOR UPDATE SKIP LOCKED", (key,)).fetchone()
                if not row or row["status"] not in {"running", "waiting_budget"}:
                    continue
                config = ProductionRequest.model_validate_json(row["config"])
                # Only system-interrupted production jobs auto-resume; user-paused jobs stay paused.
                interrupted = db.execute(
                    "SELECT r.* FROM runs r JOIN production_jobs j ON j.run_id=r.id WHERE j.production_id=%s AND r.status='paused' AND (r.error LIKE 'Worker interrupted%%' OR r.error LIKE 'Worker stopped%%') FOR UPDATE OF r",
                    (key,),
                ).fetchall()
                for run in interrupted:
                    cursor = json.loads(run["cursor"])
                    if cursor.get("attempt", 0) < 3:
                        self._resume(db, run)
                    else:
                        db.execute(
                            "UPDATE runs SET status='failed',error='Automatic recovery attempts exhausted' WHERE id=%s",
                            (run["id"],),
                        )
                self._finalize(db, key)
                active = db.execute(
                    "SELECT j.kind,count(*) AS n FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND r.status=ANY(%s) GROUP BY j.kind",
                    (key, list(ACTIVE)),
                ).fetchall()
                active = {r["kind"]: r["n"] for r in active}
                total = db.execute(
                    "SELECT count(*) AS n FROM production_jobs WHERE production_id=%s AND kind='research'", (key,)
                ).fetchone()["n"]
                produced = len(self._trainable_keys(db, key))
                if config.target_total and produced >= config.target_total:
                    if not active:
                        db.execute("UPDATE productions SET status='completed',updated=%s WHERE id=%s", (utcnow(), key))
                    continue
                if config.max_scopes and total >= config.max_scopes and not active:
                    db.execute("UPDATE productions SET status='completed',updated=%s WHERE id=%s", (utcnow(), key))
                    continue
                recent = db.execute(
                    "SELECT j.result FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.kind='research' AND j.result IS NOT NULL AND NOT(r.status=ANY(%s)) AND r.updated>=%s ORDER BY r.updated DESC LIMIT %s",
                    (key, list(ACTIVE), row["reset_at"], config.consecutive_empty_limit),
                ).fetchall()
                planners = db.execute(
                    "SELECT j.result FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.kind='planner' AND j.result IS NOT NULL AND NOT(r.status=ANY(%s)) AND r.updated>=%s ORDER BY r.updated DESC LIMIT 3",
                    (key, list(ACTIVE), row["reset_at"]),
                ).fetchall()
                empty_research = len(recent) >= config.consecutive_empty_limit and all(
                    not (json.loads(r["result"]).get("usable", json.loads(r["result"]).get("core", 0)))
                    for r in recent
                )
                failed_planners = len(planners) == 3 and all(
                    json.loads(r["result"])["status"] != "completed" for r in planners
                )
                if empty_research or failed_planners:
                    db.execute(
                        "UPDATE productions SET status='paused',error='Consecutive investigations produced no usable trajectories; inspect sources and model before resuming',updated=%s WHERE id=%s",
                        (utcnow(), key),
                    )
                    # Existing bounded jobs may finish; no more are admitted.
                    continue
                slots = config.concurrency - active.get("research", 0)
                if config.target_total:
                    slots = min(slots, max(0, config.target_total - produced - active.get("research", 0)))
                if config.max_scopes:
                    slots = min(slots, config.max_scopes - total)
                pending = list(
                    db.execute(
                        "SELECT s.* FROM production_scopes s WHERE production_id=%s AND NOT EXISTS(SELECT 1 FROM production_jobs j WHERE j.scope_id=s.id) ORDER BY created,id LIMIT %s",
                        (key, 128 if config.allowed_strategies and slots > 0 else max(0, slots)),
                    )
                )
                if config.allowed_strategies:
                    coverage = list(db.execute(
                        """SELECT COALESCE(r.request::jsonb->>'orchestration_mode','general') AS strategy_id,COUNT(*) AS n
                        FROM production_jobs j JOIN runs r ON r.id=j.run_id
                        WHERE j.production_id=%s AND j.kind='research' GROUP BY 1""", (key,)))
                    pending = fair_scopes(pending, {row["strategy_id"]: row["n"] for row in coverage}, slots)
                admitted = 0
                for scope in pending:
                    self._enqueue(db, key, config, scope)
                    slots -= 1
                    total += 1
                    admitted += 1
                remaining = db.execute(
                    "SELECT count(*) AS n FROM production_scopes s WHERE production_id=%s AND NOT EXISTS(SELECT 1 FROM production_jobs j WHERE j.scope_id=s.id)",
                    (key,),
                ).fetchone()["n"]
                need_scopes = remaining < config.concurrency and (
                    not config.max_scopes or total + remaining < config.max_scopes
                ) and (not config.target_total or produced + active.get("research", 0) + admitted < config.target_total)
                if config.topic_source == "agent" and need_scopes and not active.get("planner"):
                    self._enqueue(db, key, config, None)
                db.execute(
                    "UPDATE productions SET status=%s,error=NULL,updated=%s WHERE id=%s",
                    ("waiting_topics"
                     if config.topic_source == "imported" and remaining == 0 and not active.get("research") and not admitted
                     else "running", utcnow(), key),
                )

    async def discover_scope_seeds(
        self, run_id: str, gateway: Gateway, registry, config: ProductionRequest,
        previous: list[dict], fields: list[dict], owner: str,
        source_coverage: dict[str, int] | None = None,
    ) -> list[dict]:
        discovery_sources = config.discovery_source_ids or config.source_ids
        available = [source for source in DISCOVERY_SOURCES
                     if source in {row["source_id"] for row in registry.candidates(discovery_sources)}]
        if not available or registry.client is None:
            return []
        messages = [
            {"role": "system", "content": (Path(__file__).parent / "prompts" / "topic_discovery.md").read_text(encoding="utf-8")},
            {"role": "user", "content": canonical({
                "domain": config.domain,
                "available_sources": available,
                "recent_source_coverage": source_coverage or {},
                "field_coverage": fields,
                "previous_scopes": [json.loads(row["payload"])["research_scope"] for row in previous[:20]],
            })},
        ]
        seeds: list[dict] = []
        attempted: list[dict] = []
        retry_sources: set[str] | None = None
        for attempt in range(2):
            unproductive: list[dict] = []
            plan = await gateway.ask(
                run_id, run_id + ":topics", "scope_selection",
                "discovery_plan" if attempt == 0 else "discovery_plan_retry", DiscoveryPlan,
                messages, output_tokens=1200,
            )
            for index, search in enumerate(plan.searches):
                if search.source_id not in available or (retry_sources is not None and search.source_id not in retry_sources):
                    continue
                capability = "graph.resolve" if search.source_id == "primekg" else (
                    "external.documents.search" if search.source_id in {"pubmed", "web"}
                    else "external.records.search"
                )
                arguments = ({"name": search.query, "limit": 8} if search.source_id == "primekg"
                             else {"query": search.query, "limit": 8})
                before = len(seeds)
                step = await registry.execute(
                    Action(step_id=f"discovery_{attempt}_{index}", capability_id=capability,
                           source_id=search.source_id, semantic_args=arguments),
                    run_id, run_id + ":discovery", "scope_discovery", {}, config.source_ids,
                )
                attempted.append({"source_id": search.source_id, "query": search.query, "status": step["status"]})
                if step["status"] not in {"succeeded", "empty"}:
                    unproductive.append(attempted[-1])
                    continue
                for record in [*step["observation"].get("records", []),
                               *step["observation"].get("candidates", [])]:
                    seed = discovery_seed(search.source_id, record)
                    if seed:
                        seeds.append(seed)
                if len(seeds) == before:
                    unproductive.append(attempted[-1])
            if not unproductive:
                break
            retry_sources = {item["source_id"] for item in unproductive}
            messages.append({"role": "user", "content": canonical({
                "failed_queries": unproductive,
                "instruction": "Retry ONLY the failed source queries with one exact, well-known entity name "
                               "per query. CTD accepts ONE chemical name OR ONE disease name, not a chemical "
                               "plus disease phrase. For example: CTD 'aspirin', PrimeKG 'EGFR', "
                               "HGNC 'PCSK9', FDA approvals 'TAGRISSO'. Do not search a drug class, "
                               "year range or broad topic in a structured source.",
            })})
        if not seeds:
            raise ModelFailure("Automatic topic discovery found no records; check the selected sources and queries")
        return seeds

    async def select_scopes(self, run_id: str, gateway: Gateway, registry, owner: str) -> None:
        run = self.store.run(run_id)
        key = run["cursor"]["production_id"]
        with self.store.connect() as db:
            production = db.execute("SELECT * FROM productions WHERE id=%s", (key,)).fetchone()
            config = ProductionRequest.model_validate_json(production["config"])
            previous = list(
                db.execute(
                    "SELECT payload FROM production_scopes WHERE production_id=%s ORDER BY created DESC LIMIT 100",
                    (key,),
                )
            )
            fields = list(
                db.execute(
                    "SELECT payload::jsonb->>'field' AS field,count(*) AS scopes FROM production_scopes WHERE production_id=%s GROUP BY 1",
                    (key,),
                )
            )
            questions = list(db.execute("SELECT question FROM samples ORDER BY created DESC LIMIT 40"))
            recent_payloads = list(db.execute(
                "SELECT s.payload_ref FROM samples s JOIN production_jobs j ON j.run_id=s.run_id "
                "WHERE j.production_id=%s AND s.collection IN ('core','incidental') "
                "ORDER BY s.created DESC LIMIT 200", (key,),
            ))
            if not recent_payloads:
                recent_payloads = list(db.execute(
                    "SELECT payload_ref FROM samples WHERE collection IN ('core','incidental') "
                    "ORDER BY created DESC LIMIT 200"
                ))
        source_coverage: dict[str, int] = {}
        for row in recent_payloads:
            for action in self.store.get(row["payload_ref"]).get("reference_plan", []):
                source = action.get("source_id")
                if source:
                    source_coverage[source] = source_coverage.get(source, 0) + 1
        options = [s for s in strategy_catalog(registry.candidates(config.source_ids))
                   if s["available"] and s["strategy_id"] in config.allowed_strategies]
        if config.allowed_strategies and not options:
            raise ModelFailure("No allowed strategy has its required capabilities available")
        count = config.scope_batch_size
        if config.max_scopes:
            with self.store.connect() as db:
                existing = db.execute(
                    "SELECT count(*) AS n FROM production_scopes WHERE production_id=%s", (key,)
                ).fetchone()["n"]
            count = min(count, config.max_scopes - existing)
        if count <= 0:
            self.store.worker_update(run_id, owner, status="completed")
            return
        discovery_records = await self.discover_scope_seeds(
            run_id, gateway, registry, config, previous, fields, owner, source_coverage
        )
        messages = [
            {
                "role": "system",
                "content": (Path(__file__).parent / "prompts" / "topics.md").read_text(encoding="utf-8"),
            },
            {
                "role": "user",
                "content": canonical(
                    {
                        "domain": config.domain,
                        "discovery_sources": config.discovery_source_ids or config.source_ids,
                        "strategy_options": options,
                        "strategy_instruction": "The domain is a binding information-need category. Choose scopes whose CENTRAL unknown fits it; source-coverage balancing is secondary. When strategy_options is nonempty, choose a listed strategy_id for each scope. Select ONE narrow research objective in one or two sentences. Vary research structures across scopes: focused lookup, chained discovery, comparison and converging evidence. Prefer complementary information needs where they naturally connect, but do not force every scope to use several sources. Explain the information roles without inventing findings. Do not stack mechanism, biomarkers, treatment efficacy and guidelines into one scope. Respect actual source data types: a gene-level association graph is not a variant or tissue-specific experimental database. Cover underrepresented strategies using previous_scopes and recent_results, but only where the scope fits the strategy. Otherwise leave strategy_id null.",
                        "count": count,
                        "available_sources": registry.candidates(config.source_ids),
                        "field_coverage": fields,
                        "recent_source_coverage": source_coverage,
                        "strategy_coverage": self.strategy_coverage(key),
                        "previous_scopes": [json.loads(r["payload"]) for r in previous],
                        "recent_questions": questions,
                        "discovery_records": discovery_records,
                        "recent_results": [
                            {
                                "scope": j["research_scope"],
                                "kind": j["kind"],
                                "result": json.loads(j["result"]) if j["result"] else None,
                            }
                            for j in self.jobs(key, 30)
                        ],
                    }
                ),
            },
        ]
        batch = await gateway.ask(
            run_id, run_id + ":topics", "scope_selection", "batch", ScopeBatch, messages, output_tokens=4000
        )
        existing_fingerprints = {
            scope_fingerprint(json.loads(item["payload"])["research_scope"]) for item in previous
        }
        seed_ids = {row["seed_ref"] for row in discovery_records}
        def acceptable(item):
            return (scope_fingerprint(item.research_scope) not in existing_fingerprints
                    and (not seed_ids or bool(seed_ids.intersection(item.seed_refs))))
        angles = (
            "diagnostic assays and their limits",
            "environmental or occupational exposure",
            "host-pathogen interactions",
            "drug safety in a defined population",
            "molecular mechanism and clinical applicability",
            "epidemiology and biological explanation",
        )
        for attempt in (1, 2):
            if any(acceptable(item) for item in batch.scopes[:count]):
                break
            retry_messages = [
                *messages,
                {
                    "role": "user",
                    "content": canonical({
                        "reason": "No proposed scope was both new and grounded in an available discovery record.",
                        "rejected_scopes": [item.research_scope for item in batch.scopes[:count]],
                        "instruction": "Choose genuinely new biomedical research scopes and include an exact seed_ref "
                                       "from discovery_records in each scope's seed_refs. Do not invent a finding.",
                        "suggested_unexplored_angle": angles[
                            (int(digest(run_id)[:8], 16) + attempt - 1) % len(angles)
                        ],
                        "count": count,
                    }),
                },
            ]
            batch = await gateway.ask(
                run_id, run_id + ":topics", "scope_selection", f"batch_retry_{attempt}",
                ScopeBatch, retry_messages, output_tokens=4000,
            )
        available_ids = {s["strategy_id"] for s in options}
        if config.allowed_strategies and any(item.strategy_id not in available_ids for item in batch.scopes):
            raise ModelFailure("Scope selection did not select an available allowed strategy")
        if not config.allowed_strategies:
            for item in batch.scopes:
                item.strategy_id = None
        self.store.assert_lease(run_id, owner)
        with self.store.connect() as db:
            # Same lock order as pause/admission. Fence the final write against stale workers.
            parent = db.execute("SELECT status FROM productions WHERE id=%s FOR UPDATE", (key,)).fetchone()
            held = db.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
            if held["lease_owner"] != owner or (held["lease_until"] or 0) <= time.time():
                raise LeaseLost("Scope-selection lease was lost")
            inserted = 0
            for item in [item for item in batch.scopes if acceptable(item)][:count]:
                scope_payload = item.model_dump()
                scope_payload["discovery_seeds"] = [
                    {key: str(value) for key, value in seed.items()}
                    for seed in discovery_records if seed["seed_ref"] in item.seed_refs
                ][:4]
                inserted += db.execute(
                    "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s) ON CONFLICT(production_id,fingerprint) DO NOTHING",
                    (uid("scope_"), key, scope_fingerprint(item.research_scope), canonical(scope_payload), utcnow()),
                ).rowcount
            status = "completed" if inserted else "failed"
            db.execute(
                "UPDATE runs SET status=%s,error=%s,updated=%s WHERE id=%s",
                (status, None if inserted else "Scope selector returned only duplicate scopes", utcnow(), run_id),
            )
        self.store.event(
            run_id,
            "production.scopes_selected",
            {"inserted": inserted, "requested": count, "production_status": parent["status"]},
        )

    def run_ids(self, key: str) -> list[str]:
        with self.store.connect() as db:
            return [
                r["run_id"]
                for r in db.execute(
                    "SELECT run_id FROM production_jobs WHERE production_id=%s AND kind='research'", (key,)
                )
            ]
