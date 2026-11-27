from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from lxml import etree, html
from trafilatura import extract

from ..settings import SourceSettings
from .base import SourceError, Transport, limit, query_text
from .tavily import POOL


def xml_root(text: str) -> etree._Element:
    return etree.fromstring(text.encode("utf-8"), parser=etree.XMLParser(resolve_entities=False, no_network=True))


def text_of(node: Any) -> str:
    return " ".join(" ".join(node.itertext()).split()) if node is not None else ""


def article_view(xml: str, args: dict[str, Any]) -> dict[str, Any]:
    root = xml_root(xml)
    sections = []
    for index, node in enumerate(root.xpath(".//body//p")):
        text = text_of(node)
        if text:
            titles = node.xpath("ancestor::sec[1]/title")
            sections.append(
                {"paragraph_id": f"p{index}", "section": text_of(titles[0]) if titles else "", "text": text}
            )
    offset = max(0, int(args.get("offset", 0)))
    count = limit(args, 12)
    return {
        "title": text_of(root.find(".//article-title")),
        "paragraphs": sections[offset : offset + count],
        "paragraph_count": len(sections),
        "offset": offset,
        "has_more": offset + count < len(sections),
        "coverage": "only returned paragraphs are visible; full source is retained for bounded rereading",
    }


def known_id(args: dict[str, Any]) -> str:
    value = args.get("id", args.get("pmid", args.get("record_id", args.get("entity_id", ""))))
    if isinstance(value, dict):
        value = value.get("id", value.get("native_id", value.get("pmid", "")))
    value = str(value).strip()
    for prefix in ("pmid:", "gene:", "hgnc:", "pmcid:"):
        value = value.removeprefix(prefix)
    if not value:
        raise SourceError("A known record ID is required")
    return value[:300]


async def pubmed(operation: str, args: dict, config: SourceSettings, transport: Transport) -> dict:
    base = config.base_url.rstrip("/")
    if operation == "search":
        params = {
            "db": "pubmed",
            "term": query_text(args),
            "retmode": "json",
            "retmax": limit(args),
            "retstart": max(0, int(args.get("offset", 0))),
            "sort": args.get("sort", "relevance"),
        }
        for key in ("mindate", "maxdate"):
            if args.get(key):
                params[key] = args[key]
                params["datetype"] = "pdat"
        payload = await transport.get_json(base + "/esearch.fcgi", params)
        result = payload.get("esearchresult", {})
        query_warnings = result.get("errorlist") or {}
        if query_warnings.get("fieldsnotfound") or set(query_warnings) - {"phrasesnotfound", "fieldsnotfound"}:
            raise SourceError("PubMed rejected query: " + json.dumps(query_warnings))
        ids = result.get("idlist", [])
        if not ids:
            return {"records": [], "total": int(result.get("count", 0)), "query_warnings": query_warnings}
        metadata = await transport.get_json(
            base + "/esummary.fcgi", {"db": "pubmed", "id": ",".join(ids), "retmode": "json"}
        )
        rows = metadata.get("result", {})
        return {
            "records": [
                {
                    "id": item,
                    "record_id": "pmid:" + item,
                    "pmid": item,
                    "title": rows.get(item, {}).get("title", ""),
                    "pub_date": rows.get(item, {}).get("pubdate", ""),
                    "journal": rows.get(item, {}).get("fulljournalname", ""),
                    "url": "https://pubmed.ncbi.nlm.nih.gov/" + item + "/",
                }
                for item in ids
            ],
            "total": int(result.get("count", len(ids))),
            "query_warnings": query_warnings,
            "coverage": "metadata only; fetch known IDs for abstracts",
        }
    record_id = known_id(args)
    if not record_id.isdigit():
        raise SourceError("PubMed expects a numeric PMID")
    if operation == "links":
        xml, _ = await transport.request(
            "GET", base + "/elink.fcgi", params={"dbfrom": "pubmed", "db": "pubmed", "id": record_id, "retmode": "xml"}
        )
        root = xml_root(xml)
        ids = root.xpath(".//LinkSetDb/Link/Id/text()")[: limit(args)]
        return {
            "records": [{"id": item, "record_id": "pmid:" + item} for item in ids],
            "coverage": "bounded linked PubMed records",
        }
    xml, _ = await transport.request(
        "GET", base + "/efetch.fcgi", params={"db": "pubmed", "id": record_id, "retmode": "xml"}
    )
    root = xml_root(xml)
    records = []
    for item in root.findall(".//PubmedArticle"):
        ids = {n.attrib.get("IdType"): n.text for n in item.findall("./PubmedData/ArticleIdList/ArticleId")}
        records.append(
            {
                "id": item.findtext("./MedlineCitation/PMID"),
                "record_id": "pmid:" + str(item.findtext("./MedlineCitation/PMID")),
                "title": text_of(item.find("./MedlineCitation/Article/ArticleTitle")),
                "abstract": "\n".join(
                    text_of(n) for n in item.findall("./MedlineCitation/Article/Abstract/AbstractText")
                ),
                "doi": ids.get("doi"),
                "pmcid": ids.get("pmc"),
                "pub_date": text_of(item.find(".//PubDate")),
            }
        )
    return {"records": records, "coverage": "PubMed metadata and abstract; not full text"}


