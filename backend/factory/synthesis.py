"""Evidence-backed integration checks; no additional model review loop."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

import networkx as nx

from .contracts import QuestionDraft, TrajectoryAudit
from .store import digest


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def quote_matches(quote: str, text: str) -> bool:
    """Accept exact excerpts, including explicit omissions in original order."""
    quote, text = normalized(quote), normalized(text)
    if len(quote) < 10:
        return False
    if quote in text:
        return True
    parts = [part.strip() for part in re.split(r"\.{3,}", quote) if part.strip()]
    if not parts or any(len(part) < 10 for part in parts):
        return False
    offset = 0
    for part in parts:
        position = text.find(part, offset)
        if position < 0:
            return False
        offset = position + len(part)
    return True


def records_in(step: dict) -> list[dict]:
    observation = step["observation"]
    if step["capability_id"] == "graph.paths":
        return [edge for path in observation.get("paths", []) for edge in path if isinstance(edge, dict)]
    if step["capability_id"] == "graph.common_neighbors":
        return [
            edge
            for candidate in observation.get("candidates", [])
            for edge in candidate.get("witnesses", [])
            if isinstance(edge, dict)
        ]
    records = observation.get("records", [observation])
    return [record for record in records if isinstance(record, dict)]


def material_aliases(record: dict, step: dict) -> set[str]:
    aliases = set()
    source = step["source_id"]

    def add(kind, value):
        if not value:
            return
        value = str(value).strip()
        if kind == "doi":
            value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value, flags=re.I).casefold()
        if kind == "pmcid":
            value = value.upper()
        aliases.add(kind + ":" + value)

    for kind in ("pmid", "pmcid", "doi"):
        add(kind, record.get(kind))
    if source == "hgnc":
        add("hgnc", record.get("hgnc_id"))
    for key in ("id", "record_id"):
        value = str(record.get(key, ""))
        if not value:
            continue
        if re.fullmatch(r"PMC\d+", value, re.I):
            add("pmcid", value)
        elif value.isdigit() and source in {"pubmed", "europe_pmc", "pubtator"}:
            add("pmid", value)
        elif value.casefold().startswith(("pmid:", "med:")):
            add("pmid", value.split(":", 1)[1])
        elif value.casefold().startswith("pmcid:"):
            add("pmcid", value.split(":", 1)[1])
        elif value.startswith("10.") or "doi.org/" in value:
            add("doi", value)
        else:
            add(source, value)
    # A single article read can reveal its PMCID/DOI after receiving a known PMID.
    # Only observed request/response bindings are used, never guessed cross-source IDs.
    if len(records_in(step)) == 1 and step["capability_id"] in {"external.documents.read", "external.records.lookup"}:
        args = step.get("args_resolved", {})
        native = str(args.get("id", ""))
        if source in {"pubmed", "europe_pmc", "pubtator"}:
            if native.isdigit():
                add("pmid", native)
            elif native.upper().startswith("PMC"):
                add("pmcid", native)
        add("doi", args.get("doi"))
    return aliases or {source + ":observation:" + digest(record)}


def material_identities(steps: list[dict]) -> dict[str, str]:
    groups = nx.utils.UnionFind()
    for step in steps:
        if step["status"] != "succeeded" or step["capability_id"].startswith("context."):
            continue
        for record in records_in(step):
            groups.union(*material_aliases(record, step))
    canonical = {}
    for group in groups.to_sets():
        preferred = min(group, key=lambda name: (not name.startswith("pmid:"), name))
        canonical.update({alias: preferred for alias in group})
    return canonical


def evidence_units(step: dict[str, Any], identities: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Match quotes against findings, not titles, IDs or provenance metadata."""
    if step["status"] != "succeeded" or step["capability_id"].startswith("context."):
        return []
    units = []
    for record in records_in(step):
        content_fields = {
            "abstract",
            "text",
            "paragraphs",
            "relation",
            "summary",
            "description",
            "indications_and_usage",
            "warnings",
            "warnings_and_cautions",
            "mechanism_of_action",
            "clinical_studies",
            "clinical_pharmacology",
            "contraindications",
            "boxed_warning",
            "adverse_reactions",
            "dosage_and_administration",
            "direct_evidence",
            "inference_gene_symbol",
            "inference_score",
            "products",
            "submissions",
        }
        if step["source_id"] in {"hgnc", "ncbi_gene", "ensembl"}:
            content_fields.update({"symbol", "name", "hgnc_id", "alias_symbol", "prev_symbol",
                                   "entrez_id", "status", "location", "otheraliases", "maplocation",
                                   "genomicinfo", "organism", "tax_id", "display_name", "biotype",
                                   "species", "seq_region_name", "start", "end", "strand", "assembly_name"})
        if record.get("relation"):
            content_fields.update({"head", "tail", "neighbor"})
        content = {key: record[key] for key in sorted(content_fields) if record.get(key)}
        if not content:
            continue
        aliases = material_aliases(record, step)
        identity = min((identities or {}).get(alias, alias) for alias in aliases)
        native = str(record.get("id") or (record.get("hgnc_id") if step["source_id"] == "hgnc" else "") or "")
        record_id = str(record.get("record_id") or record.get("doi") or native or digest(record))

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for item in value.values():
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)

        units.append(
            {
                "id": identity,
                "record_id": record_id,
                "native_id": native,
                "aliases": aliases,
                "texts": [json.dumps(content, ensure_ascii=False, sort_keys=True), "\n".join(strings(content))],
            }
        )
    return units


