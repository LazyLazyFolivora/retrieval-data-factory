import asyncio
import sqlite3

import httpx
import pytest
from factory.contracts import Action, Condition, RunRequest
from factory.settings import Settings, SourceSettings
from factory.sources.base import SourceError, Transport
from factory.sources.external import pubmed, pubtator
from factory.sources.graph import GraphSource, ctd_lookup
from factory.sources.registry import Registry, resolve_refs


async def test_pubmed_ids_belong_to_article_not_its_reference_list():
    class XMLTransport:
        async def request(self, *args, **kwargs):
            return (
                """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>123</PMID><Article><ArticleTitle>Actual article</ArticleTitle><Abstract><AbstractText>Actual abstract.</AbstractText></Abstract></Article></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.1234/actual</ArticleId><ArticleId IdType="pmc">PMC123</ArticleId></ArticleIdList><ReferenceList><Reference><ArticleIdList><ArticleId IdType="doi">10.5678/reference</ArticleId><ArticleId IdType="pmc">PMC999</ArticleId></ArticleIdList></Reference></ReferenceList></PubmedData></PubmedArticle></PubmedArticleSet>""",
                None,
            )

    result = await pubmed("read", {"id": "123"}, SourceSettings(base_url="https://fixture.test"), XMLTransport())
    record = result["records"][0]
    assert record["doi"] == "10.1234/actual" and record["pmcid"] == "PMC123"
    assert record["abstract"] == "Actual abstract."


def test_graph_pair_beyond_first_hundred_edges(tmp_path):
    path = tmp_path / "graph.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE edges(head,relation,tail,head_id,tail_id,head_type,tail_type,source)")
        db.executemany(
            "INSERT INTO edges VALUES(?,?,?,?,?,?,?,?)",
            [("A", "related", f"B{i}", "1", str(i), "gene", "disease", "fixture") for i in range(150)],
        )
    result = GraphSource(str(path)).execute("relations", {"entity": "primekg:gene:1", "target": "primekg:disease:149"})
    assert len(result["records"]) == 1 and result["records"][0]["tail"]["native_id"] == "149"


def test_graph_bidirectional_pagination_covers_both_directions(tmp_path):
    path = tmp_path / "paging.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE edges(head,relation,tail,head_id,tail_id,head_type,tail_type,source)")
        rows = [("A", "related", f"B{i}", "1", str(i + 10), "gene", "disease", "fixture") for i in range(100)]
        rows += [(f"C{i}", "related", "A", str(i + 200), "1", "disease", "gene", "fixture") for i in range(100)]
        db.executemany("INSERT INTO edges VALUES(?,?,?,?,?,?,?,?)", rows)
    graph = GraphSource(str(path))
    first = graph.neighbors({"entity": "primekg:gene:1", "limit": 100})
    second = graph.neighbors({"entity": "primekg:gene:1", "limit": 100, "offset": 100})
    assert len(first["records"]) == len(second["records"]) == 100
    assert first["has_more"] and not second["has_more"]
    assert len({r["record_id"] for r in first["records"] + second["records"]}) == 200


async def test_fulltext_xml_adapter_preserves_material(tmp_path, monkeypatch):
    import json

    from factory.sources import external

    executable = tmp_path / "download.exe"
    executable.touch()
    directory = tmp_path / "article"
    directory.mkdir()
    article = directory / "article.xml"
    article.write_text(
        "<article><front><article-title>Fixture</article-title></front><body><sec><title>Results</title><p>Original full text evidence.</p></sec></body></article>"
    )

    async def process(args, timeout):
        return 0, json.dumps([{"success": True, "path": str(article), "source": "fixture"}]).encode()

    monkeypatch.setattr(external, "run_process", process)
    result = await external.doi_fulltext({"doi": "10.1234/fixture"}, SourceSettings(path=str(executable)), directory)
    assert result["paragraphs"][0]["text"] == "Original full text evidence."
    assert result["_downloaded_path"] == str(article.resolve())


def test_ctd_names_and_ids_with_indexed_lookup(tmp_path):
    path = tmp_path / "ctd.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ctd_records(chemical_id,chemical_name,normalized_disease_name,direct_evidence)")
        db.execute("CREATE INDEX chemical ON ctd_records(chemical_id)")
        db.execute("CREATE INDEX disease ON ctd_records(normalized_disease_name)")
        db.execute("INSERT INTO ctd_records VALUES('D001241','Aspirin','pain','therapeutic')")
    for query in ("aspirin", "D001241", "pain"):
        assert ctd_lookup(str(path), {"query": query})["records"][0]["chemical_id"] == "D001241"


@pytest.mark.parametrize(
    "envelope", [lambda d: d, lambda d: {"documents": d}, lambda d: {"PubTator3": [{"documents": d}]}]
)
async def test_pubtator_recognizes_envelopes(envelope):
    class TransportFixture:
        async def get_json(self, *args):
            return envelope([{"passages": [{"text": "Observed passage", "offset": 0}]}])

    result = await pubtator({"id": "123"}, SourceSettings(base_url="https://fixture.test"), TransportFixture())
    assert result["paragraphs"][0]["text"] == "Observed passage"


def test_automatic_source_binding_skips_incompatible_signature():
    registry = Registry(Settings(), None, None)
    action = Action(
        step_id="s1",
        capability_id="external.records.search",
        semantic_args={"query": "BRCA1", "species": "Homo sapiens"},
    )
    assert registry.bind(action)[0] == "ncbi_gene"


def test_references_reject_future_and_negative_indices():
    with pytest.raises(SourceError):
        resolve_refs({"from_step": "future", "path": []}, {})
    with pytest.raises(SourceError):
        resolve_refs({"from_step": "s1", "path": [-1]}, {"s1": ["hidden"]})


async def test_false_condition_does_not_resolve_unavailable_branch_args(store):
    run = store.create_run(RunRequest(research_scope="test condition evaluation"), status="checking")
    async with httpx.AsyncClient() as client:
        registry = Registry(Settings(), store, client)
        action = Action(
            step_id="s2",
            capability_id="external.documents.read",
            source_id="pubmed",
            semantic_args={"id": {"from_step": "s1", "path": ["records", 0, "id"]}},
            condition=Condition(from_step="s1", path=["records"], operator="not_empty"),
        )
        step = await registry.execute(
            action, run["id"], "session", "reference_replay", {"s1": {"records": []}}, ["pubmed"]
        )
        assert step["status"] == "skipped"


async def test_cancelled_http_is_not_left_started(store):
    run = store.create_run(RunRequest(research_scope="cancel HTTP request"), status="checking")
    ready = asyncio.Event()

    async def slow(request):
        ready.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        transport = Transport(client, store, run["id"], "exec")
        task = asyncio.create_task(transport.get_json("https://fixture.test/data"))
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert store.call("exec:http:1")["status"] == "indeterminate"


@pytest.mark.parametrize("status", [200, 400])
async def test_source_credentials_never_enter_material_or_errors(store, status):
    run = store.create_run(RunRequest(research_scope="Credential redaction fixture"), status="checking")
    secret = "REVIEW_FAKE_KEY_123"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json={"message": "ok"}))
    ) as client:
        transport = Transport(client, store, run["id"], "redaction")
        try:
            await transport.get_json("https://fixture.test/data", {"api_key": secret, "query": "EGFR"})
        except SourceError as exc:
            assert secret not in str(exc)
    call = store.call("redaction:http:1")
    assert secret not in str(call)
    assert secret not in str(store.get(call["request_ref"]))
    if call["response_ref"]:
        assert secret not in str(store.get(call["response_ref"]))
