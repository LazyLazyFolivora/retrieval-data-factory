from __future__ import annotations

import asyncio
import base64
import copy
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx

from ..contracts import Action, utcnow
from ..settings import Settings
from ..store import Store, digest
from .base import SourceError, Transport
from .external import doi_fulltext, europe_pmc, pubmed, pubtator, structured, web
from .graph import GraphSource, ctd_lookup, graph_relations
from .tavily import keys as tavily_keys

CAPABILITY_NEEDS = {
    "graph.resolve": ["entity_disambiguation", "identifier_resolution"],
    "graph.neighbors": ["relationship_discovery", "candidate_set"],
    "graph.relations": ["endpoint_relationships"],
    "graph.common_neighbors": ["shared_intermediates", "candidate_set"],
    "graph.paths": ["multi_hop_connections", "edge_witnesses"],
    "external.documents.search": ["document_discovery"],
    "external.documents.read": ["original_evidence", "study_conditions"],
    "external.references.expand": ["linked_records"],
}
RECORD_NEEDS = {
    "hgnc": ["gene_nomenclature", "aliases"],
    "ncbi_gene": ["gene_annotation", "organism", "molecular_properties"],
    "ensembl": ["genomic_annotation", "cross_references"],
    "ctd": ["chemical_gene_disease_associations"],
    "fda_labels": ["label_indications", "label_conditions", "regulatory_context"],
    "fda_approvals": ["approval_records", "regulatory_dates"],
    "pubmed": ["article_abstract", "study_conditions"],
}

