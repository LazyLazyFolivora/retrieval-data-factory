from __future__ import annotations

import sqlite3
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any

from .base import SourceError, limit, query_text


class GraphSource:
    def __init__(self, path: str, catalog_path: str = ""):
        self.path, self.catalog_path = Path(path), Path(catalog_path) if catalog_path else None

    def connect(self, path: Path | None = None) -> sqlite3.Connection:
        target = path or self.path
        if not target.is_file():
            raise SourceError("Read-only graph file is not configured or not found", "unavailable")
        db = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        deadline = time.monotonic() + 12
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        return db

    @staticmethod
    def entity(name: str, native_id: str, entity_type: str) -> dict[str, Any]:
        return {
            "name": name,
            "native_id": str(native_id),
            "entity_type": entity_type,
            "entity_ref": f"primekg:{entity_type}:{native_id}",
        }

    def resolve(self, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("entity", args.get("name", args.get("query", ""))))
        count = limit(args)
        candidates: list[dict[str, Any]] = []
        if self.catalog_path and self.catalog_path.is_file():
            db = self.connect(self.catalog_path)
            try:
                normalized = " ".join(name.lower().strip().split())
                rows = db.execute(
                    "SELECT * FROM entities WHERE normalized_name=? OR normalized_id=? OR canonical_id=? LIMIT ?",
                    (normalized, normalized, name, count),
                ).fetchall()
                if not rows and len(normalized) >= 3:
                    rows = db.execute(
                        "SELECT * FROM entities WHERE normalized_name>=? AND normalized_name<? LIMIT ?",
                        (normalized, normalized + "\uffff", count),
                    ).fetchall()
                candidates = [self.entity(row["name"], row["native_id"], row["entity_type"]) for row in rows]
            finally:
                db.close()
        if not candidates:
            db = self.connect()
            try:
                for side in ("head", "tail"):
                    rows = db.execute(
                        f"SELECT DISTINCT {side},{side}_id,{side}_type FROM edges WHERE {side}=? OR {side}_id=? LIMIT ?",
                        (name, name, count),
                    ).fetchall()
                    candidates.extend(self.entity(row[0], row[1], row[2]) for row in rows)
            finally:
                db.close()
        unique = {item["entity_ref"]: item for item in candidates}
        return {
            "candidates": list(unique.values())[:count],
            "coverage": "bounded entity match; not an exhaustive synonym resolver",
        }

    def _entity(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict) and "native_id" in value:
            return value
        text = str(value)
        if text.startswith("primekg:"):
            parts = text.split(":", 2)
            return self.entity(text, parts[-1], parts[1])
        candidates = self.resolve({"name": text, "limit": 3})["candidates"]
        if len(candidates) != 1:
            raise SourceError("Entity is missing or ambiguous; call graph.resolve and use an entity_ref")
        return candidates[0]

    def neighbors(self, args: dict[str, Any]) -> dict[str, Any]:
        entity = self._entity(args.get("entity", args.get("entity_ref", "")))
        direction = args.get("direction", "both")
        relation = args.get("relation")
        if relation and relation not in graph_relations(str(self.path.resolve()), self.path.stat().st_mtime_ns):
            raise SourceError(
                "Unknown stored relation. Use one of "
                + ", ".join(graph_relations(str(self.path.resolve()), self.path.stat().st_mtime_ns))
                + "; or omit relation and filter by target_type."
            )
        target_type = args.get("target_type")
        target = self._entity(args["target"]) if args.get("target") else None
        count = limit(args, 100)
        offset = max(0, min(int(args.get("offset", 0)), 10000))
        records = []
        db = self.connect()
        try:
            queries, all_values = [], []
            for side in ("head",) if direction == "out" else ("tail",) if direction == "in" else ("head", "tail"):
                other = "tail" if side == "head" else "head"
                clauses, values = [f"{side}_id=?"], [entity["native_id"]]
                if entity.get("entity_type"):
                    clauses.append(f"{side}_type=?")
                    values.append(entity["entity_type"])
                if relation:
                    clauses.append("relation=?")
                    values.append(relation)
                if target:
                    clauses.extend([f"{other}_id=?", f"{other}_type=?"])
                    values.extend([target["native_id"], target["entity_type"]])
                if target_type:
                    clauses.append(f"{other}_type=?")
                    values.append(target_type)
                queries.append("SELECT rowid AS edge_id,* FROM edges WHERE " + " AND ".join(clauses))
                all_values.extend(values)
            rows = db.execute(
                "SELECT * FROM (" + " UNION ".join(queries) + ") ORDER BY edge_id LIMIT ? OFFSET ?",
                (*all_values, count + 1, offset),
            ).fetchall()
            for row in rows:
                other = (
                    "tail"
                    if row["head_id"] == entity["native_id"] and row["head_type"] == entity["entity_type"]
                    else "head"
                )
                records.append(
                    {
                        "record_id": f"primekg:edge:{row['edge_id']}",
                        "relation": row["relation"],
                        "head": self.entity(row["head"], row["head_id"], row["head_type"]),
                        "tail": self.entity(row["tail"], row["tail_id"], row["tail_type"]),
                        "neighbor": self.entity(row[other], row[other + "_id"], row[other + "_type"]),
                        "source": row["source"],
                        "interpretation": "Stored association; direction alone does not establish causality.",
                    }
                )
        finally:
            db.close()
        unique = {r["record_id"]: r for r in records}
        return {
            "entity": entity,
            "records": list(unique.values())[:count],
            "has_more": len(unique) > count,
            "offset": offset,
            "coverage": "bounded stored associations",
        }

    def execute(self, operation: str, args: dict[str, Any]) -> dict[str, Any]:
        if operation == "resolve":
            return self.resolve(args)
        if operation == "neighbors":
            return self.neighbors(args)
        if operation == "relations":
            self._entity(args.get("target", ""))
            rows = self.neighbors(args)
            rows["coverage"] = "stored endpoint-pair relations; this graph is not complete scientific knowledge"
            return rows
        if operation == "common_neighbors":
            entities = args.get("entities", [])
            if not isinstance(entities, list) or not 2 <= len(entities) <= 5:
                raise SourceError("common_neighbors requires 2 to 5 known entities")
            sets = [
                self.neighbors(
                    {
                        "entity": e,
                        "relation": args.get("relation"),
                        "target_type": args.get("target_type"),
                        "limit": 100,
                    }
                )
                for e in entities
            ]
            common = set.intersection(*[{r["neighbor"]["entity_ref"] for r in s["records"]} for s in sets])
            return {
                "candidates": [
                    {
                        "entity": next(
                            r["neighbor"] for s in sets for r in s["records"] if r["neighbor"]["entity_ref"] == ref
                        ),
                        "witnesses": [r for s in sets for r in s["records"] if r["neighbor"]["entity_ref"] == ref],
                    }
                    for ref in sorted(common)[: limit(args)]
                ],
                "complete": not any(s["has_more"] for s in sets),
                "coverage": "intersection within returned bounded adjacencies",
            }
        if operation == "paths":
            start, target = self._entity(args.get("start", "")), self._entity(args.get("target", ""))
            max_hops, expansions = max(1, min(int(args.get("max_hops", 2)), 4)), 0
            queue, paths = (
                deque([(start, [], {start["entity_ref"] if "entity_ref" in start else start["native_id"]})]),
                [],
            )
            while queue and expansions < 20 and len(paths) < limit(args, 10):
                node, route, seen = queue.popleft()
                if len(route) >= max_hops:
                    continue
                result = self.neighbors({"entity": node, "relation": args.get("relation"), "limit": 50})
                expansions += 1
                for edge in result["records"]:
                    neighbor = edge["neighbor"]
                    if (
                        neighbor["native_id"] == target["native_id"]
                        and neighbor["entity_type"] == target["entity_type"]
                    ):
                        paths.append(route + [edge])
                    elif neighbor["entity_ref"] not in seen:
                        queue.append((neighbor, route + [edge], seen | {neighbor["entity_ref"]}))
            return {
                "paths": paths[: limit(args, 10)],
                "expansions": expansions,
                "complete": False,
                "coverage": "bounded path search; absence is not an exhaustive negative",
            }
        raise SourceError("Unsupported graph operation")


