"""Biomedical literature retrieval, ranking, caching, and context packing for RAG."""

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import requests

from k_sites.rag_system.literature_context import LiteratureMiner, LiteratureRecord

logger = logging.getLogger(__name__)

_NCBI_LOCK = threading.Lock()
_NCBI_LAST_REQUEST = 0.0

ORGANISM_TERMS = {
    "9606": '("Homo sapiens"[MeSH Terms] OR human[Title/Abstract] OR humans[Title/Abstract])',
    "10090": '("Mus musculus"[MeSH Terms] OR mouse[Title/Abstract] OR mice[Title/Abstract] OR murine[Title/Abstract])',
    "10116": '("Rattus norvegicus"[MeSH Terms] OR rat[Title/Abstract] OR rats[Title/Abstract])',
    "7955": '("Danio rerio"[MeSH Terms] OR zebrafish[Title/Abstract] OR "D. rerio"[Title/Abstract])',
    "7227": '("Drosophila melanogaster"[MeSH Terms] OR Drosophila[Title/Abstract] OR fly[Title/Abstract] OR flies[Title/Abstract])',
    "6239": '("Caenorhabditis elegans"[MeSH Terms] OR "C. elegans"[Title/Abstract] OR worm[Title/Abstract] OR nematode[Title/Abstract])',
    "4932": '("Saccharomyces cerevisiae"[MeSH Terms] OR yeast[Title/Abstract] OR budding yeast[Title/Abstract])',
    "559292": '("Saccharomyces cerevisiae"[MeSH Terms] OR yeast[Title/Abstract] OR budding yeast[Title/Abstract])',
    "3702": '("Arabidopsis thaliana"[MeSH Terms] OR Arabidopsis[Title/Abstract])',
    "8364": '(Xenopus[MeSH Terms] OR Xenopus[Title/Abstract])',
    "8355": '(Xenopus[MeSH Terms] OR Xenopus[Title/Abstract])',
}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _clean_names(gene_symbol: str, aliases: Iterable[str]) -> List[str]:
    names = []
    for value in [gene_symbol, *aliases]:
        value = re.sub(r"\s+", " ", str(value or "")).strip().strip('"')
        if not 2 <= len(value) <= 160:
            continue
        if value.casefold() not in {name.casefold() for name in names}:
            names.append(value)
    return names