async def europe_pmc(operation: str, args: dict, config: SourceSettings, transport: Transport) -> dict:
    base = config.base_url.rstrip("/")
    if operation == "search":
        query = query_text(args)
        sort = args.get("sort", "relevance")
        if sort in {"pub_date", "date", "publication_date"}:
            query += " sort_date:y"
        elif sort in {"cited", "citations"}:
            query += " sort_cited:y"
        elif sort != "relevance":
            raise SourceError("Europe PMC sort must be relevance, pub_date or cited")
        payload = await transport.get_json(
            base + "/search",
            {"query": query, "format": "json", "resultType": "core", "pageSize": limit(args)},
        )
        rows = payload.get("resultList", {}).get("result", [])
        return {
            "records": [
                {
                    "id": row.get("id"),
                    "record_id": ("pmid:" if row.get("source") == "MED" else row.get("source", "") + ":")
                    + str(row.get("id", "")),
                    "pmid": row.get("id") if row.get("source") == "MED" else "",
                    "pmcid": row.get("pmcid"),
                    "doi": row.get("doi"),
                    "title": row.get("title"),
                    "abstract": row.get("abstractText", ""),
                    "pub_year": row.get("pubYear"),
                    "is_open_access": row.get("isOpenAccess"),
                    "full_text_links": row.get("fullTextUrlList", {}).get("fullTextUrl", []),
                }
                for row in rows
            ],
            "total": payload.get("hitCount"),
            "coverage": "bounded search records and available abstracts",
        }
    record_id = known_id(args)
    if not record_id.upper().startswith("PMC"):
        query = f"EXT_ID:{record_id} AND SRC:MED"
        found = await transport.get_json(
            base + "/search", {"query": query, "format": "json", "resultType": "core", "pageSize": 1}
        )
        row = next(iter(found.get("resultList", {}).get("result", [])), {})
        record_id = str(row.get("pmcid", ""))
    if not re.fullmatch(r"PMC\d+", record_id, re.I):
        raise SourceError("No accessible PMC full-text identifier for this record", "unavailable")
    xml, _ = await transport.request("GET", base + "/" + record_id.upper() + "/fullTextXML")
    return {"record_id": "pmcid:" + record_id.upper(), **article_view(xml, args)}