@lru_cache(maxsize=4)
def graph_relations(path: str, modified_ns: int) -> tuple[str, ...]:
    db = GraphSource(path).connect()
    try:
        return tuple(sorted(row[0] for row in db.execute("SELECT DISTINCT relation FROM edges")))
    finally:
        db.close()


@lru_cache(maxsize=4)
def _ctd_names(path: str, modified_ns: int) -> dict[str, str]:
    # Walk distinct indexed IDs rather than scanning millions of evidence rows.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    deadline = time.monotonic() + 60
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        ids = db.execute("""WITH RECURSIVE ids(id) AS (
          SELECT min(chemical_id) FROM ctd_records
          UNION ALL SELECT (SELECT min(chemical_id) FROM ctd_records WHERE chemical_id>ids.id)
          FROM ids WHERE id IS NOT NULL)
          SELECT id FROM ids WHERE id IS NOT NULL""").fetchall()
        return {
            db.execute("SELECT chemical_name FROM ctd_records WHERE chemical_id=? LIMIT 1", (row[0],))
            .fetchone()[0]
            .casefold(): row[0]
            for row in ids
        }
    finally:
        db.close()


def ctd_lookup(path: str, args: dict[str, Any]) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        raise SourceError("CTD index is not configured or not found", "unavailable")
    name = query_text(args)
    db = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    deadline = time.monotonic() + 12
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        predicate, value, distinct_key = "chemical_id=?", name, "disease_id"
        if not db.execute("SELECT 1 FROM ctd_records WHERE chemical_id=? LIMIT 1", (name,)).fetchone():
            predicate, value, distinct_key = "normalized_disease_name=?", name.lower(), "chemical_id"
        if not db.execute(f"SELECT 1 FROM ctd_records WHERE {predicate} LIMIT 1", (value,)).fetchone():
            chemical_id = _ctd_names(str(target.resolve()), target.stat().st_mtime_ns).get(name.casefold())
            if chemical_id:
                predicate, value, distinct_key = "chemical_id=?", chemical_id, "disease_id"
                deadline = time.monotonic() + 12
        wanted = limit(args)
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        groups = (
            ("direct_evidence IS NOT NULL AND direct_evidence<>''", "LENGTH(COALESCE(pubmed_ids,'')) DESC"),
            ("(direct_evidence IS NULL OR direct_evidence='')", "COALESCE(inference_score,0) DESC"),
        )
        candidates = []
        for evidence_filter, ranking in groups:
            ranked = db.execute(
                f"WITH ranked AS (SELECT *, ROW_NUMBER() OVER "
                f"(PARTITION BY {distinct_key} ORDER BY {ranking}) AS evidence_rank "
                f"FROM ctd_records WHERE {predicate} AND {evidence_filter}) "
                f"SELECT * FROM ranked WHERE evidence_rank=1 ORDER BY {ranking} LIMIT ?",
                (value, max(wanted * 4, 32)),
            ).fetchall()
            candidates.append([{k: v for k, v in dict(row).items() if k != "evidence_rank"} for row in ranked])
        for group, quota in zip(candidates, ((wanted + 1) // 2, wanted // 2), strict=True):
            if quota == 0:
                continue
            selected = 0
            for row in group:
                key = str(row.get(distinct_key) or row.get("normalized_disease_name") or row.get("chemical_id"))
                if key in seen:
                    continue
                rows.append(row)
                seen.add(key)
                selected += 1
                if selected >= quota:
                    break
        if len(rows) < wanted:
            for group in candidates:
                for row in group:
                    key = str(row.get(distinct_key) or row.get("normalized_disease_name") or row.get("chemical_id"))
                    if key not in seen:
                        rows.append(row)
                        seen.add(key)
                    if len(rows) >= wanted:
                        break
                if len(rows) >= wanted:
                    break
        return {
            "records": rows,
            "coverage": "bounded diverse CTD records; exact chemical names/IDs or disease names; cited direct and high-score inferred evidence balanced when available",
        }
    finally:
        db.close()
