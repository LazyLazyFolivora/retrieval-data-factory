from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from psycopg import Connection, connect, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .contracts import RunRequest, uid, utcnow
from .settings import DatabaseSettings


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class RecordConflict(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


class Store:
    """Small transactional records; immutable, deduplicated content on disk."""

    def __init__(self, workspace: Path, database: DatabaseSettings):
        self.root = workspace
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "evidence" / "blobs").mkdir(parents=True, exist_ok=True)
        (self.root / "exports").mkdir(exist_ok=True)
        self.schema_name = database.schema_name
        checkpoint_schema = self.schema_name + "_checkpoints"
        with connect(database.url, autocommit=True, connect_timeout=10) as db:
            for schema in (self.schema_name, checkpoint_schema):
                db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        conninfo = make_conninfo(database.url, options=f"-c search_path={self.schema_name}")
        self.checkpoint_conninfo = make_conninfo(database.url, options=f"-c search_path={checkpoint_schema}")
        self.pool = ConnectionPool(
            conninfo,
            min_size=1,
            max_size=32,
            timeout=15,
            kwargs={"row_factory": dict_row, "connect_timeout": 10},
            open=True,
        )
        self.pool.wait(timeout=15)
        self._blob_lock = threading.Lock()
        with self.connect() as db:
            db.execute("""
            CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
            INSERT INTO schema_version VALUES(1) ON CONFLICT DO NOTHING;
            CREATE TABLE IF NOT EXISTS runs(
              id TEXT PRIMARY KEY, research_scope TEXT NOT NULL, request TEXT NOT NULL,
              status TEXT NOT NULL, phase TEXT NOT NULL, cursor TEXT NOT NULL DEFAULT '{}',
              stats TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL, updated TEXT NOT NULL,
              pause_requested INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_until DOUBLE PRECISION,
              error TEXT);
            CREATE TABLE IF NOT EXISTS events(
              id BIGSERIAL PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),
              kind TEXT NOT NULL,actor TEXT NOT NULL,data_ref TEXT NOT NULL,created TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_run ON events(run_id,id);
            CREATE TABLE IF NOT EXISTS calls(
              id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),kind TEXT NOT NULL,
              actor TEXT NOT NULL,signature TEXT NOT NULL,status TEXT NOT NULL,
              request_ref TEXT NOT NULL,response_ref TEXT,error TEXT,started TEXT NOT NULL,
              finished TEXT,usage TEXT NOT NULL DEFAULT '{}');
            CREATE INDEX IF NOT EXISTS calls_run ON calls(run_id,kind);
            CREATE TABLE IF NOT EXISTS messages(
              id BIGSERIAL PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),
              session_id TEXT NOT NULL,role TEXT NOT NULL,content_ref TEXT NOT NULL,
              created TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id,id);
            CREATE TABLE IF NOT EXISTS contexts(
              id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),session_id TEXT NOT NULL,
              role TEXT NOT NULL,manifest_ref TEXT NOT NULL,tokens TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS steps(
              sequence BIGSERIAL UNIQUE, id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),session_id TEXT NOT NULL,
              local_id TEXT NOT NULL,phase TEXT NOT NULL,status TEXT NOT NULL,
              capability_id TEXT NOT NULL,source_id TEXT NOT NULL,payload_ref TEXT NOT NULL,
              created TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS steps_run ON steps(run_id,created,id);
            CREATE TABLE IF NOT EXISTS artifacts(
              id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),kind TEXT NOT NULL,
              payload_ref TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS samples(
              id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),group_id TEXT NOT NULL,
              collection TEXT NOT NULL,status TEXT NOT NULL,question TEXT NOT NULL,
              fingerprint TEXT NOT NULL UNIQUE,payload_ref TEXT NOT NULL,
              translation_ref TEXT,created TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS samples_run ON samples(run_id,collection);
            ALTER TABLE samples ADD COLUMN IF NOT EXISTS integrative BOOLEAN;
            ALTER TABLE samples ADD COLUMN IF NOT EXISTS trainable_task_key TEXT;
            CREATE INDEX IF NOT EXISTS samples_page ON samples(created DESC,id DESC);
            CREATE INDEX IF NOT EXISTS samples_filter_page ON samples(collection,integrative,created DESC,id DESC);
            CREATE TABLE IF NOT EXISTS exports(
              id TEXT PRIMARY KEY,status TEXT NOT NULL,payload TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS productions(
              id TEXT PRIMARY KEY,config TEXT NOT NULL,status TEXT NOT NULL,
              created TEXT NOT NULL,updated TEXT NOT NULL,error TEXT);
            ALTER TABLE productions ADD COLUMN IF NOT EXISTS reset_at TEXT NOT NULL DEFAULT '';
            CREATE TABLE IF NOT EXISTS production_scopes(
              id TEXT PRIMARY KEY,production_id TEXT NOT NULL REFERENCES productions(id),
              fingerprint TEXT NOT NULL,payload TEXT NOT NULL,created TEXT NOT NULL,
              UNIQUE(production_id,fingerprint));
            CREATE TABLE IF NOT EXISTS production_jobs(
              run_id TEXT PRIMARY KEY REFERENCES runs(id),production_id TEXT NOT NULL REFERENCES productions(id),
              kind TEXT NOT NULL,scope_id TEXT UNIQUE REFERENCES production_scopes(id),
              budget_day TEXT NOT NULL,reserved_tokens BIGINT NOT NULL,result TEXT);
            CREATE INDEX IF NOT EXISTS production_jobs_parent ON production_jobs(production_id);
            CREATE INDEX IF NOT EXISTS production_scopes_parent ON production_scopes(production_id,created);
            CREATE TABLE IF NOT EXISTS resource_leases(
              resource TEXT NOT NULL,owner TEXT NOT NULL,expires DOUBLE PRECISION NOT NULL,
              PRIMARY KEY(resource,owner));
            CREATE TABLE IF NOT EXISTS request_pacing(host TEXT PRIMARY KEY,next_at DOUBLE PRECISION NOT NULL);
            INSERT INTO schema_version VALUES(2) ON CONFLICT DO NOTHING;
            """)
            missing = db.execute("SELECT id,payload_ref FROM samples WHERE integrative IS NULL OR trainable_task_key IS NULL").fetchall()
            if missing:
                from .synthesis import is_integrative
                from .training_handoff import task_variant_key
                for row in missing:
                    payload = self.get(row["payload_ref"])
                    qualified = payload.get("training_qualification", {}).get("planner_reference_supervision", False)
                    db.execute("UPDATE samples SET integrative=%s,trainable_task_key=%s WHERE id=%s",
                               (is_integrative(payload), task_variant_key(payload) if qualified else "", row["id"]))

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        with self.pool.connection() as db:
            yield db

    def close(self) -> None:
        self.pool.close()

    def put(self, value: Any) -> str:
        encoded = canonical(value).encode("utf-8")
        key = hashlib.sha256(encoded).hexdigest()
        path = self.blob_path(key)
        with self._blob_lock:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix("." + uid() + ".tmp")
                with temporary.open("wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(path)
        return key

    def blob_path(self, key: str) -> Path:
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("Invalid content digest")
        return self.root / "evidence" / "blobs" / key[:2] / (key + ".json")

    def get(self, key: str) -> Any:
        return json.loads(self.blob_path(key).read_text(encoding="utf-8"))

    def create_run(
        self,
        request: RunRequest,
        *,
        status: str = "queued",
        phase: str = "research",
        cursor: dict | None = None,
        lease_owner: str | None = None,
        lease_seconds: float = 300,
        connection: Connection | None = None,
    ) -> dict[str, Any]:
        run_id, now = uid("run_"), utcnow()
        event_ref = self.put(request.model_dump())
        with nullcontext(connection) if connection is not None else self.connect() as db:
            db.execute(
                "INSERT INTO runs(id,research_scope,request,status,phase,cursor,created,updated,lease_owner,lease_until) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    run_id,
                    request.research_scope,
                    request.model_dump_json(),
                    status,
                    phase,
                    canonical(cursor or {}),
                    now,
                    now,
                    lease_owner,
                    time.time() + lease_seconds if lease_owner else None,
                ),
            )
            db.execute(
                "INSERT INTO events(run_id,kind,actor,data_ref,created) VALUES(%s,%s,%s,%s,%s)",
                (run_id, "run.created", "runtime", event_ref, now),
            )
            row = db.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
        return self._run(row)

    def acquire_resource(self, resource: str, owner: str, capacity: int, ttl: float) -> bool:
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (resource,))
            db.execute("DELETE FROM resource_leases WHERE resource=%s AND expires<=%s", (resource, time.time()))
            count = db.execute("SELECT count(*) AS n FROM resource_leases WHERE resource=%s", (resource,)).fetchone()[
                "n"
            ]
            if count >= capacity:
                return False
            db.execute("INSERT INTO resource_leases VALUES(%s,%s,%s)", (resource, owner, time.time() + ttl))
            return True

    def release_resource(self, resource: str, owner: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM resource_leases WHERE resource=%s AND owner=%s", (resource, owner))

    def pace_request(self, host: str, interval: float) -> float:
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                "INSERT INTO request_pacing VALUES(%s,%s) ON CONFLICT(host) DO UPDATE SET next_at=GREATEST(request_pacing.next_at,%s)+%s RETURNING next_at",
                (host, now + interval, now, interval),
            ).fetchone()
        return max(0, row["next_at"] - interval - now)

    @staticmethod
    def _run(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        for key in ("request", "stats", "cursor"):
            item[key] = json.loads(item[key])
        return item

    def run(self, run_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return self._run(row)

    def runs(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY created DESC LIMIT 200").fetchall()
        return [self._run(row) for row in rows]

    def update_run(self, run_id: str, **values: Any) -> None:
        allowed = {"status", "phase", "cursor", "stats", "error", "pause_requested", "lease_owner", "lease_until"}
        if not values or not set(values) <= allowed:
            raise ValueError("Invalid run update")
        values = {k: canonical(v) if k in {"cursor", "stats"} else v for k, v in values.items()}
        values["updated"] = utcnow()
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET " + ",".join(k + "=%s" for k in values) + " WHERE id=%s", (*values.values(), run_id)
            )

    def claim(self, owner: str, seconds: float = 240) -> dict[str, Any] | None:
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM runs WHERE status='queued' AND (lease_until IS NULL OR lease_until<%s) ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED",
                (now,),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE runs SET status='running',lease_owner=%s,lease_until=%s,updated=%s WHERE id=%s",
                (owner, now + seconds, utcnow(), row["id"]),
            )
        return self.run(row["id"])

    def worker_update(self, run_id: str, owner: str, **values: Any) -> None:
        allowed = {"status", "phase", "cursor", "stats", "error", "pause_requested"}
        if not values or not set(values) <= allowed:
            raise ValueError("Invalid worker update")
        values = {k: canonical(v) if k in {"cursor", "stats"} else v for k, v in values.items()}
        values["updated"] = utcnow()
        with self.connect() as db:
            changed = db.execute(
                "UPDATE runs SET "
                + ",".join(k + "=%s" for k in values)
                + " WHERE id=%s AND lease_owner=%s AND status IN ('running','pausing') AND lease_until>%s",
                (*values.values(), run_id, owner, time.time()),
            ).rowcount
            if not changed:
                raise LeaseLost("Worker no longer owns this run")

    def heartbeat(self, run_id: str, owner: str, seconds: float = 240) -> bool:
        with self.connect() as db:
            return bool(
                db.execute(
                    "UPDATE runs SET lease_until=%s WHERE id=%s AND lease_owner=%s AND status IN ('running','pausing') AND lease_until>%s",
                    (time.time() + seconds, run_id, owner, time.time()),
                ).rowcount
            )

    def assert_lease(self, run_id: str, owner: str) -> None:
        with self.connect() as db:
            row = db.execute(
                "SELECT lease_owner,lease_until,status,pause_requested FROM runs WHERE id=%s", (run_id,)
            ).fetchone()
        if (
            row is None
            or row["lease_owner"] != owner
            or row["status"] not in {"running", "pausing"}
            or (row["lease_until"] or 0) < time.time()
        ):
            raise LeaseLost("Worker lease is no longer active")

    def release(self, run_id: str, owner: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET lease_owner=NULL,lease_until=NULL WHERE id=%s AND lease_owner=%s", (run_id, owner)
            )

    def recover_expired(self) -> int:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,status FROM runs WHERE (status IN ('running','pausing','checking') AND lease_until<%s) OR (status='checking' AND lease_until IS NULL) FOR UPDATE SKIP LOCKED",
                (time.time(),),
            ).fetchall()
            for row in rows:
                db.execute(
                    "UPDATE calls SET status='indeterminate',error='worker interrupted before completion' WHERE run_id=%s AND status='started'",
                    (row["id"],),
                )
                db.execute(
                    "UPDATE runs SET status=%s,pause_requested=1,lease_owner=NULL,lease_until=NULL,error='Worker interrupted. Resume explicitly; uncertain requests remain recorded.' WHERE id=%s",
                    ("failed" if row["status"] == "checking" else "paused", row["id"]),
                )
        return len(rows)

    def interrupt_calls(self, run_id: str, owner: str) -> None:
        with self.connect() as db:
            row = db.execute("SELECT lease_owner FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
            if row and row["lease_owner"] == owner:
                db.execute(
                    "UPDATE calls SET status='indeterminate',finished=%s,error='Worker interrupted before completion' WHERE run_id=%s AND status='started'",
                    (utcnow(), run_id),
                )

    def event(self, run_id: str, kind: str, data: Any, actor: str = "runtime") -> int:
        key = self.put(data)
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO events(run_id,kind,actor,data_ref,created) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                (run_id, kind, actor, key, utcnow()),
            )
            return int(cur.fetchone()["id"])

    def events(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id=%s AND id>%s ORDER BY id LIMIT %s", (run_id, after, min(limit, 1000))
            ).fetchall()
        return [{**dict(row), "data": self.get(row["data_ref"])} for row in rows]

    def add_message(self, run_id: str, session_id: str, role: str, content: Any) -> int:
        key = self.put(content)
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO messages(run_id,session_id,role,content_ref,created) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                (run_id, session_id, role, key, utcnow()),
            )
            return int(cur.fetchone()["id"])

    def messages(self, session_id: str, after: int = 0) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM messages WHERE session_id=%s AND id>%s ORDER BY id", (session_id, after)
            ).fetchall()
        return [{**dict(row), "content": self.get(row["content_ref"])} for row in rows]

    def context(
        self, run_id: str, session_id: str, role: str, messages: list[dict], tokens: dict, extra: dict | None = None
    ) -> str:
        manifest = {
            "messages": [{"role": m["role"], "content_ref": self.put(m["content"])} for m in messages],
            **(extra or {}),
        }
        context_id = uid("ctx_")
        key = self.put(manifest)
        with self.connect() as db:
            db.execute(
                "INSERT INTO contexts VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (context_id, run_id, session_id, role, key, canonical(tokens), utcnow()),
            )
        return context_id

    def contexts(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                dict(row) for row in db.execute("SELECT * FROM contexts WHERE run_id=%s ORDER BY created", (run_id,))
            ]

    def call(self, call_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM calls WHERE id=%s", (call_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["usage"] = json.loads(item["usage"])
        return item

    def start_call(self, call_id: str, run_id: str, kind: str, actor: str, request: Any) -> dict[str, Any]:
        key = self.put(request)
        with self.connect() as db:
            db.execute(
                "INSERT INTO calls(id,run_id,kind,actor,signature,status,request_ref,started) VALUES(%s,%s,%s,%s,%s,'started',%s,%s) ON CONFLICT DO NOTHING",
                (call_id, run_id, kind, actor, digest(request), key, utcnow()),
            )
            previous = db.execute("SELECT * FROM calls WHERE id=%s FOR UPDATE", (call_id,)).fetchone()
            if previous and (
                previous["request_ref"] != key
                or previous["run_id"] != run_id
                or previous["kind"] != kind
                or previous["actor"] != actor
            ):
                raise RecordConflict("Execution ID reused with different request")
        return self.call(call_id)  # type: ignore[return-value]

    def finish_call(
        self, call_id: str, status: str, response: Any = None, error: str | None = None, usage: dict | None = None
    ) -> None:
        key = self.put(response) if response is not None else None
        usage_json = canonical(usage or {})
        with self.connect() as db:
            previous = db.execute("SELECT * FROM calls WHERE id=%s FOR UPDATE", (call_id,)).fetchone()
            if previous is None:
                raise KeyError(call_id)
            if previous["status"] != "started":
                if (previous["status"], previous["response_ref"], previous["error"], previous["usage"]) == (
                    status,
                    key,
                    error,
                    usage_json,
                ):
                    return
                raise RecordConflict("Committed execution result cannot be overwritten")
            db.execute(
                "UPDATE calls SET status=%s,response_ref=%s,error=%s,usage=%s,finished=%s WHERE id=%s AND status='started'",
                (status, key, error, usage_json, utcnow(), call_id),
            )

    def mark_dispatched(self, call_id: str) -> None:
        with self.connect() as db:
            row = db.execute("SELECT request_ref FROM calls WHERE id=%s", (call_id,)).fetchone()
            reservation = self.get(row["request_ref"]).get("token_reservation", 0)
            db.execute(
                "UPDATE calls SET usage=%s WHERE id=%s AND status='started'",
                (canonical({"physical_requests": 1, "usage_unknown": True, "estimated_tokens": reservation}), call_id),
            )

    def cancel_call(self, call_id: str, usage: dict, *, sent: bool = True) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE calls SET status=%s,error='Request cancelled; remote outcome unknown',usage=%s,finished=%s WHERE id=%s AND status='started'",
                ("indeterminate" if sent else "cancelled", canonical(usage), utcnow(), call_id),
            )

    def usage(self, run_id: str) -> dict[str, Any]:
        with self.connect() as db:
            rows = db.execute("SELECT kind,status,usage FROM calls WHERE run_id=%s", (run_id,)).fetchall()
        result: dict[str, Any] = {
            "model_calls": 0,
            "tool_calls": 0,
            "physical_requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_tokens": 0,
            "indeterminate_calls": 0,
        }
        for row in rows:
            if row["kind"] in {"model", "tool"}:
                result[row["kind"] + "_calls"] += 1
            if row["status"] == "indeterminate":
                result["indeterminate_calls"] += 1
            for key, value in json.loads(row["usage"]).items():
                if key in result and isinstance(value, (int, float)):
                    result[key] += value
        return result

    def save_step(self, run_id: str, session_id: str, phase: str, payload: dict[str, Any]) -> str:
        step_id = payload["id"]
        key = self.put(payload)
        with self.connect() as db:
            db.execute(
                "INSERT INTO steps(id,run_id,session_id,local_id,phase,status,capability_id,source_id,payload_ref,created) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    step_id,
                    run_id,
                    session_id,
                    payload["local_id"],
                    phase,
                    payload["status"],
                    payload["capability_id"],
                    payload["source_id"],
                    key,
                    utcnow(),
                ),
            )
            previous = db.execute(
                "SELECT payload_ref,run_id,session_id,phase FROM steps WHERE id=%s", (step_id,)
            ).fetchone()
            if previous and (
                previous["payload_ref"],
                previous["run_id"],
                previous["session_id"],
                previous["phase"],
            ) != (key, run_id, session_id, phase):
                raise RecordConflict("Step ID reused with different content")
        return step_id

    def steps(self, run_id: str, session_id: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT payload_ref FROM steps WHERE run_id=%s", [run_id]
        if session_id:
            query += " AND session_id=%s"
            params.append(session_id)
        with self.connect() as db:
            rows = db.execute(query + " ORDER BY sequence", params).fetchall()
        return [self.get(row["payload_ref"]) for row in rows]

    def artifact(self, run_id: str, kind: str, value: Any) -> str:
        artifact_id, key = uid("art_"), self.put(value)
        with self.connect() as db:
            db.execute("INSERT INTO artifacts VALUES(%s,%s,%s,%s,%s)", (artifact_id, run_id, kind, key, utcnow()))
        return artifact_id

    def save_sample(self, run_id: str, payload: dict[str, Any]) -> str | None:
        sample_id = payload.setdefault("sample_id", uid("sample_"))
        key = self.put(payload)
        fingerprint = payload["fingerprint"]
        from .training_handoff import task_variant_key
        qualified = payload.get("training_qualification", {}).get("planner_reference_supervision", False)
        task_key = task_variant_key(payload) if qualified else ""
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO samples(id,run_id,group_id,collection,status,question,fingerprint,payload_ref,created,integrative,trainable_task_key) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    sample_id,
                    run_id,
                    payload["task_group_id"],
                    payload["collection"],
                    payload["status"],
                    payload["question"],
                    fingerprint,
                    key,
                    utcnow(),
                    bool(payload.get("validation", {}).get("integration", {}).get("eligible")),
                    task_key,
                ),
            )
        return sample_id if cur.rowcount else None

    def samples(self, run_id: str | None = None, collection: str | None = None) -> list[dict[str, Any]]:
        query, args = "SELECT * FROM samples WHERE 1=1", []
        if run_id:
            query += " AND run_id=%s"
            args.append(run_id)
        if collection:
            query += " AND collection=%s"
            args.append(collection)
        with self.connect() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY created DESC", args)]

    def sample_page(self, run_id: str | None, collection: str | None, integrative: bool,
                    query: str, page: int, page_size: int) -> dict[str, Any]:
        where = ["collection!='diagnostic'"]
        args: list[Any] = []
        if run_id:
            where.append("run_id=%s")
            args.append(run_id)
        if integrative:
            where.append("integrative IS TRUE")
        if query:
            where.append("question ILIKE %s")
            args.append("%" + query + "%")
        base = " WHERE " + " AND ".join(where)
        with self.connect() as db:
            counts = db.execute("SELECT collection,count(*) AS n FROM samples" + base + " GROUP BY collection", args).fetchall()
            filtered = base + (" AND collection=%s" if collection else "")
            params = [*args, *([collection] if collection else [])]
            rows = db.execute(
                "SELECT id,run_id,group_id,collection,status,question,created,translation_ref,integrative "
                "FROM samples" + filtered + " ORDER BY created DESC,id DESC LIMIT %s OFFSET %s",
                (*params, page_size, (page - 1) * page_size),
            ).fetchall()
        by_collection = {row["collection"]: row["n"] for row in counts}
        return {"total": by_collection.get(collection, 0) if collection else sum(by_collection.values()),
                "counts": by_collection, "page": page, "page_size": page_size,
                "samples": [{**{key: value for key, value in row.items() if key != "translation_ref"},
                             "translated": bool(row["translation_ref"])} for row in rows]}

    def sample_counts_by_run(self) -> dict[str, dict[str, int]]:
        with self.connect() as db:
            rows = db.execute("SELECT run_id,collection,integrative,count(*) AS n FROM samples "
                              "WHERE collection!='diagnostic' GROUP BY run_id,collection,integrative").fetchall()
        result: dict[str, dict[str, int]] = {}
        for row in rows:
            counts = result.setdefault(row["run_id"], {"core": 0, "integrative_core": 0})
            if row["collection"] == "core":
                counts["core"] += row["n"]
                if row["integrative"]:
                    counts["integrative_core"] += row["n"]
        return result

    def sample(self, sample_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM samples WHERE id=%s", (sample_id,)).fetchone()
        if row is None:
            raise KeyError(sample_id)
        payload = self.get(row["payload_ref"])
        payload["translation"] = self.get(row["translation_ref"]) if row["translation_ref"] else None
        return payload

    def set_translation(self, sample_id: str, translation: dict[str, Any]) -> None:
        key = self.put(translation)
        with self.connect() as db:
            db.execute("UPDATE samples SET translation_ref=%s WHERE id=%s", (key, sample_id))