async def pubtator(args: dict, config: SourceSettings, transport: Transport) -> dict:
    record_id = known_id(args)
    if not record_id.isdigit():
        raise SourceError("PubTator requires a numeric PMID")
    payload = await transport.get_json(
        config.base_url.rstrip("/") + "/publications/export/biocjson", {"pmids": record_id, "full": "true"}
    )

    def unwrap(value):
        if isinstance(value, list):
            return [doc for entry in value for doc in unwrap(entry)]
        if isinstance(value, dict):
            if "passages" in value:
                return [value]
            for key in ("PubTator3", "documents", "results", "data"):
                if key in value:
                    return unwrap(value[key])
        raise SourceError("Unrecognized PubTator response envelope")

    documents = unwrap(payload)
    paragraphs = []
    for document in documents:
        for passage in document.get("passages", []):
            if passage.get("text"):
                paragraphs.append(
                    {
                        "paragraph_id": str(passage.get("offset", len(paragraphs))),
                        "section": passage.get("infons", {}).get("section_type", ""),
                        "text": passage["text"],
                        "annotations": passage.get("annotations", [])[:10],
                    }
                )
    offset = max(0, int(args.get("offset", 0)))
    return {
        "record_id": "pmid:" + record_id,
        "paragraphs": paragraphs[offset : offset + limit(args, 12)],
        "paragraph_count": len(paragraphs),
        "coverage": "returned BioC passages; content availability depends on source",
    }


async def structured(source_id: str, operation: str, args: dict, config: SourceSettings, transport: Transport) -> dict:
    base = config.base_url.rstrip("/")
    if source_id == "hgnc":
        name = str(args.get("id") or args.get("name") or args.get("query") or "")
        if not name:
            raise SourceError("HGNC requires a name or ID")
        endpoint = (
            "/fetch/hgnc_id/"
            if name.upper().startswith("HGNC:")
            else "/search/"
            if operation == "search"
            else "/fetch/symbol/"
        )
        payload = await transport.get_json(
            base + endpoint + quote(name, safe=""), headers={"Accept": "application/json"}
        )
        return {
            "records": payload.get("response", {}).get("docs", [])[: limit(args)],
            "coverage": "HGNC human gene nomenclature records",
        }
    if source_id == "ensembl":
        value = str(args.get("id") or args.get("name") or args.get("query") or "")
        if not value:
            raise SourceError("Ensembl requires an ID or symbol")
        if operation == "xrefs":
            endpoint = "/xrefs/id/" + quote(value, safe="")
        elif value.startswith("ENS"):
            endpoint = "/lookup/id/" + quote(value, safe="")
        else:
            species = str(args.get("species", "homo_sapiens"))
            endpoint = "/lookup/symbol/" + quote(species, safe="") + "/" + quote(value, safe="")
        payload = await transport.get_json(base + endpoint, {"content-type": "application/json"})
        return {
            "records": (payload if isinstance(payload, list) else [payload])[: limit(args)],
            "coverage": "Ensembl record or cross references",
        }
    if source_id == "ncbi_gene":
        if operation == "search":
            query = query_text(args)
            if args.get("species"):
                query += " AND " + str(args["species"]) + "[Organism]"
            search = await transport.get_json(
                base + "/esearch.fcgi", {"db": "gene", "term": query, "retmode": "json", "retmax": limit(args)}
            )
            ids = search.get("esearchresult", {}).get("idlist", [])
            if not ids:
                return {"records": []}
        else:
            ids = [known_id(args)]
        if not all(i.isdigit() for i in ids):
            raise SourceError("NCBI Gene expects numeric IDs")
        payload = await transport.get_json(
            base + "/esummary.fcgi", {"db": "gene", "id": ",".join(ids), "retmode": "json"}
        )
        result = payload.get("result", {})
        return {
            "records": [{"id": item, "record_id": "gene:" + item, **result.get(item, {})} for item in ids],
            "coverage": "NCBI Gene summary records",
        }
    if source_id in {"fda_labels", "fda_approvals"}:
        if operation == "lookup":
            value = known_id(args)
            searches = [('id:"' + value + '"') if source_id == "fda_labels" else ('application_number:"' + value + '"')]
        elif args.get("search"):
            searches = [str(args["search"])]
        else:
            names = [part.strip() for part in re.split(r"\s+OR\s+", query_text(args), flags=re.IGNORECASE) if part.strip()][:3]
            fields = (
                ("openfda.generic_name", "openfda.brand_name")
                if source_id == "fda_labels"
                else ("products.active_ingredients.name", "products.brand_name", "openfda.generic_name")
            )
            searches = [field + ':"' + name.replace('"', "") + '"' for name in names for field in fields]
        records, attempted = [], []
        for search in searches:
            params = {"search": search, "limit": limit(args, 10), "skip": max(0, min(int(args.get("offset", 0)), 1000))}
            if config.api_key_env and os.environ.get(config.api_key_env):
                params["api_key"] = os.environ[config.api_key_env]
            attempted.append(search)
            try:
                payload = await transport.get_json(config.base_url, params)
            except SourceError as exc:
                if exc.status != "empty":
                    raise
                continue
            records = payload.get("results", [])
            if records:
                break
        if source_id == "fda_labels":
            fields = args.get(
                "fields",
                ["id", "effective_time", "openfda", "indications_and_usage", "mechanism_of_action", "clinical_studies"],
            )
            records = [
                {
                    k: v if k == "openfda" else ([str(x)[:7000] for x in v] if isinstance(v, list) else v)
                    for k, v in row.items()
                    if k in fields
                }
                for row in records
            ]
        return {
            "records": records,
            "searched": attempted,
            "coverage": (
                "Drug labels are distinct from approval records; no label match does not establish no FDA approval"
                if source_id == "fda_labels"
                else "Drugs@FDA application records may include historical products; no match does not establish no approval"
            ),
        }
    raise SourceError("Unsupported structured source")