def citation_options(steps: list[dict]) -> list[dict]:
    """Give the reviewer selectable source excerpts instead of requiring transcription."""
    options = []
    for step in steps:
        for unit in evidence_units(step):
            text = unit["texts"][0] if step["source_id"] in {"primekg", "hgnc", "ncbi_gene", "ensembl"} else unit["texts"][-1]
            # Nonoverlapping source substrings; no model-written paraphrase.
            chunks = []
            while text and len(chunks) < 16:
                end = min(len(text), 600)
                if end < len(text):
                    boundary = max(text.rfind(". ", 200, end), text.rfind("\n", 200, end))
                    if boundary >= 200:
                        end = boundary + 1
                chunk, text = text[:end].strip(), text[end:].lstrip()
                if len(chunk) >= 10:
                    chunks.append(chunk)
            for quote in chunks:
                options.append(
                    {
                        "quote_id": "q_" + digest([step["local_id"], unit["record_id"], quote])[:16],
                        "step_id": step["local_id"],
                        "record_id": unit["record_id"],
                        "quote": quote,
                    }
                )
    return options


def resolve_citations(audit: TrajectoryAudit, options: list[dict]) -> TrajectoryAudit:
    known = {option["quote_id"]: option for option in options}
    audit = audit.model_copy(deep=True)
    for row in audit.grounding:
        for citation in row.citations:
            if not citation.quote_id:
                continue
            option = known.get(citation.quote_id)
            if (
                option
                and citation.step_id == option["step_id"]
                and (not citation.record_id or citation.record_id == option["record_id"])
            ):
                citation.quote, citation.record_id = option["quote"], option["record_id"]
            else:
                citation.quote = ""  # Invalid IDs must not fall back to a coincidentally matching quote.
    return audit


