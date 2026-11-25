from __future__ import annotations

import json
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .contracts import Budget, ProductionRequest, RunRequest, ScopeBatch, uid, utcnow
from .model import Gateway, ModelFailure
from .settings import Settings
from .store import LeaseLost, Store, canonical, digest
from .strategies import catalog as strategy_catalog
from .synthesis import is_integrative

ACTIVE = {"queued", "running", "pausing", "paused"}
PLANNER_BUDGET = Budget(max_model_calls=4, max_tool_calls=2, max_total_tokens=100000, max_seconds=600, max_candidates=1)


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


class Production:
    """Persistent scope selection and bounded job admission; research stays in Engine."""

    def __init__(self, store: Store, settings: Settings):
        self.store, self.settings = store, settings

    def create(self, config: ProductionRequest) -> dict:
        reserve = config.budget.max_total_tokens + self.settings.model.context_window
        if config.daily_token_budget < reserve + PLANNER_BUDGET.max_total_tokens + self.settings.model.context_window:
            raise ValueError("Daily budget must cover one research reservation and one scope-selection reservation")
        key, now = uid("production_"), utcnow()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO productions(id,config,status,created,updated,error) VALUES(%s,%s,'running',%s,%s,NULL)",
                (key, config.model_dump_json(), now, now),
            )
        return self.detail(key)

    def rows(self) -> list[dict]:
        with self.store.connect() as db:
            return list(db.execute("SELECT * FROM productions ORDER BY created DESC LIMIT 50"))

    def jobs(self, key: str, limit: int = 100) -> list[dict]:
        with self.store.connect() as db:
            return list(
                db.execute(
                    "SELECT j.*,r.status,r.research_scope,r.error,r.created,r.updated,COALESCE(r.request::jsonb->>'orchestration_mode','general') AS strategy_id FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s ORDER BY r.created DESC LIMIT %s",
                    (key, limit),
                )
            )

    def strategy_coverage(self, key: str) -> list[dict]:
        with self.store.connect() as db:
            return list(db.execute(
                """SELECT COALESCE(r.request::jsonb->>'orchestration_mode','general') AS strategy_id,
                COUNT(*) AS attempts,
                COUNT(*) FILTER(WHERE r.status='failed') AS failed,
                COUNT(*) FILTER(WHERE r.status IN ('queued','running','pausing','paused')) AS active,
                COALESCE(SUM((j.result::jsonb->>'integrative')::int),0) AS target_samples,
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
                  COUNT(*) FILTER(WHERE kind='research' AND j.result IS NOT NULL) AS finished_scopes,
                  COUNT(*) FILTER(WHERE kind='research' AND (j.result::jsonb->>'integrative')::int>0) AS productive_scopes,
                  COALESCE(SUM((j.result::jsonb->>'integrative')::int),0) AS integrative,
                  COALESCE(SUM((j.result::jsonb->>'core')::int),0) AS core,
                  COALESCE(SUM((j.result::jsonb->>'auxiliary')::int),0) AS auxiliary
                  FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s""",
                (list(ACTIVE), key),
            ).fetchone()
            pending = db.execute(
                "SELECT count(*) AS n FROM production_scopes s WHERE production_id=%s AND NOT EXISTS(SELECT 1 FROM production_jobs j WHERE j.scope_id=s.id)",
                (key,),
            ).fetchone()["n"]
            counts["last_hour_integrative"] = db.execute(
                "SELECT count(*) AS n FROM production_jobs j CROSS JOIN LATERAL jsonb_array_elements_text(COALESCE(j.result::jsonb->'integrative_created','[]'::jsonb)) AS t(created) WHERE j.production_id=%s AND t.created>=%s",
                (key, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
            ).fetchone()["n"]
        return {
            **row,
            "config": config.model_dump(),
            "usage": usage,
            "counts": {**counts, "pending_scopes": pending},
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
            "SELECT j.*,r.status,r.error FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.result IS NULL AND NOT(r.status=ANY(%s))",
            (key, list(ACTIVE)),
        ).fetchall()
        for row in rows:
            samples = self.store.samples(row["run_id"])
            accepted = [
                s for s in samples if s["collection"] == "core" and is_integrative(self.store.get(s["payload_ref"]))
            ]
            result = {
                "integrative": len(accepted),
                "integrative_created": [s["created"] for s in accepted],
                "core": sum(s["collection"] == "core" for s in samples),
                "auxiliary": sum(s["collection"] == "auxiliary" for s in samples),
                "status": row["status"],
                "error": (row["error"] or "")[:1000],
            }
            db.execute("UPDATE production_jobs SET result=%s WHERE run_id=%s", (canonical(result), row["run_id"]))

    def _enqueue(self, db, key: str, config: ProductionRequest, scope: dict | None) -> None:
        planner = scope is None
        payload = json.loads(scope["payload"]) if scope else {}
        request = RunRequest(
            research_scope=config.domain if planner else payload["research_scope"],
            target_count=config.target_per_scope,
            source_ids=config.source_ids,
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
                request.budget.max_total_tokens + self.settings.model.context_window,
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
                if config.max_scopes and total >= config.max_scopes and not active:
                    db.execute("UPDATE productions SET status='completed',updated=%s WHERE id=%s", (utcnow(), key))
                    continue
                recent = db.execute(
                    "SELECT j.result FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.kind='research' AND j.result IS NOT NULL AND r.updated>=%s ORDER BY r.updated DESC LIMIT %s",
                    (key, row["reset_at"], config.consecutive_empty_limit),
                ).fetchall()
                planners = db.execute(
                    "SELECT j.result FROM production_jobs j JOIN runs r ON r.id=j.run_id WHERE j.production_id=%s AND j.kind='planner' AND j.result IS NOT NULL AND r.updated>=%s ORDER BY r.updated DESC LIMIT 3",
                    (key, row["reset_at"]),
                ).fetchall()
                empty_research = len(recent) >= config.consecutive_empty_limit and all(
                    not json.loads(r["result"])["integrative"] for r in recent
                )
                failed_planners = len(planners) == 3 and all(
                    json.loads(r["result"])["status"] != "completed" for r in planners
                )
                if empty_research or failed_planners:
                    db.execute(
                        "UPDATE productions SET status='paused',error='Consecutive investigations produced no integrative samples; inspect sources and model before resuming',updated=%s WHERE id=%s",
                        (utcnow(), key),
                    )
                    # Existing bounded jobs may finish; no more are admitted.
                    continue
                usage = self.accounting(db, key)
                available = (
                    config.daily_token_budget
                    - usage["today_tokens"]
                    - usage["today_estimated_tokens"]
                    - usage["reserved_tokens"]
                )
                slots = config.concurrency - active.get("research", 0)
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
                waiting = False
                reserve = config.budget.max_total_tokens + self.settings.model.context_window
                for scope in pending:
                    if available < reserve:
                        waiting = True
                        break
                    self._enqueue(db, key, config, scope)
                    available -= reserve
                    slots -= 1
                    total += 1
                remaining = db.execute(
                    "SELECT count(*) AS n FROM production_scopes s WHERE production_id=%s AND NOT EXISTS(SELECT 1 FROM production_jobs j WHERE j.scope_id=s.id)",
                    (key,),
                ).fetchone()["n"]
                need_scopes = remaining < config.concurrency and (
                    not config.max_scopes or total + remaining < config.max_scopes
                )
                if need_scopes and not active.get("planner"):
                    planner_reserve = PLANNER_BUDGET.max_total_tokens + self.settings.model.context_window
                    if available >= planner_reserve:
                        self._enqueue(db, key, config, None)
                    else:
                        waiting = True
                db.execute(
                    "UPDATE productions SET status=%s,error=NULL,updated=%s WHERE id=%s",
                    ("waiting_budget" if waiting else "running", utcnow(), key),
                )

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
                        "strategy_options": options,
                        "strategy_instruction": "When strategy_options is nonempty, choose a listed strategy_id for each scope. Select ONE narrow research objective in one or two sentences, with two complementary information roles for available sources; explain those roles in rationale without inventing findings. Do not stack mechanism, biomarkers, treatment efficacy and guidelines into one scope. Respect actual source data types: a gene-level association graph is not a variant or tissue-specific experimental database. Avoid broad review topics that one literature source can fully answer. Cover underrepresented strategies using previous_scopes and recent_results, but only where the scope fits the strategy. Otherwise leave strategy_id null.",
                        "count": count,
                        "available_sources": registry.candidates(config.source_ids),
                        "field_coverage": fields,
                        "strategy_coverage": self.strategy_coverage(key),
                        "previous_scopes": [json.loads(r["payload"]) for r in previous],
                        "recent_questions": questions,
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
            for item in batch.scopes[:count]:
                inserted += db.execute(
                    "INSERT INTO production_scopes VALUES(%s,%s,%s,%s,%s) ON CONFLICT(production_id,fingerprint) DO NOTHING",
                    (uid("scope_"), key, scope_fingerprint(item.research_scope), item.model_dump_json(), utcnow()),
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