async def web(operation: str, args: dict, config: SourceSettings, transport: Transport) -> dict:
    if operation == "search":
        driver = config.extra.get("driver", "duckduckgo")
        query = query_text(args)
        if driver == "searxng":
            payload = await transport.get_json(config.base_url.rstrip("/") + "/search", {"q": query, "format": "json"})
            return {
                "records": [
                    {"url": row.get("url"), "title": row.get("title"), "snippet": row.get("content", "")}
                    for row in payload.get("results", [])[: limit(args)]
                ]
            }
        if driver == "brave":
            key = os.environ.get(config.api_key_env, "")
            if not key:
                raise SourceError("Brave search API key is not configured", "unavailable")
            payload = await transport.get_json(
                config.base_url or "https://api.search.brave.com/res/v1/web/search",
                {"q": query, "count": limit(args)},
                {"X-Subscription-Token": key},
            )
            return {"records": payload.get("web", {}).get("results", [])[: limit(args)]}
        if driver == "tavily":
            payload = await POOL.search(
                config, transport,
                {
                    "query": query,
                    "search_depth": "basic",
                    "max_results": limit(args),
                    "include_answer": False,
                    "include_raw_content": False,
                    "include_images": False,
                    "include_published_date": True,
                },
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise SourceError("Tavily search returned no results array", "unavailable")
            return {
                "records": [
                    {
                        "url": row.get("url"),
                        "title": row.get("title"),
                        "snippet": str(row.get("content") or "")[:2000],
                        "published_date": row.get("published_date"),
                        "score": row.get("score"),
                    }
                    for row in payload["results"][: limit(args)]
                    if isinstance(row, dict) and row.get("url")
                ],
                "coverage": "Tavily search snippets; linked pages have not been fetched",
            }
        if driver != "duckduckgo":
            raise SourceError("Unknown web search driver")
        text, _ = await transport.request("GET", config.base_url, params={"q": query})
        if "anomaly" in text.lower() or "bots use duckduckgo" in text.lower():
            raise SourceError("Public search returned a bot challenge; configure SearXNG or Brave", "unavailable")
        root = html.fromstring(text)
        records = []
        for node in root.xpath("//a[contains(@class,'result__a')]")[: limit(args)]:
            href = node.get("href", "")
            if href.startswith("//"):
                href = "https:" + href
            if "duckduckgo.com/l/" in href:
                href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
            records.append({"url": href, "title": text_of(node)})
        if not records:
            raise SourceError("Search page had no parseable results; result coverage unknown", "unavailable")
        return {"records": records, "coverage": "public web search results, not fetched pages"}
    url = str(args.get("url", ""))
    if not url:
        raise SourceError("A known document URL is required")
    text, _ = await transport.request("GET", url, public_url=True)
    try:
        title = " ".join(html.fromstring(text).xpath("//title/text()"))[:200].casefold()
    except (etree.ParserError, ValueError):
        title = ""
    if any(marker in title for marker in ("checking your browser", "recaptcha", "verify you are human", "just a moment")):
        raise SourceError("Document returned an access challenge instead of article text", "unavailable")
    body = extract(text, include_comments=False, include_tables=True) or ""
    if not body:
        raise SourceError("No extractable document body", "unavailable")
    paragraphs = [{"paragraph_id": f"p{i}", "text": part} for i, part in enumerate(body.split("\n")) if part.strip()]
    if operation == "locate":
        needle = str(args.get("needle", args.get("query", ""))).lower()
        if not needle:
            raise SourceError("A locating query is required")
        paragraphs = [p for p in paragraphs if needle in p["text"].lower()]
    offset = max(0, int(args.get("offset", 0)))
    return {
        "url": url,
        "paragraphs": paragraphs[offset : offset + limit(args, 12)],
        "paragraph_count": len(paragraphs),
        "coverage": "returned document fragments only",
    }


async def run_process(arguments: list[str], timeout: int) -> tuple[int, bytes]:
    env = {**os.environ, "PYTHONUTF8": "1"}
    if proxy := os.environ.get("FACTORY_SOURCE_PROXY"):
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy)
    process = subprocess.Popen(
        arguments,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        out, _ = await asyncio.wait_for(asyncio.to_thread(process.communicate), timeout=timeout)
        return process.returncode, out
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.wait)
        raise