def assess_integration(draft: QuestionDraft, steps: list[dict], audit: TrajectoryAudit, validation: dict, minimum_aspects: int = 3) -> dict:
    retained = set(validation["retained_step_ids"])
    by_id = {s["local_id"]: s for s in steps if s["local_id"] in retained}
    identities = material_identities(steps)
    aspects = {a.aspect_id: a for a in draft.aspects}
    coverage: dict[str, set[str]] = {key: set() for key in aspects}
    accepted_citations = []
    issues = []
    joint = []
    grounding = {row.requirement_id: row for row in audit.grounding}
    for requirement in draft.requirements:
        row = grounding.get(requirement.requirement_id)
        if not row or not row.supported:
            continue
        cited: dict[str, set[str]] = {}
        for citation in row.citations:
            step = by_id.get(citation.step_id)
            if not step:
                continue
            matches = [
                unit
                for unit in evidence_units(step, identities)
                if (not citation.record_id or citation.record_id in {unit["id"], unit["record_id"], unit["native_id"]})
                and any(quote_matches(citation.quote, text) for text in unit["texts"])
            ]
            if matches:
                cited.setdefault(citation.step_id, set()).update(unit["id"] for unit in matches)
                accepted_citations.append(
                    {
                        "requirement_id": requirement.requirement_id,
                        **citation.model_dump(),
                        "material_ids": [u["id"] for u in matches],
                    }
                )
            else:
                issues.append(f"{requirement.requirement_id}/{citation.step_id}: quote not found in the cited material")
        sets = [set(s) for s in row.support_sets if s and set(s) <= retained and set(s) <= set(cited)]
        records = set().union(*(cited[sid] for group in sets for sid in group)) if sets else set()
        for aspect_id in requirement.aspect_ids:
            if aspect_id not in aspects:
                issues.append(f"{requirement.requirement_id}: unknown aspect {aspect_id}")
            # Individual obligations establish aspects. A generic synthesis obligation
            # must not relabel the same observations as three distinct aspects.
            elif len(set(requirement.aspect_ids)) == 1:
                coverage[aspect_id].update(records)
        joint_sets = [
            group for group in sets if len(group) >= 2 and len(set().union(*(cited[sid] for sid in group))) >= 2
        ]
        if len(set(requirement.aspect_ids) & aspects.keys()) >= 2 and joint_sets:
            joint.append(
                {
                    "requirement_id": requirement.requirement_id,
                    "aspect_ids": requirement.aspect_ids,
                    "support_sets": [sorted(g) for g in joint_sets],
                    "material_sets": [sorted(set().union(*(cited[sid] for sid in group))) for group in joint_sets],
                }
            )

    joint = [
        item
        for item in joint
        if all(aspect_id in coverage for aspect_id in item["aspect_ids"])
        and any(
            all(coverage[aspect_id] & set(materials) for aspect_id in item["aspect_ids"])
            for materials in item["material_sets"]
        )
    ]
    graph = nx.Graph()
    left = {"aspect:" + key for key in coverage}
    graph.add_nodes_from(left, bipartite=0)
    for key, records in coverage.items():
        graph.add_edges_from(("aspect:" + key, "material:" + record) for record in records)
    matching = nx.bipartite.maximum_matching(graph, top_nodes=left)
    independent_aspects = sum(node in matching for node in left)
    if len(aspects) < minimum_aspects or len(aspects) != len(draft.aspects):
        issues.append(f"At least {minimum_aspects} distinct research aspects are required")
    if independent_aspects < minimum_aspects:
        issues.append(f"Fewer than {minimum_aspects} aspects have distinct, quote-backed material contributions")
    if not joint:
        issues.append("No question requirement demonstrably combines multiple evidence steps")
    if not audit.integration_coherent or not draft.integration_goal.strip():
        issues.append("The aspects do not yet establish a coherent joint research question")
    return {
        "eligible": bool(validation["planning_eligible"] and not issues),
        "aspect_count": len(aspects),
        "independent_aspects": independent_aspects,
        "material_count": len(set().union(*coverage.values())) if coverage else 0,
        "aspects": [{**a.model_dump(), "material_ids": sorted(coverage[key])} for key, a in aspects.items()],
        "joint_requirements": joint,
        "integration_goal": draft.integration_goal,
        "coherence_explanation": audit.integration_explanation,
        "verified_citations": accepted_citations,
        "issues": list(dict.fromkeys(issues)),
        "verification": "semantic_coherence_plus_exact_quotes_and_distinct_material_matching",
    }


def is_integrative(payload: dict) -> bool:
    return bool(payload.get("validation", {}).get("integration", {}).get("eligible"))


def count_integrative(store, rows: list[dict]) -> int:
    return sum(row["collection"] == "core" and (
        bool(row["integrative"]) if row.get("integrative") is not None
        else is_integrative(store.get(row["payload_ref"]))
    ) for row in rows)