PROFILES: dict[str, dict[str, Any]] = {
    "primekg": {
        "label": "PrimeKG",
        "channel": "graph",
        "description": "Local biomedical association graph. Resolve names before ID-based operations. Associations alone do not establish causality.",
        "ops": {
            "graph.resolve": ("resolve", {"name": "Known entity name or native ID; returns candidates[*].entity_ref", "limit": "candidate limit"}),
            "graph.neighbors": (
                "neighbors",
                {
                    "entity": "Known entity_ref or returned entity object",
                    "relation": "optional stored relation",
                    "direction": "in/out/both",
                    "target_type": "optional node type",
                    "limit": "up to 100",
                    "offset": "page offset",
                },
            ),
            "graph.relations": (
                "relations",
                {"entity": "known entity", "target": "known target entity", "relation": "optional relation"},
            ),
            "graph.common_neighbors": (
                "common_neighbors",
                {
                    "entities": "2-5 known entity references",
                    "relation": "optional relation",
                    "target_type": "optional node type",
                    "limit": "candidate limit",
                },
            ),
            "graph.paths": (
                "paths",
                {
                    "start": "known entity",
                    "target": "known entity",
                    "max_hops": "1-4",
                    "relation": "optional relation",
                    "limit": "bounded paths",
                },
            ),
        },
    },
    "ctd": {
        "label": "CTD",
        "channel": "external",
        "description": "Local chemical-disease evidence records, including direct vs inferred evidence and PubMed IDs.",
        "ops": {
            "external.records.search": (
                "search",
                {"query": "known chemical ID/name or disease name", "limit": "record limit"},
            ),
            "external.records.lookup": (
                "lookup",
                {"query": "known chemical ID/name or disease name", "limit": "record limit"},
            ),
        },
    },
    "pubmed": {
        "label": "PubMed",
        "channel": "external",
        "description": "Biomedical paper search, metadata, abstracts and linked records. Search returns metadata; fetch known PMID for abstract.",
        "ops": {
            "external.documents.search": (
                "search",
                {
                    "query": "PubMed keywords or {terms:[...],operator:AND/OR}",
                    "limit": "result limit",
                    "offset": "page offset",
                    "mindate": "optional YYYY/MM/DD",
                    "maxdate": "optional date",
                    "sort": "relevance or pub_date",
                },
            ),
            "external.records.lookup": ("lookup", {"id": "known PMID"}),
            "external.documents.read": ("read", {"id": "known PMID; returns one abstract, not full text; no limit or offset"}),
            "external.references.expand": ("links", {"id": "known PMID", "limit": "linked record limit"}),
        },
    },
    "europe_pmc": {
        "label": "Europe PMC",
        "channel": "external",
        "description": "Paper search with available abstracts and open PMC full text. Full text is returned as bounded indexed paragraphs.",
        "ops": {
            "external.documents.search": (
                "search",
                {"query": "Europe PMC query, date/field syntax supported", "sort": "relevance, pub_date or cited", "limit": "result limit"},
            ),
            "external.documents.read": (
                "read",
                {"id": "known PMCID or PMID with an accessible PMCID; full text only", "offset": "paragraph offset", "limit": "up to 12 paragraphs"},
            ),
        },
    },
    "pubtator": {
        "label": "PubTator",
        "channel": "external",
        "description": "Known PMID BioC passages and annotations; document availability varies.",
        "ops": {
            "external.documents.read": (
                "read",
                {"id": "known PMID", "offset": "passage offset", "limit": "passage limit"},
            )
        },
    },
    "hgnc": {
        "label": "HGNC",
        "channel": "external",
        "description": "Human gene nomenclature, identifiers and aliases. Not a general disease or drug database.",
        "ops": {
            "external.records.search": (
                "search",
                {"query": "known human gene name or symbol", "limit": "record limit"},
            ),
            "external.records.lookup": (
                "lookup",
                {"id": "HGNC ID, or use name for symbol", "name": "known symbol", "limit": "record limit"},
            ),
        },
    },
    "ncbi_gene": {
        "label": "NCBI Gene",
        "channel": "external",
        "description": "Gene identification and summary records with species context.",
        "ops": {
            "external.records.search": (
                "search",
                {"query": "gene name or concept", "species": "optional organism", "limit": "record limit"},
            ),
            "external.records.lookup": ("lookup", {"id": "known numeric GeneID"}),
        },
    },
    "ensembl": {
        "label": "Ensembl",
        "channel": "external",
        "description": "Gene stable-ID/symbol lookup and cross references. Species defaults to homo_sapiens and can be explicit.",
        "ops": {
            "external.records.lookup": (
                "lookup",
                {
                    "id": "known stable Ensembl ID, or name",
                    "name": "known gene symbol",
                    "species": "species for symbol lookup",
                },
            ),
            "external.references.expand": ("xrefs", {"id": "known Ensembl ID", "limit": "record limit"}),
        },
    },
    "doi_fulltext": {
        "label": "DOI full text",
        "channel": "external",
        "description": "Configured article downloader; reads returned XML/PDF. Retrieval may require publisher credentials.",
        "ops": {
            "external.documents.read": (
                "read",
                {"doi": "known DOI", "offset": "paragraph offset", "limit": "paragraph limit"},
            )
        },
    },
    "web": {
        "label": "Web",
        "channel": "external",
        "description": "General web search and bounded public HTML reading. Search provider is configurable; blocked or challenged search is unavailable, not evidence of absence.",
        "ops": {
            "external.documents.search": ("search", {"query": "search concepts", "limit": "result limit"}),
            "external.documents.read": (
                "read",
                {"url": "known public URL", "offset": "paragraph offset", "limit": "paragraph limit"},
            ),
            "external.documents.locate": (
                "locate",
                {"url": "known URL", "needle": "literal text to locate", "limit": "match limit"},
            ),
        },
    },
    "fda_labels": {
        "label": "FDA labels",
        "channel": "external",
        "description": "Drug label sections. Presence in labels does not establish FDA approval.",
        "ops": {
            "external.records.search": (
                "search",
                {
                    "query": "generic drug name",
                    "search": "optional explicit openFDA field query",
                    "fields": "optional label sections",
                    "limit": "record limit",
                    "offset": "page offset",
                },
            ),
            "external.records.lookup": ("lookup", {"id": "known label record ID", "fields": "optional sections"}),
        },
    },
    "fda_approvals": {
        "label": "Drugs@FDA",
        "channel": "external",
        "description": "Drug applications, products and submissions. Search by a known generic/ingredient or brand drug name, not a disease; records may be historical.",
        "ops": {
            "external.records.search": (
                "search",
                {
                    "query": "known generic/ingredient or brand drug name; disease-only terms do not search indications",
                    "search": "optional explicit openFDA query",
                    "limit": "record limit",
                    "offset": "page offset",
                },
            ),
            "external.records.lookup": ("lookup", {"id": "known application number"}),
        },
    },
}