async def doi_fulltext(args: dict, config: SourceSettings, directory: Path) -> dict:
    executable = Path(config.path)
    if not executable.is_file():
        raise SourceError("DOI full-text executable is not configured", "unavailable")
    doi = str(args.get("doi", args.get("id", "")))
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi) or len(doi) > 400:
        raise SourceError("A known DOI is required")
    directory.mkdir(parents=True, exist_ok=True)
    returncode, out = await run_process([str(executable), doi, "-o", str(directory)], 180)
    if returncode:
        raise SourceError("DOI downloader failed; no full text obtained", "unavailable")
    try:
        result = json.loads(out.decode("utf-8-sig"))
        result = result[0] if isinstance(result, list) else result
        path = Path(result["path"]).resolve()
        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise SourceError("Downloader returned an invalid output path")
        if path.stat().st_size > 30000000:
            raise SourceError("Downloaded article exceeds size limit")
        if path.suffix.lower() == ".xml":
            return {
                "doi": doi,
                "download_source": result.get("source"),
                "_downloaded_path": str(path),
                **article_view(path.read_text(encoding="utf-8"), args),
            }
        if path.suffix.lower() != ".pdf":
            raise SourceError("Downloader did not return XML or PDF", "unavailable")
        extractor = str(config.extra.get("pdftotext", "pdftotext"))
        returncode, raw = await run_process([extractor, "-layout", str(path), "-"], 45)
        if returncode or not raw.strip():
            raise SourceError("PDF has no extractable text", "unavailable")
        paragraphs = [
            {"paragraph_id": f"p{i}", "text": t}
            for i, t in enumerate(raw.decode("utf-8", errors="replace").split("\n\n"))
            if t.strip()
        ]
        offset = max(0, int(args.get("offset", 0)))
        return {
            "doi": doi,
            "download_source": result.get("source"),
            "_downloaded_path": str(path),
            "paragraphs": paragraphs[offset : offset + limit(args, 12)],
            "paragraph_count": len(paragraphs),
            "coverage": "bounded PDF text fragments",
        }
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceError("Invalid full-text downloader result") from exc