class AbstractCache:
    def __init__(self, directory: Optional[Path] = None, ttl_seconds: Optional[int] = None):
        self.directory = Path(
            directory or os.getenv("KSITES_RAG_CACHE_DIR") or (Path.home() / ".k_sites_cache" / "rag")
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds or _env_int("KSITES_RAG_CACHE_TTL", 86400)
        self._lock = threading.RLock()

    def _path(self, namespace: str, key: str) -> Path:
        digest = hashlib.sha256(f"{namespace}\0{key}".encode("utf-8")).hexdigest()
        safe_namespace = re.sub(r"[^a-zA-Z0-9_-]", "-", namespace)[:40]
        return self.directory / f"{safe_namespace}-{digest}.json"

    def get(self, namespace: str, key: str, ttl_seconds: Optional[int] = None):
        path = self._path(namespace, key)
        with self._lock:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                maximum_age = ttl_seconds or self.ttl_seconds
                if time.time() - payload["stored_at"] > maximum_age:
                    return None
                return payload["value"]
            except (OSError, ValueError, KeyError, TypeError):
                return None

    def set(self, namespace: str, key: str, value) -> None:
        path = self._path(namespace, key)
        temporary = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")
        with self._lock:
            try:
                temporary.write_text(
                    json.dumps({"stored_at": time.time(), "value": value}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(temporary, path)
            except OSError as error:
                logger.warning("Could not write RAG cache %s: %s", path, error)
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


class NcbiClient:
    def __init__(self, cache: Optional[AbstractCache] = None, session=None, retmax: Optional[int] = None):
        self.email = os.getenv("NCBI_EMAIL") or os.getenv("K_SITES_NCBI_EMAIL") or "user@example.com"
        self.api_key = os.getenv("NCBI_API_KEY") or os.getenv("K_SITES_NCBI_API_KEY") or ""
        self.base_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
        self.cache = cache or AbstractCache()
        self.session = session or requests.Session()
        self.retmax = retmax or _env_int("KSITES_RAG_SEARCH_RETMAX", 100)
        self.batch_size = _env_int("KSITES_RAG_NCBI_BATCH_SIZE", 100)

    def _request(self, endpoint: str, params: Dict, timeout: int = 45):
        global _NCBI_LAST_REQUEST
        request_params = dict(params)
        request_params.setdefault("email", self.email)
        if self.api_key:
            request_params["api_key"] = self.api_key
        last_error = None
        for attempt in range(3):
            try:
                interval = 0.1 if self.api_key else 0.34
                with _NCBI_LOCK:
                    wait = interval - (time.monotonic() - _NCBI_LAST_REQUEST)
                    if wait > 0:
                        time.sleep(wait)
                    _NCBI_LAST_REQUEST = time.monotonic()
                response = self.session.get(
                    self.base_url + endpoint, params=request_params, timeout=timeout
                )
                response.raise_for_status()
                return response
            except (requests.RequestException, ValueError) as error:
                last_error = error
                if attempt < 2:
                    time.sleep(0.5 * (2 ** attempt))
        raise RuntimeError(f"NCBI {endpoint} request failed: {last_error}")

    def get_json(self, endpoint: str, params: Dict) -> Dict:
        response = self._request(endpoint, {**params, "retmode": "json"})
        try:
            return response.json()
        except ValueError as error:
            raise RuntimeError(f"NCBI {endpoint} returned invalid JSON") from error

    def search(self, query: str, retmax: Optional[int] = None) -> List[str]:
        maximum = retmax or self.retmax
        cache_key = f"{query}|{maximum}"
        cached = self.cache.get("pubmed-search", cache_key, ttl_seconds=21600)
        if cached is not None:
            return [str(pmid) for pmid in cached]
        data = self.get_json("esearch.fcgi", {
            "db": "pubmed", "term": query, "retmax": maximum, "sort": "relevance",
        })
        pmids = data.get("esearchresult", {}).get("idlist", [])
        self.cache.set("pubmed-search", cache_key, pmids)
        return [str(pmid) for pmid in pmids]

    def fetch_records(self, pmids: Sequence[str]) -> List[LiteratureRecord]:
        records = {}
        missing = []
        for pmid in dict.fromkeys(str(value) for value in pmids):
            cached = self.cache.get("pubmed-abstract", pmid)
            if cached:
                try:
                    records[pmid] = LiteratureRecord(**cached)
                except TypeError:
                    missing.append(pmid)
            else:
                missing.append(pmid)
        parser = LiteratureMiner()
        for start in range(0, len(missing), self.batch_size):
            batch = missing[start:start + self.batch_size]
            response = self._request("efetch.fcgi", {
                "db": "pubmed", "id": ",".join(batch), "retmode": "xml",
            }, timeout=75)
            try:
                root = ET.fromstring(response.content)
            except (ET.ParseError, ValueError) as error:
                raise RuntimeError("NCBI efetch returned invalid PubMed XML") from error
            for article in root.findall(".//PubmedArticle"):
                record = parser._parse_pubmed_article(article)
                if record and record.pmid:
                    records[record.pmid] = record
                    self.cache.set("pubmed-abstract", record.pmid, asdict(record))
        return [records[pmid] for pmid in dict.fromkeys(str(value) for value in pmids) if pmid in records]


class AliasResolver:
    def __init__(self, ncbi: NcbiClient, cache: Optional[AbstractCache] = None, session=None):
        self.ncbi = ncbi
        self.cache = cache or ncbi.cache
        self.session = session or requests.Session()

    def resolve(self, gene_symbol: str, organism_taxid: str) -> List[str]:
        cache_key = f"{organism_taxid}:{gene_symbol.casefold()}"
        cached = self.cache.get("gene-aliases", cache_key, ttl_seconds=604800)
        if cached is not None:
            return list(cached)
        aliases = []
        try:
            response = self.session.get("https://mygene.info/v3/query", params={
                "q": f"symbol:{gene_symbol}", "species": organism_taxid,
                "fields": "symbol,name,alias,other_names", "size": 1,
            }, timeout=20)
            response.raise_for_status()
            hits = response.json().get("hits", [])
            if hits:
                hit = hits[0]
                for field in ("alias", "other_names"):
                    value = hit.get(field) or []
                    aliases.extend(value if isinstance(value, list) else [value])
                if hit.get("name"):
                    aliases.append(hit["name"])
        except (requests.RequestException, ValueError) as error:
            logger.info("MyGene alias lookup failed for %s: %s", gene_symbol, error)
        if not aliases:
            try:
                found = self.ncbi.get_json("esearch.fcgi", {
                    "db": "gene", "term": f"{gene_symbol}[Gene Name] AND {organism_taxid}[Taxonomy ID]",
                    "retmax": 1,
                })
                ids = found.get("esearchresult", {}).get("idlist", [])
                if ids:
                    summary = self.ncbi.get_json("esummary.fcgi", {"db": "gene", "id": ids[0]})
                    record = summary.get("result", {}).get(ids[0], {})
                    for field in ("otheraliases", "otherdesignations"):
                        aliases.extend(re.split(r"[,|]", record.get(field) or ""))
                    if record.get("description"):
                        aliases.append(record["description"])
            except RuntimeError as error:
                logger.info("NCBI Gene alias lookup failed for %s: %s", gene_symbol, error)
        aliases = _clean_names("", aliases)
        aliases = [alias for alias in aliases if alias.casefold() != gene_symbol.casefold()]
        self.cache.set("gene-aliases", cache_key, aliases)
        return aliases


class QueryBuilder:
    LOSS = '(knockout[Title/Abstract] OR "knock-out"[Title/Abstract] OR "null mutation"[Title/Abstract] OR "null allele"[Title/Abstract] OR deletion[Title/Abstract] OR deficient[Title/Abstract] OR "loss-of-function"[Title/Abstract] OR "loss of function"[Title/Abstract] OR inactivation[Title/Abstract] OR CRISPR[Title/Abstract])'
    PHENOTYPE = '(phenotype[Title/Abstract] OR phenotypic[Title/Abstract] OR viability[Title/Abstract] OR viable[Title/Abstract] OR lethal[Title/Abstract] OR lethality[Title/Abstract] OR survival[Title/Abstract] OR "developmental defect"[Title/Abstract])'
    COMPENSATION = '(compensation[Title/Abstract] OR compensatory[Title/Abstract] OR redundancy[Title/Abstract] OR paralog[Title/Abstract] OR "genetic buffering"[Title/Abstract])'

    def __init__(self, gene_symbol: str, organism_taxid: str, aliases: Iterable[str] = ()):
        self.gene_symbol = gene_symbol
        self.organism_taxid = organism_taxid
        self.names = _clean_names(gene_symbol, aliases)

    def _gene_clause(self) -> str:
        return "(" + " OR ".join(f'"{name}"[Title/Abstract]' for name in self.names) + ")"

    def build(self, include_compensatory: bool = True) -> List[str]:
        gene = self._gene_clause()
        organism = ORGANISM_TERMS.get(str(self.organism_taxid))
        queries = []
        if organism:
            queries.append(f"{gene} AND {self.LOSS} AND {organism}")
        queries.extend([
            f"{gene} AND {self.LOSS}",
            f"{gene} AND {self.PHENOTYPE}",
            f"{gene} AND ({self.LOSS} OR {self.PHENOTYPE})",
        ])
        if include_compensatory:
            queries.append(f"{gene} AND {self.COMPENSATION}")
        return queries

    def europe_pmc_query(self, include_compensatory: bool = True) -> str:
        gene = "(" + " OR ".join(f'"{name}"' for name in self.names) + ")"
        effects = "knockout OR \"knock-out\" OR deletion OR mutant OR viability OR lethal OR phenotype"
        if include_compensatory:
            effects += " OR compensation OR paralog"
        return f"{gene} AND ({effects})"


class EuropePmcClient:
    def __init__(self, session=None, retmax: Optional[int] = None):
        self.session = session or requests.Session()
        self.retmax = retmax or _env_int("KSITES_RAG_SEARCH_RETMAX", 100)

    def search(self, query: str) -> List[LiteratureRecord]:
        try:
            response = self.session.get(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={"query": query, "format": "json", "resultType": "core", "pageSize": self.retmax},
                timeout=45,
            )
            response.raise_for_status()
            results = response.json().get("resultList", {}).get("result", [])
        except (requests.RequestException, ValueError) as error:
            logger.warning("Europe PMC search failed: %s", error)
            return []
        records = []
        for item in results:
            pmid = str(item.get("pmid") or (item.get("id") if item.get("source") == "MED" else "") or "")
            if not pmid:
                continue
            authors = item.get("authorList", {}).get("author", [])
            keywords = item.get("keywordList", {}).get("keyword", [])
            records.append(LiteratureRecord(
                pmid=pmid,
                pmcid=item.get("pmcid"),
                title=item.get("title") or "",
                abstract=item.get("abstractText") or "",
                full_text=None,
                authors=[author.get("fullName", "") for author in authors],
                journal=item.get("journalTitle") or "",
                publication_date=str(item.get("pubYear") or ""),
                doi=item.get("doi"),
                keywords=keywords,
                citation_count=item.get("citedByCount"),
            ))
        return records


class SemanticScholarClient:
    def __init__(self, session=None):
        self.session = session or requests.Session()

    def citation_counts(self, pmids: Sequence[str]) -> Dict[str, int]:
        if not pmids:
            return {}
        try:
            response = self.session.post(
                "https://api.semanticscholar.org/graph/v1/paper/batch",
                params={"fields": "citationCount"},
                json={"ids": [f"PMID:{pmid}" for pmid in pmids[:500]]},
                timeout=30,
            )
            response.raise_for_status()
            rows = response.json()
        except (requests.RequestException, ValueError) as error:
            logger.info("Semantic Scholar citation lookup failed: %s", error)
            return {}
        return {
            str(pmid): row.get("citationCount", 0)
            for pmid, row in zip(pmids, rows)
            if isinstance(row, dict)
        }


class EmbeddingRanker:
    def __init__(self, query_model: Optional[str] = None, article_model: Optional[str] = None):
        self.query_model_name = query_model or os.getenv("KSITES_RAG_QUERY_ENCODER", "ncbi/MedCPT-Query-Encoder")
        self.article_model_name = article_model or os.getenv("KSITES_RAG_ARTICLE_ENCODER", "ncbi/MedCPT-Article-Encoder")
        self._loaded = False

    def _load(self):
        if self._loaded:
            return
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer
        except ImportError as error:
            raise RuntimeError("MedCPT retrieval requires torch and transformers") from error
        self.torch = torch
        self.device = os.getenv("KSITES_RAG_EMBEDDING_DEVICE") or ("cuda" if torch.cuda.is_available() else "cpu")
        self.query_tokenizer = AutoTokenizer.from_pretrained(self.query_model_name)
        self.article_tokenizer = AutoTokenizer.from_pretrained(self.article_model_name)
        self.query_model = AutoModel.from_pretrained(self.query_model_name).to(self.device).eval()
        self.article_model = AutoModel.from_pretrained(self.article_model_name).to(self.device).eval()
        self._loaded = True

    def _encode(self, texts: List[str], query: bool):
        self._load()
        tokenizer = self.query_tokenizer if query else self.article_tokenizer
        model = self.query_model if query else self.article_model
        vectors = []
        with self.torch.inference_mode():
            for start in range(0, len(texts), 16):
                tokens = tokenizer(
                    texts[start:start + 16], padding=True, truncation=True, max_length=512,
                    return_tensors="pt",
                ).to(self.device)
                embedding = model(**tokens).last_hidden_state[:, 0]
                vectors.append(self.torch.nn.functional.normalize(embedding, p=2, dim=1).cpu())
        return self.torch.cat(vectors)

    def rank(self, query: str, documents: List[LiteratureRecord]) -> List[LiteratureRecord]:
        if not documents:
            return []
        query_embedding = self._encode([query], query=True)
        document_embedding = self._encode(
            [f"{document.title} {document.abstract}" for document in documents], query=False
        )
        scores = (document_embedding @ query_embedding.T).squeeze(1).tolist()
        return [document for _, document in sorted(zip(scores, documents), key=lambda item: item[0], reverse=True)]


class CrossEncoderReranker:
    def __init__(self, model_name: Optional[str] = None, candidate_count: Optional[int] = None):
        self.model_name = model_name or os.getenv("KSITES_RAG_RERANKER", "ncbi/MedCPT-Cross-Encoder")
        self.candidate_count = candidate_count or _env_int("KSITES_RAG_RERANK_CANDIDATES", 40)
        self._model = None

    def rank(self, query: str, documents: List[LiteratureRecord]) -> List[LiteratureRecord]:
        if not documents:
            return []
        if self._model is None:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as error:
                raise RuntimeError("MedCPT reranking requires sentence-transformers") from error
            self._model = CrossEncoder(
                self.model_name,
                device=os.getenv("KSITES_RAG_RERANK_DEVICE") or None,
            )
        head = documents[:self.candidate_count]
        tail = documents[self.candidate_count:]
        pairs = [[query, f"{document.title} {document.abstract}"] for document in head]
        scores = self._model.predict(pairs, show_progress_bar=False)
        ranked = [document for _, document in sorted(zip(scores, head), key=lambda item: item[0], reverse=True)]
        return ranked + tail


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text or "") / 3))