def visible_view(value: Any, budget: int = 22000) -> tuple[Any, bool]:
    remaining, truncated = [budget], [False]

    def visit(item: Any, depth: int = 0) -> Any:
        if depth > 10:
            truncated[0] = True
            return "[nested content retained in material storage]"
        if isinstance(item, str):
            amount = max(0, min(4000, remaining[0]))
            remaining[0] -= min(len(item), amount)
            if len(item) > amount:
                truncated[0] = True
                return item[:amount] + " [material continues]"
            return item
        if isinstance(item, list):
            if len(item) > 12:
                truncated[0] = True
            return [visit(v, depth + 1) for v in item[:12]]
        if isinstance(item, dict):
            if len(item) > 60:
                truncated[0] = True
            return {k: visit(v, depth + 1) for k, v in list(item.items())[:60]}
        return item

    return visit(value), truncated[0]


def resolve_refs(value: Any, results: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if "from_step" in value:
            if set(value) != {"from_step", "path"} or not isinstance(value["path"], list):
                raise SourceError("Result reference must contain only from_step and path")
            step_id = value["from_step"]
            if step_id not in results:
                raise SourceError("Reference is not yet public or available: " + str(step_id))
            result = results[step_id]
            try:
                for part in value["path"]:
                    if isinstance(result, list):
                        if not isinstance(part, int) or part < 0:
                            raise ValueError("List references require nonnegative integer indexes")
                        result = result[part]
                    elif isinstance(result, dict) and isinstance(part, str):
                        result = result[part]
                    else:
                        raise ValueError("Invalid reference traversal")
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise SourceError("Reference path is outside the visible return: " + str(value)) from exc
            return copy.deepcopy(result)
        return {k: resolve_refs(v, results) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_refs(v, results) for v in value]
    return value


class Registry:
    def __init__(
        self, settings: Settings, store: Store, client: httpx.AsyncClient,
        owner: str | None = None, proxy_client: httpx.AsyncClient | None = None,
    ):
        self.settings, self.store, self.client = settings, store, client
        self.owner = owner
        self.proxy_client = proxy_client

    def catalog(self, source_ids: list[str] | None = None) -> list[dict[str, Any]]:
        result = []
        for source_id, profile in PROFILES.items():
            config = self.settings.sources.get(source_id)
            enabled = bool(config and config.enabled)
            reason = str(config.extra.get("disabled_reason", "Disabled in configuration")) if config and not enabled else ""
            if enabled and source_id in {"primekg", "ctd", "doi_fulltext"} and config and not Path(config.path).is_file():
                reason = "Configure an existing read-only database or executable path"
            elif enabled and config and not config.base_url and source_id not in {"primekg", "ctd", "doi_fulltext"}:
                reason = "Configure the service endpoint"
            elif enabled and source_id == "web" and config and config.extra.get("driver") == "tavily":
                if not tavily_keys(config):
                    reason = "Set TAVILY_API_KEYS or TAVILY_API_KEY in the project .env and restart the backend"
            configured = enabled and not reason
            source_schema = {}
            if source_id == "primekg" and configured and config:
                try:
                    source_schema["relation_values"] = graph_relations(
                        str(Path(config.path).resolve()), Path(config.path).stat().st_mtime_ns
                    )
                    source_schema["node_type_values"] = [
                        "gene/protein",
                        "disease",
                        "drug",
                        "effect/phenotype",
                        "biological_process",
                        "molecular_function",
                        "cellular_component",
                        "pathway",
                        "anatomy",
                        "exposure",
                    ]
                except (sqlite3.Error, OSError) as exc:
                    reason, configured = "Graph schema unavailable: " + str(exc), False
            if source_ids and source_id not in source_ids:
                continue
            version: dict[str, Any] = {
                "adapter": "rdf-3" if source_id == "pubmed" else "rdf-2" if source_id == "europe_pmc" else "rdf-1",
                "endpoint": config.base_url if config else "",
            }
            if config and config.path and Path(config.path).is_file():
                stat = Path(config.path).stat()
                version.update(size=stat.st_size, modified_ns=stat.st_mtime_ns, version_kind="file_stat")
            result.append(
                {
                    "source_id": source_id,
                    "label": profile["label"],
                    "channel": profile["channel"],
                    "description": profile["description"],
                    "source_schema": source_schema,
                    "configured": configured,
                    "enabled": enabled,
                    "availability": "not_checked" if configured else "unavailable",
                    "configuration_message": reason,
                    "version": version,
                    "capabilities": [
                        {"capability_id": key, "operation": value[0], "arguments": value[1],
                         "information_types": RECORD_NEEDS.get(source_id, ["structured_records"]) if key.startswith("external.records.") else CAPABILITY_NEEDS.get(key, ["source_specific_information"])}
                        for key, value in profile["ops"].items()
                    ],
                }
            )
        return result

    def candidates(self, source_ids: list[str] | None = None) -> list[dict[str, Any]]:
        return [p for p in self.catalog(source_ids) if p["configured"]]

    def bind(self, action: Action, source_ids: list[str] | None = None) -> tuple[str, str]:
        candidates = self.candidates(source_ids)
        if action.source_id:
            candidates = [p for p in candidates if p["source_id"] == action.source_id]
        for profile in candidates:
            source_id = profile["source_id"]
            if action.capability_id in PROFILES[source_id]["ops"]:
                operation, arguments = PROFILES[source_id]["ops"][action.capability_id]
                unknown = set(action.semantic_args) - set(arguments)
                if unknown and not action.source_id:
                    continue
                if unknown:
                    raise SourceError("Unsupported source arguments: " + ", ".join(sorted(unknown)))
                return source_id, operation
        raise SourceError(
            "No configured source satisfies the requested capability and source constraint", "unavailable"
        )

    async def execute(
        self,
        action: Action,
        run_id: str,
        session_id: str,
        phase: str,
        results: dict[str, Any],
        allowed_sources: list[str],
    ) -> dict[str, Any]:
        attempt = self.store.run(run_id)["cursor"].get("attempt", 0)
        if self.owner:
            self.store.assert_lease(run_id, self.owner)
        execution_id = session_id + ":" + action.step_id + f":attempt{attempt}"
        for prior in self.store.steps(run_id, session_id):
            if prior["local_id"] == action.step_id and (
                prior["status"] in {"succeeded", "empty", "skipped"} or prior["id"] == execution_id
            ):
                if prior["action"] != action.model_dump():
                    raise SourceError("Execution ID reused with changed action")
                return prior
        started = time.monotonic()
        source_id = action.source_id or "unbound"
        payload: dict[str, Any] = {
            "id": execution_id,
            "local_id": action.step_id,
            "session_id": session_id,
            "actor_id": session_id,
            "phase": phase,
            "capability_id": action.capability_id,
            "source_id": source_id,
            "action": action.model_dump(),
            "created": utcnow(),
            "args_template": action.semantic_args,
            "depends_on": action.depends_on,
        }
        guard = (lambda: self.store.assert_lease(run_id, self.owner)) if self.owner else None
        client = (self.proxy_client if self.proxy_client and source_id in self.settings.source_proxy_sources
                  else self.client)
        transport = Transport(client, self.store, run_id, execution_id, guard)
        call_id = execution_id + ":logical"
        previous_call = self.store.call(call_id)
        if previous_call and previous_call["status"] not in {"succeeded", "empty", "unavailable", "failed"}:
            raise SourceError("Uncertain execution requires an explicitly new attempt", "indeterminate")
        self.store.start_call(
            call_id,
            run_id,
            "context" if action.capability_id.startswith("context.") else "tool",
            session_id,
            action.model_dump(),
        )
        if previous_call and previous_call["response_ref"]:
            recovered = self.store.get(previous_call["response_ref"])
            self.store.save_step(run_id, session_id, phase, recovered)
            return recovered
        try:
            if action.condition:
                condition = action.condition
                selected = resolve_refs({"from_step": condition.from_step, "path": condition.path}, results)
                proceed = (
                    (not selected)
                    if condition.operator == "empty"
                    else bool(selected)
                    if condition.operator == "not_empty"
                    else selected == condition.value
                )
                if not proceed:
                    payload.update(status="skipped", observation={"condition_not_met": True}, raw_refs=[])
                    self.store.finish_call(call_id, "succeeded", payload, usage={})
                    self.store.save_step(run_id, session_id, phase, payload)
                    self.store.event(run_id, "tool.skipped", payload, session_id)
                    return payload
            if action.capability_id in {"context.read", "context.search"}:
                args = resolve_refs(action.semantic_args, results)
                earlier = list({s["local_id"]: s for s in self.store.steps(run_id, session_id)}.values())
                if action.capability_id == "context.search":
                    needle = str(args.get("query", "")).lower()
                    if not needle:
                        raise SourceError("A context search query is required")
                    matches = []
                    for step in earlier:
                        if needle in json_text(step.get("observation", {})).lower():
                            matches.append({"step_id": step["local_id"], "observation": step["observation"]})
                    result = {"matches": matches[: max(1, min(int(args.get("limit", 3)), 6))]}
                else:
                    step = next((s for s in earlier if s["local_id"] == args.get("step_id")), None)
                    if step is None:
                        raise SourceError("Material is outside this session's authorized observations")
                    payload["material_dependencies"] = [step["local_id"]]
                    material = (
                        self.store.get(step["raw_observation_ref"])
                        if step.get("raw_observation_ref")
                        else step["observation"]
                    )
                    text = json_text(material)
                    offset, length = (
                        max(0, int(args.get("offset", 0))),
                        max(100, min(int(args.get("limit", 6000)), 12000)),
                    )
                    result = {
                        "source_step_id": step["local_id"],
                        "offset": offset,
                        "text": text[offset : offset + length],
                        "has_more": offset + length < len(text),
                    }
                result, limited = visible_view(result)
                if action.capability_id == "context.search":
                    payload["material_dependencies"] = [m["step_id"] for m in result["matches"]]
                payload.update(
                    source_id="context",
                    operation=action.capability_id,
                    status="succeeded",
                    args_resolved=args,
                    observation=result,
                    raw_refs=[],
                    view_limited=limited,
                    usage={"physical_requests": 0},
                )
                self.store.finish_call(call_id, "succeeded", payload)
                self.store.save_step(run_id, session_id, phase, payload)
                self.store.event(run_id, "context.material_read", payload, session_id)
                return payload
            source_id, operation = self.bind(action, allowed_sources)
            args = resolve_refs(action.semantic_args, results)
            config = self.settings.sources[source_id]
            payload.update(
                source_id=source_id,
                operation=operation,
                args_resolved=args,
                binding={
                    "source_id": source_id,
                    "capability_id": action.capability_id,
                    "operation": operation,
                    "adapter_version": "rdf-3" if source_id == "pubmed" else "rdf-2" if source_id == "europe_pmc" else "rdf-1",
                },
            )
            signature = digest(
                {
                    "source": source_id,
                    "operation": operation,
                    "args": args,
                    "version": next(p["version"] for p in self.catalog() if p["source_id"] == source_id),
                }
            )
            cached = next(
                (
                    p
                    for p in reversed(self.store.steps(run_id))
                    if p.get("request_signature") == signature and p["status"] in {"succeeded", "empty"}
                ),
                None,
            )
            payload["request_signature"] = signature
            if cached:
                payload.update(
                    status=cached["status"],
                    observation=cached["observation"],
                    raw_refs=cached.get("raw_refs", []),
                    reused_from=cached["id"],
                    usage={"physical_requests": 0},
                    original_usage=cached.get("usage", {}),
                )
                if cached.get("raw_observation_ref"):
                    payload["raw_observation_ref"] = cached["raw_observation_ref"]
            else:
                if source_id == "primekg":
                    graph = GraphSource(config.path, str(config.extra.get("entity_catalog", "")))
                    result = await asyncio.to_thread(graph.execute, operation, args)
                elif source_id == "ctd":
                    result = await asyncio.to_thread(ctd_lookup, config.path, args)
                elif source_id == "pubmed":
                    result = await pubmed(operation, args, config, transport)
                elif source_id == "europe_pmc":
                    result = await europe_pmc(operation, args, config, transport)
                elif source_id == "pubtator":
                    result = await pubtator(args, config, transport)
                elif source_id in {"hgnc", "ncbi_gene", "ensembl", "fda_labels", "fda_approvals"}:
                    result = await structured(source_id, operation, args, config, transport)
                elif source_id == "doi_fulltext":
                    result = await doi_fulltext(args, config, self.store.root / "downloads" / digest(execution_id))
                elif source_id == "web":
                    result = await web(operation, args, config, transport)
                else:
                    raise SourceError("No source adapter registered", "unavailable")
                if source_id == "doi_fulltext" and result.get("_downloaded_path"):
                    material_path = Path(result.pop("_downloaded_path")).resolve()
                    if not material_path.is_relative_to((self.store.root / "downloads").resolve()):
                        raise SourceError("Downloaded file is outside the run workspace")
                    raw_ref = self.store.put(
                        {
                            "doi": args.get("doi", args.get("id")),
                            "filename": material_path.name,
                            "encoding": "base64",
                            "content": base64.b64encode(material_path.read_bytes()).decode("ascii"),
                        }
                    )
                    transport.raw_refs.append(raw_ref)
                    material_path.unlink()
                    payload["physical_request_count_complete"] = False
                    payload["download_note"] = (
                        "External downloader internal requests are not instrumented; no zero-cost claim."
                    )
                payload["raw_observation_ref"] = self.store.put(result)
                result, limited = visible_view(result)
                lists = [result[k] for k in ("records", "candidates", "paths", "paragraphs") if k in result]
                status = "empty" if lists and not any(lists) else "succeeded"
                payload.update(
                    status=status,
                    observation=result,
                    raw_refs=transport.raw_refs,
                    view_limited=limited,
                    usage={"physical_requests": transport.count, "elapsed_seconds": time.monotonic() - started},
                )
        except (SourceError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
            payload.update(
                status=getattr(exc, "status", "failed"),
                observation={"error": str(exc)[:2000]},
                raw_refs=transport.raw_refs,
                usage={"physical_requests": transport.count, "elapsed_seconds": time.monotonic() - started},
            )
        if guard:
            guard()
        self.store.finish_call(
            call_id, payload["status"], payload, usage={"elapsed_seconds": time.monotonic() - started}
        )
        self.store.save_step(run_id, session_id, phase, payload)
        self.store.event(run_id, "tool." + payload["status"], payload, session_id)
        return payload


def json_text(value: Any) -> str:
    from ..store import canonical

    return canonical(value)
