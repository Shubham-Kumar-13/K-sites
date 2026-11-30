import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from k_sites.rag_system.biological_retriever import AbstractCache
from k_sites.rag_system.llm_predictor import LocalLlmPredictor
from k_sites.rag_system.literature_context import PhenotypeSeverity, RiskLevel


PUBLICATION = {
    "pmid": "12345",
    "pmcid": None,
    "title": "Example knockout study",
    "abstract": "Example1 null homozygotes died before birth; heterozygotes were viable.",
    "publication_date": "2024",
    "journal": "Test Journal",
}


class Retriever:
    def __init__(self, publications=None):
        self.publications = PUBLICATION.copy() if publications is None else publications
        self.calls = []

    def retrieve(self, **kwargs):
        self.calls.append(kwargs)
        return [self.publications] if self.publications else []


class OpenAiHandler(BaseHTTPRequestHandler):
    payload = {}
    requests = []
    status_codes = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
        status = type(self).status_codes.pop(0) if type(self).status_codes else 200
        payload = {"error": "model unavailable"} if status != 200 else {
            "choices": [{"message": {"content": json.dumps(type(self).payload)}}]
        }
        response = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


@pytest.fixture
def llm_server():
    OpenAiHandler.requests = []
    OpenAiHandler.status_codes = []
    OpenAiHandler.payload = {
        "severity": "LETHAL",
        "risk_level": "LOW",
        "confidence_score": 0.87,
        "predicted_phenotypes": ["embryonic lethality"],
        "lethality_stage": "Embryonic",
        "compensatory_mechanisms": [],
        "supporting_pmids": ["12345"],
        "paper_evidence": [{
            "pmid": "12345", "direct": True, "gene_match": "same_gene",
            "organism_match": "requested", "intervention": "null_mutation", "outcome": "lethal",
            "evidence_sentence": "Example1 null homozygotes died before birth; heterozygotes were viable.",
            "note": "Direct homozygous null result.",
        }],
        "reasoning": "The null homozygotes died before birth.",
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenAiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1", OpenAiHandler.requests
    server.shutdown()
    thread.join()
    server.server_close()


def test_fast_mode_calls_real_openai_compatible_endpoint(llm_server, monkeypatch):
    base_url, requests = llm_server
    monkeypatch.setenv("KSITES_FAST_MODEL", "test-fast-model")
    retriever = Retriever()
    predictor = LocalLlmPredictor(mode="fast", retriever=retriever, base_url=base_url)

    result = predictor.predict_phenotype(
        "Example1", "10090", aliases=["example protein"], biological_context="DNA repair"
    )

    assert result.severity == PhenotypeSeverity.LETHAL
    assert result.risk_level == RiskLevel.CRITICAL
    assert result.confidence_score == 0.87
    assert result.supporting_evidence[0]["pmid"] == "12345"
    assert result.paper_evidence[0]["quote_verified"] is True
    assert result.model == "test-fast-model"
    assert result.rag_mode == "fast"
    assert requests[0]["path"] == "/v1/chat/completions"
    assert requests[0]["body"]["model"] == "test-fast-model"
    assert requests[0]["body"]["temperature"] == 0.0
    assert requests[0]["body"]["response_format"]["type"] == "json_schema"
    assert "PMID 12345" in requests[0]["body"]["messages"][1]["content"]
    assert "Research process context: DNA repair" in requests[0]["body"]["messages"][1]["content"]
    assert "Authorization" not in requests[0]["headers"]
    assert retriever.calls[0]["organism_taxid"] == "10090"
    assert retriever.calls[0]["biological_context"] == "DNA repair"


def test_in_depth_mode_uses_deep_model(llm_server, monkeypatch):
    base_url, requests = llm_server
    monkeypatch.setenv("KSITES_DEEP_MODEL", "test-deep-model")
    predictor = LocalLlmPredictor(mode="in_depth", retriever=Retriever(), base_url=base_url)

    predictor.predict_phenotype("Example1")

    assert requests[0]["body"]["model"] == "test-deep-model"


def test_uncited_or_fabricated_severity_is_rejected(llm_server):
    base_url, requests = llm_server
    OpenAiHandler.payload["supporting_pmids"] = ["not-retrieved"]
    OpenAiHandler.payload["paper_evidence"] = []
    predictor = LocalLlmPredictor(retriever=Retriever(), base_url=base_url)

    result = predictor.predict_phenotype("Example1")

    assert result.severity == PhenotypeSeverity.UNKNOWN
    assert result.risk_level == RiskLevel.UNKNOWN
    assert result.confidence_score == 0.0
    assert result.supporting_evidence == []
    assert "verified quotation" in result.confidence_reasoning


def test_paraphrased_evidence_is_not_accepted_as_a_quote(llm_server):
    base_url, _ = llm_server
    OpenAiHandler.payload["paper_evidence"][0]["evidence_sentence"] = "The embryos died."
    predictor = LocalLlmPredictor(retriever=Retriever(), base_url=base_url)

    result = predictor.predict_phenotype("Example1")

    assert result.severity == PhenotypeSeverity.UNKNOWN
    assert result.supporting_evidence == []
    assert result.paper_evidence[0]["quote_verified"] is False


def test_low_confidence_is_unknown_but_citations_remain_visible(llm_server):
    base_url, _ = llm_server
    OpenAiHandler.payload["confidence_score"] = 0.4
    predictor = LocalLlmPredictor(retriever=Retriever(), base_url=base_url)

    result = predictor.predict_phenotype("Example1")

    assert result.severity == PhenotypeSeverity.UNKNOWN
    assert result.risk_level == RiskLevel.UNKNOWN
    assert result.confidence_score == 0.0
    assert result.supporting_evidence[0]["pmid"] == "12345"
    assert "below the 0.60 evidence threshold" in result.confidence_reasoning


def test_no_publications_do_not_call_the_model(llm_server):
    base_url, requests = llm_server
    predictor = LocalLlmPredictor(retriever=Retriever(publications=[]), base_url=base_url)

    result = predictor.predict_phenotype("Example1")

    assert result.severity == PhenotypeSeverity.UNKNOWN
    assert requests == []


def test_completed_prediction_is_cached_with_enums_and_metadata(llm_server, tmp_path):
    base_url, requests = llm_server
    retriever = Retriever()
    predictor = LocalLlmPredictor(
        retriever=retriever, base_url=base_url, cache=AbstractCache(tmp_path)
    )

    first = predictor.predict_phenotype("Example1")
    second = predictor.predict_phenotype("Example1")

    assert first.severity == second.severity == PhenotypeSeverity.LETHAL
    assert second.risk_level == RiskLevel.CRITICAL
    assert second.paper_evidence[0]["quote_verified"] is True
    assert len(requests) == 1
    assert len(retriever.calls) == 1


def test_in_depth_failure_degrades_to_fast_model(llm_server, monkeypatch):
    base_url, requests = llm_server
    monkeypatch.setenv("KSITES_DEEP_MODEL", "test-deep-model")
    monkeypatch.setenv("KSITES_FAST_MODEL", "test-fast-model")
    OpenAiHandler.status_codes = [500]
    predictor = LocalLlmPredictor(mode="in_depth", retriever=Retriever(), base_url=base_url)

    result = predictor.predict_phenotype("Example1")

    assert result.severity == PhenotypeSeverity.LETHAL
    assert result.model == "test-fast-model"
    assert result.degraded_from == "test-deep-model"
    assert result.inference_failed is False
    assert "used the fast model instead" in result.degradation_reason
    assert [request["body"]["model"] for request in requests] == ["test-deep-model", "test-fast-model"]


def test_unknown_after_successful_fallback_is_cached(llm_server, tmp_path):
    base_url, requests = llm_server
    OpenAiHandler.status_codes = [500]
    OpenAiHandler.payload["severity"] = "UNKNOWN"
    OpenAiHandler.payload["risk_level"] = "UNKNOWN"
    OpenAiHandler.payload["confidence_score"] = 0.0
    OpenAiHandler.payload["paper_evidence"] = []
    predictor = LocalLlmPredictor(
        mode="in_depth", retriever=Retriever(), base_url=base_url, cache=AbstractCache(tmp_path)
    )

    first = predictor.predict_phenotype("Example1")
    second = predictor.predict_phenotype("Example1")

    assert first.severity == second.severity == PhenotypeSeverity.UNKNOWN
    assert first.inference_failed is False
    assert first.degraded_from is not None
    assert len(requests) == 2


def test_failed_prediction_is_not_cached_and_fast_recovery_clears_error(llm_server, tmp_path):
    base_url, requests = llm_server
    OpenAiHandler.status_codes = [500]
    predictor = LocalLlmPredictor(
        retriever=Retriever(), base_url=base_url, cache=AbstractCache(tmp_path)
    )

    failed = predictor.predict_phenotype("Example1")
    recovered = predictor.predict_phenotype("Example1")
    cached = predictor.predict_phenotype("Example1")

    assert failed.severity == PhenotypeSeverity.UNKNOWN
    assert failed.inference_failed is True
    assert recovered.severity == cached.severity == PhenotypeSeverity.LETHAL
    assert recovered.degradation_reason is None
    assert len(requests) == 2


def test_mode_specific_endpoints_are_portable_config(monkeypatch):
    monkeypatch.setenv("KSITES_FAST_LLM_BASE_URL", "http://fast.internal/v1")
    monkeypatch.setenv("KSITES_DEEP_LLM_BASE_URL", "http://deep.internal/v1")

    predictor = LocalLlmPredictor(mode="in_depth", retriever=Retriever())

    assert predictor.base_url == "http://deep.internal/v1"
    assert predictor.fast_base_url == "http://fast.internal/v1"


def test_invalid_mode_is_rejected():
    with pytest.raises(ValueError, match="RAG mode"):
        LocalLlmPredictor(mode="hosted")