def pack_publications(publications: List[LiteratureRecord], context_token_budget: int) -> List[LiteratureRecord]:
    packed = []
    remaining = max(0, context_token_budget)
    for publication in publications:
        fixed_cost = estimate_tokens(f"PMID {publication.pmid}\nTitle: {publication.title}\nAbstract: \n\n") + 20
        abstract_cost = estimate_tokens(publication.abstract)
        if fixed_cost + abstract_cost <= remaining:
            packed.append(publication)
            remaining -= fixed_cost + abstract_cost
            if remaining == 0:
                break
            continue
        available = remaining - fixed_cost
        if available >= 300:
            abstract = publication.abstract[:available * 3].rsplit(" ", 1)[0] + " [truncated for context budget]"
            packed.append(replace(publication, abstract=abstract))
        break
    return packed


class BiologicalRetriever:
    def __init__(
        self,
        ncbi: Optional[NcbiClient] = None,
        alias_resolver: Optional[AliasResolver] = None,
        europe_pmc: Optional[EuropePmcClient] = None,
        ranker=None,
        reranker=None,
        cache: Optional[AbstractCache] = None,
        semantic_scholar: Optional[SemanticScholarClient] = None,
    ):
        self.cache = cache or AbstractCache()
        self.ncbi = ncbi or NcbiClient(cache=self.cache)
        self.alias_resolver = alias_resolver or AliasResolver(self.ncbi, cache=self.cache)
        self.europe_pmc = europe_pmc or EuropePmcClient()
        self.ranker = ranker
        self.reranker = reranker
        self.semantic_scholar = semantic_scholar
        self.last_stats = {}

    def retrieve(
        self,
        gene_symbol: str,
        organism_taxid: str = "9606",
        include_compensatory: bool = True,
        aliases: Optional[List[str]] = None,
        context_token_budget: Optional[int] = None,
        biological_context: Optional[str] = None,
    ) -> List[LiteratureRecord]:
        budget = context_token_budget or _env_int("KSITES_RAG_CONTEXT_TOKENS", 24000)
        resolved_aliases = _clean_names("", [*(aliases or []), *self.alias_resolver.resolve(gene_symbol, organism_taxid)])
        builder = QueryBuilder(gene_symbol, organism_taxid, resolved_aliases)
        cache_key = json.dumps({
            "gene": gene_symbol.casefold(), "taxid": organism_taxid, "aliases": resolved_aliases,
            "compensatory": include_compensatory, "budget": budget,
            "biological_context": biological_context or "",
            "query_encoder": os.getenv("KSITES_RAG_QUERY_ENCODER", "ncbi/MedCPT-Query-Encoder"),
            "reranker": os.getenv("KSITES_RAG_RERANKER", "ncbi/MedCPT-Cross-Encoder"),
        }, sort_keys=True)
        cached = self.cache.get("ranked-retrieval", cache_key)
        if cached is not None:
            try:
                records = [LiteratureRecord(**value) for value in cached]
                self.last_stats = {"cached": True, "selected": len(records)}
                return records
            except TypeError:
                pass

        publications = {}
        errors = []
        queries = builder.build(include_compensatory)
        for query in queries:
            try:
                pmids = self.ncbi.search(query)
                for record in self.ncbi.fetch_records(pmids):
                    if record.abstract and record.abstract.strip():
                        publications[record.pmid] = record
            except (RuntimeError, requests.RequestException) as error:
                errors.append(str(error))
                logger.warning("PubMed retrieval failed for %s: %s", gene_symbol, error)
        if len(publications) < 5:
            for record in self.europe_pmc.search(builder.europe_pmc_query(include_compensatory)):
                if record.abstract and record.abstract.strip():
                    publications.setdefault(record.pmid, record)
        records = list(publications.values())
        if not records:
            self.last_stats = {"cached": False, "candidates": 0, "selected": 0, "errors": errors}
            return []

        if os.getenv("KSITES_RAG_SEMANTIC_SCHOLAR", "").lower() in ("1", "true", "yes"):
            scholar = self.semantic_scholar or SemanticScholarClient()
            for pmid, count in scholar.citation_counts([record.pmid for record in records]).items():
                if pmid in publications:
                    publications[pmid].citation_count = count

        query = (
            f"Direct knockout, deletion, loss-of-function, viability and phenotype evidence for "
            f"{gene_symbol} ({', '.join(builder.names)}) in NCBI TaxID {organism_taxid}. "
            "Prefer experiments on the named gene and organism; retain clear ortholog and conflicting evidence. "
            f"Research process context (not required in the paper): {biological_context or 'not supplied'}."
        )
        if self.ranker is None:
            self.ranker = EmbeddingRanker()
        ranked = self.ranker.rank(query, records)
        if self.reranker is not False:
            if self.reranker is None:
                self.reranker = CrossEncoderReranker()
            ranked = self.reranker.rank(query, ranked)
        packed = pack_publications(ranked, budget)
        self.last_stats = {
            "cached": False, "queries": len(queries), "candidates": len(records),
            "selected": len(packed), "errors": errors,
        }
        self.cache.set("ranked-retrieval", cache_key, [asdict(record) for record in packed])
        return packed
