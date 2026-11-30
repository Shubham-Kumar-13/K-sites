import json

from k_sites.rag_system.biological_retriever import (
    AbstractCache,
    BiologicalRetriever,
    EuropePmcClient,
    NcbiClient,
    QueryBuilder,
    pack_publications,
)
from k_sites.rag_system.literature_context import LiteratureRecord


def record(pmid="123", title="Gene knockout", abstract="GeneA null mice were viable.", **kwargs):
    return LiteratureRecord(
        pmid=pmid,
        pmcid=kwargs.get("pmcid"),
        title=title,
        abstract=abstract,
        full_text=None,
        authors=[],
        journal="Test Journal",
        publication_date="2024",
        doi=None,
        keywords=[],
        citation_count=kwargs.get("citation_count"),
    )


class Response:
    def __init__(self, payload=None, content=b"", status=200):
        self.payload = payload
        self.content = content
        self.status_code = status
        self.ok = status < 400

    def json(self):
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def test_cache_round_trip_and_expiry(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("k_sites.rag_system.biological_retriever.time.time", lambda: clock[0])
    cache = AbstractCache(tmp_path, ttl_seconds=10)
    cache.set("abstracts", "key", {"pmid": "123"})

    assert cache.get("abstracts", "key") == {"pmid": "123"}
    clock[0] = 1011.0
    assert cache.get("abstracts", "key") is None


def test_query_builder_uses_aliases_and_requested_organism():
    builder = QueryBuilder("smn1", "7955", ["survival motor neuron 1", "SMN1"])
    queries = builder.build(include_compensatory=True)

    assert len(queries) == 5
    assert "zebrafish" in queries[0]
    assert '"survival motor neuron 1"[Title/Abstract]' in queries[0]
    assert queries[1].count('"SMN1"[Title/Abstract]') == 0
    assert "paralog" in queries[-1]
    assert '"smn1"' in builder.europe_pmc_query()


def test_ncbi_search_uses_server_key_and_caches_pmids(tmp_path, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "server-secret")
    session = Session([Response({"esearchresult": {"idlist": ["1", "2"]}})])
    client = NcbiClient(cache=AbstractCache(tmp_path), session=session, retmax=50)

    assert client.search("GeneA knockout") == ["1", "2"]
    assert client.search("GeneA knockout") == ["1", "2"]
    assert len(session.calls) == 1
    assert session.calls[0][1]["params"]["api_key"] == "server-secret"
    assert session.calls[0][1]["params"]["retmax"] == 50


def test_ncbi_fetches_xml_in_batches_then_uses_abstract_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("k_sites.rag_system.biological_retriever.time.sleep", lambda _: None)
    xml = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>123</PMID>
    <Article><ArticleTitle>GeneA knockout</ArticleTitle><Abstract><AbstractText>Null mice were viable.</AbstractText></Abstract>
    <Journal><Title>Test Journal</Title></Journal></Article></MedlineCitation>
    <PubmedData><ArticleIdList><ArticleId IdType='doi'>10.1/test</ArticleId></ArticleIdList></PubmedData>
    </PubmedArticle></PubmedArticleSet>"""
    cache = AbstractCache(tmp_path)
    session = Session([Response(content=xml)])
    client = NcbiClient(cache=cache, session=session)

    first = client.fetch_records(["123"])
    second = client.fetch_records(["123"])

    assert first[0].title == "GeneA knockout"
    assert second[0].abstract == "Null mice were viable."
    assert len(session.calls) == 1


def test_europe_pmc_records_are_parsed():
    session = Session([Response({"resultList": {"result": [{
        "pmid": "321", "title": "Fallback paper", "abstractText": "GeneA deletion was lethal.",
        "journalTitle": "Journal", "pubYear": "2023", "citedByCount": 8,
        "authorList": {"author": [{"fullName": "A Researcher"}]},
    }]}})])
    records = EuropePmcClient(session=session).search("GeneA knockout")

    assert records[0].pmid == "321"
    assert records[0].authors == ["A Researcher"]
    assert records[0].citation_count == 8


def test_pack_publications_uses_budget_instead_of_paper_count():
    publications = [record(str(index), abstract="short abstract") for index in range(30)]
    assert len(pack_publications(publications, 100000)) == 30

    packed = pack_publications(publications, 400)
    assert 0 < len(packed) < 30

    truncated = pack_publications([record("long", abstract="detailed evidence " * 500)], 400)
    assert len(truncated) == 1
    assert "truncated for context budget" in truncated[0].abstract


class FakeNcbi:
    def __init__(self, records):
        self.records = records
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return [publication.pmid for publication in self.records]

    def fetch_records(self, pmids):
        return [publication for publication in self.records if publication.pmid in pmids]


class FakeAliases:
    def resolve(self, gene_symbol, organism_taxid):
        return ["example protein"]


class FakeEurope:
    def __init__(self):
        self.calls = 0

    def search(self, query):
        self.calls += 1
        return []


class FakeRanker:
    def __init__(self):
        self.calls = 0

    def rank(self, query, documents):
        self.calls += 1
        return list(reversed(documents))


def test_biological_retriever_ranks_packs_and_reuses_cached_result(tmp_path):
    records = [
        record("1", title="Unrelated study", abstract="Example1 expression was measured."),
        record("2", title="Direct null study", abstract="Example1 null homozygotes died embryonically."),
        record("3", title="Viable knockout", abstract="A second Example1 knockout was viable."),
    ]
    ncbi = FakeNcbi(records)
    ranker = FakeRanker()
    retriever = BiologicalRetriever(
        ncbi=ncbi,
        alias_resolver=FakeAliases(),
        europe_pmc=FakeEurope(),
        ranker=ranker,
        reranker=False,
        cache=AbstractCache(tmp_path),
    )

    first = retriever.retrieve("Example1", "10090", context_token_budget=10000)
    calls_after_first = ranker.calls
    second = retriever.retrieve("Example1", "10090", context_token_budget=10000)

    assert [publication.pmid for publication in first] == ["3", "2", "1"]
    assert [publication.pmid for publication in second] == ["3", "2", "1"]
    assert ranker.calls == calls_after_first == 1
    assert second and retriever.last_stats["cached"] is True
    assert all("example protein" in query for query in ncbi.queries)
