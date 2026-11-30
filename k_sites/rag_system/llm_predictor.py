"""Phenotype prediction with an OpenAI-compatible, locally served language model."""

import json
import logging
import os
import re
from typing import Dict, List, Optional

import requests

from k_sites.rag_system.biological_retriever import AbstractCache, BiologicalRetriever
from k_sites.rag_system.literature_context import (
    LiteratureRecord,
    PhenotypePrediction,
    PhenotypeSeverity,
    RiskLevel,
)

logger = logging.getLogger(__name__)

RAG_MODES = ("fast", "in_depth")
DEFAULT_MODELS = {
    "fast": "hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4",
    "in_depth": "Qwen/Qwen2.5-32B-Instruct-AWQ",
}
RISK_FOR_SEVERITY = {
    PhenotypeSeverity.LETHAL: RiskLevel.CRITICAL,
    PhenotypeSeverity.SEVERE: RiskLevel.HIGH,
    PhenotypeSeverity.MODERATE: RiskLevel.MEDIUM,
    PhenotypeSeverity.MILD: RiskLevel.LOW,
    PhenotypeSeverity.UNKNOWN: RiskLevel.UNKNOWN,
}
DIRECT_INTERVENTIONS = {"knockout", "deletion", "null_mutation", "loss_of_function"}
SEVERITY_OUTCOMES = {
    PhenotypeSeverity.LETHAL: {"lethal"},
    PhenotypeSeverity.SEVERE: {"severe"},
    PhenotypeSeverity.MODERATE: {"moderate"},
    PhenotypeSeverity.MILD: {"mild", "no_effect"},
}

RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "severity": {"type": "string", "enum": ["LETHAL", "SEVERE", "MODERATE", "MILD", "UNKNOWN"]},
        "risk_level": {"type": "string", "enum": ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]},
        "confidence_score": {"type": "number", "minimum": 0, "maximum": 1},
        "predicted_phenotypes": {"type": "array", "items": {"type": "string"}},
        "lethality_stage": {
            "type": ["string", "null"],
            "enum": ["Embryonic", "Perinatal", "Postnatal", "Larval", "Neonatal", None],
        },
        "compensatory_mechanisms": {"type": "array", "items": {"type": "string"}},
        "supporting_pmids": {"type": "array", "items": {"type": "string"}},
        "paper_evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "pmid": {"type": "string"},
                    "direct": {"type": "boolean"},
                    "gene_match": {"type": "string", "enum": ["same_gene", "alias", "ortholog", "unclear"]},
                    "organism_match": {"type": "string", "enum": ["requested", "ortholog", "other", "not_reported"]},
                    "intervention": {
                        "type": "string",
                        "enum": ["knockout", "deletion", "null_mutation", "loss_of_function", "knockdown", "mutation", "drug", "other", "none"],
                    },
                    "outcome": {"type": "string", "enum": ["lethal", "severe", "moderate", "mild", "no_effect", "unclear"]},
                    "evidence_sentence": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["pmid", "direct", "gene_match", "organism_match", "intervention", "outcome", "evidence_sentence", "note"],
            },
        },
        "reasoning": {"type": "string"},
    },
    "required": [
        "severity", "risk_level", "confidence_score", "predicted_phenotypes", "lethality_stage",
        "compensatory_mechanisms", "supporting_pmids", "paper_evidence", "reasoning",
    ],
}


def _unknown_prediction(reason: str, paper_evidence=None, supporting_evidence=None) -> PhenotypePrediction:
    return PhenotypePrediction(
        severity=PhenotypeSeverity.UNKNOWN,
        risk_level=RiskLevel.UNKNOWN,
        confidence_score=0.0,
        predicted_phenotypes=[],
        supporting_evidence=supporting_evidence or [],
        lethality_stage=None,
        compensatory_mechanisms=[],
        confidence_reasoning=reason or "No literature-based prediction could be made",
        paper_evidence=paper_evidence or [],
    )


def _prediction_to_cache(prediction: PhenotypePrediction) -> Dict:
    return {
        "severity": prediction.severity.value,
        "risk_level": prediction.risk_level.value,
        "confidence_score": prediction.confidence_score,
        "predicted_phenotypes": prediction.predicted_phenotypes,
        "supporting_evidence": prediction.supporting_evidence,
        "lethality_stage": prediction.lethality_stage,
        "compensatory_mechanisms": prediction.compensatory_mechanisms,
        "confidence_reasoning": prediction.confidence_reasoning,
        "paper_evidence": prediction.paper_evidence,
        "model": prediction.model,
        "rag_mode": prediction.rag_mode,
        "retrieval_stats": prediction.retrieval_stats,
        "degraded_from": prediction.degraded_from,
        "degradation_reason": prediction.degradation_reason,
        "inference_failed": prediction.inference_failed,
    }


def _prediction_from_cache(payload: Dict) -> PhenotypePrediction:
    values = dict(payload)
    values.setdefault("inference_failed", False)
    values["severity"] = PhenotypeSeverity(values["severity"])
    values["risk_level"] = RiskLevel(values["risk_level"])
    return PhenotypePrediction(**values)


def _extract_json_object(text: str) -> Dict:
    match = re.search(r"\{[\s\S]*\}", text or "")
    if not match:
        raise ValueError("The language model response did not contain a JSON object")
    return json.loads(match.group(0))


def _publication_dict(publication: LiteratureRecord) -> Dict:
    return {
        "pmid": publication.pmid,
        "pmcid": publication.pmcid,
        "title": publication.title,
        "abstract": publication.abstract,
        "publication_date": publication.publication_date,
        "journal": publication.journal,
        "citation_count": publication.citation_count,
    }


def _normalized_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _paper_rows(raw, publications: List[Dict]) -> List[Dict]:
    by_pmid = {str(pub.get("pmid")): pub for pub in publications}
    rows = []
    for raw_row in raw if isinstance(raw, list) else []:
        if not isinstance(raw_row, dict):
            continue
        pmid = str(raw_row.get("pmid") or "")
        if pmid not in by_pmid:
            continue
        sentence = _normalized_text(raw_row.get("evidence_sentence"))
        abstract = _normalized_text(by_pmid[pmid].get("abstract"))
        verified_quote = bool(sentence) and sentence.casefold() in abstract.casefold()
        rows.append({
            "pmid": pmid,
            "direct": raw_row.get("direct") is True,
            "gene_match": raw_row.get("gene_match") if raw_row.get("gene_match") in {"same_gene", "alias", "ortholog", "unclear"} else "unclear",
            "organism_match": raw_row.get("organism_match") if raw_row.get("organism_match") in {"requested", "ortholog", "other", "not_reported"} else "not_reported",
            "intervention": raw_row.get("intervention") if raw_row.get("intervention") in DIRECT_INTERVENTIONS | {"knockdown", "mutation", "drug", "other", "none"} else "other",
            "outcome": raw_row.get("outcome") if raw_row.get("outcome") in {"lethal", "severe", "moderate", "mild", "no_effect", "unclear"} else "unclear",
            "evidence_sentence": sentence if verified_quote else "",
            "note": _normalized_text(raw_row.get("note"))[:500],
            "quote_verified": verified_quote,
        })
    return rows


def _supporting_evidence(rows: List[Dict], publications: List[Dict]) -> List[Dict]:
    by_pmid = {str(pub.get("pmid")): pub for pub in publications}
    evidence = []
    for row in rows:
        publication = by_pmid[row["pmid"]]
        evidence.append({
            "pmid": row["pmid"],
            "pmcid": publication.get("pmcid"),
            "title": publication.get("title"),
            "publication_date": publication.get("publication_date"),
            "journal": publication.get("journal"),
            "citation_count": publication.get("citation_count"),
            "evidence_quality": "abstract",
            "direct": row["direct"],
            "gene_match": row["gene_match"],
            "organism_match": row["organism_match"],
            "intervention": row["intervention"],
            "outcome": row["outcome"],
            "evidence_sentence": row["evidence_sentence"],
        })
    return evidence


def _normalize_prediction(raw: Dict, publications: List[Dict], confidence_threshold: float = 0.60) -> PhenotypePrediction:
    try:
        severity = PhenotypeSeverity(str(raw.get("severity", "UNKNOWN")).upper())
    except ValueError:
        severity = PhenotypeSeverity.UNKNOWN
    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence_score", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0

    paper_rows = _paper_rows(raw.get("paper_evidence"), publications)
    direct_rows = [
        row for row in paper_rows
        if row["direct"] and row["quote_verified"]
        and row["gene_match"] in {"same_gene", "alias", "ortholog"}
        and row["intervention"] in DIRECT_INTERVENTIONS
    ]
    matching_rows = [row for row in direct_rows if row["outcome"] in SEVERITY_OUTCOMES.get(severity, set())]
    supporting = _supporting_evidence(matching_rows, publications)
    reasoning = _normalized_text(raw.get("reasoning"))

    if severity != PhenotypeSeverity.UNKNOWN and not matching_rows:
        return _unknown_prediction(
            "The severity call lacked a direct, verified quotation from a retrieved PMID and was not accepted",
            paper_rows,
        )
    if severity == PhenotypeSeverity.UNKNOWN:
        return _unknown_prediction(reasoning or "The abstracts did not support a clear knockout call", paper_rows)

    if not any(row["organism_match"] == "requested" for row in matching_rows):
        confidence = min(confidence, 0.69)
    if any(row["organism_match"] == "other" for row in matching_rows):
        confidence = min(confidence, 0.59)
    if len({row["outcome"] for row in direct_rows if row["outcome"] != "unclear"}) > 1:
        confidence = min(confidence, 0.65)
    confidence = min(confidence, 0.95 if len(matching_rows) > 1 else 0.90)
    if confidence < confidence_threshold:
        return _unknown_prediction(
            f"Prediction confidence {confidence:.2f} was below the {confidence_threshold:.2f} evidence threshold. {reasoning}",
            paper_rows,
            supporting,
        )

    predicted = raw.get("predicted_phenotypes") or []
    mechanisms = raw.get("compensatory_mechanisms") or []
    return PhenotypePrediction(
        severity=severity,
        risk_level=RISK_FOR_SEVERITY[severity],
        confidence_score=confidence,
        predicted_phenotypes=[str(item) for item in predicted] if isinstance(predicted, list) else [],
        supporting_evidence=supporting,
        lethality_stage=raw.get("lethality_stage") if severity == PhenotypeSeverity.LETHAL else None,
        compensatory_mechanisms=[str(item) for item in mechanisms] if isinstance(mechanisms, list) else [],
        confidence_reasoning=reasoning or "Phenotype inferred from verified quotations in the cited PubMed abstracts",
        paper_evidence=paper_rows,
    )


def _build_prompt(symbol: str, taxid: str, aliases: List[str], publications: List[Dict],
                  biological_context: Optional[str] = None, variant: str = "evidence") -> str:
    if variant not in {"evidence", "concise"}:
        raise ValueError("Prompt variant must be evidence or concise")
    alias_text = f"Aliases: {', '.join(aliases)}." if aliases else ""
    context_text = f"Research process context: {biological_context}. Use this only to interpret relevance, never as phenotype evidence." if biological_context else ""
    examples = """Two miniature examples:
- Abstract PMID 1: "GeneX null homozygotes died at E9.5." A LETHAL row has direct=true, gene_match=same_gene, organism_match=requested, intervention=null_mutation, outcome=lethal, and evidence_sentence exactly "GeneX null homozygotes died at E9.5."
- Abstract PMID 2: "GeneX knockout mice were viable and healthy." The correct outcome is no_effect and severity MILD, not LETHAL; copy the sentence exactly as the evidence_sentence.
""" if variant == "evidence" else ""
    abstract_list = [
        f"PMID {pub.get('pmid')}\nTitle: {pub.get('title') or 'Untitled'}\nAbstract: {pub.get('abstract') or ''}"
        for pub in publications
    ]
    schema = json.dumps(RESPONSE_SCHEMA["properties"], indent=2)
    return f"""Assess the likely phenotype of knocking out {symbol} in NCBI TaxID {taxid}. {alias_text}
{context_text}

Use only the supplied abstracts. Distinguish the named gene from other genes, knockout from knockdown or mutation, and the requested organism from orthologs. Exclude drug inhibition, overexpression, synthetic lethality, and passing mentions. Never convert "not lethal", "non-lethal", or "viable" into lethality.

First inspect each relevant paper. Then return exactly one JSON object conforming to this property schema (all properties are required):
{schema}

In paper_evidence include only papers that support or conflict with the verdict. evidence_sentence must be one exact consecutive sentence copied from that paper's abstract, with no paraphrasing. direct=true only for loss of the requested gene or its named ortholog. supporting_pmids must match the direct rows used for the verdict. Include conflicting rows too.

Severity: LETHAL = death/non-viability; SEVERE = major viable defects; MODERATE = partial defects/reduced fitness; MILD = subtle or no observed phenotype; UNKNOWN = no direct clear evidence. Match risk_level deterministically: LETHAL→CRITICAL, SEVERE→HIGH, MODERATE→MEDIUM, MILD→LOW, UNKNOWN→UNKNOWN. Use UNKNOWN rather than guessing.

{examples}
Abstracts:
{(chr(10) * 2).join(abstract_list)}"""


class LocalLlmPredictor:
    """Retrieve publications and reason over them with a server-side open model."""

    def __init__(
        self,
        mode: str = "fast",
        retriever=None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        session=None,
        cache=None,
        prompt_variant: Optional[str] = None,
    ):
        if mode not in RAG_MODES:
            raise ValueError(f"RAG mode must be one of {', '.join(RAG_MODES)}")
        self.mode = mode
        self.prompt_variant = prompt_variant or os.getenv("KSITES_RAG_PROMPT_VARIANT", "evidence")
        if self.prompt_variant not in {"evidence", "concise"}:
            raise ValueError("Prompt variant must be evidence or concise")
        self.model = model or os.getenv(
            "KSITES_FAST_MODEL" if mode == "fast" else "KSITES_DEEP_MODEL",
            DEFAULT_MODELS[mode],
        )
        shared_url = os.getenv("KSITES_LLM_BASE_URL")
        self.fast_base_url = (
            base_url or os.getenv("KSITES_FAST_LLM_BASE_URL") or shared_url or "http://127.0.0.1:8000/v1"
        ).rstrip("/")
        deep_base_url = (
            base_url or os.getenv("KSITES_DEEP_LLM_BASE_URL") or shared_url or "http://127.0.0.1:8001/v1"
        ).rstrip("/")
        self.base_url = self.fast_base_url if mode == "fast" else deep_base_url
        self.timeout = timeout or float(os.getenv("KSITES_LLM_TIMEOUT", "300"))
        self.max_tokens = int(os.getenv("KSITES_LLM_MAX_TOKENS", "3072"))
        self.confidence_threshold = float(os.getenv("KSITES_RAG_CONFIDENCE_THRESHOLD", "0.60"))
        self.session = session or requests
        self.retriever = retriever or BiologicalRetriever()
        if cache is not None:
            self.cache = cache
        elif retriever is not None:
            self.cache = getattr(retriever, "cache", None)
        else:
            self.cache = self.retriever.cache
        self.cache_ttl = int(os.getenv("KSITES_RAG_PREDICTION_CACHE_TTL", "86400"))
        self.context_token_budget = int(os.getenv(
            "KSITES_RAG_CONTEXT_TOKENS", "24000" if mode == "fast" else "26000"
        ))
        self.active_model = self.model
        self.degraded_from = None
        self.degradation_reason = None
        self.inference_failed = False

    def _retrieve(self, gene_symbol: str, organism_taxid: str, include_compensatory: bool,
                  aliases: List[str], biological_context: Optional[str]) -> List[Dict]:
        parameters = {
            "gene_symbol": gene_symbol,
            "organism_taxid": organism_taxid,
            "include_compensatory": include_compensatory,
            "aliases": aliases,
            "context_token_budget": self.context_token_budget,
        }
        try:
            records = self.retriever.retrieve(**parameters, biological_context=biological_context)
        except TypeError as error:
            if "biological_context" not in str(error):
                raise
            records = self.retriever.retrieve(**parameters)
        return [_publication_dict(record) if isinstance(record, LiteratureRecord) else dict(record)
                for record in records]

    def _post(self, body: Dict):
        headers = {"Content-Type": "application/json"}
        api_key = os.getenv("KSITES_LLM_API_KEY", "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return self.session.post(
            f"{self.base_url}/chat/completions", headers=headers, json=body, timeout=self.timeout
        )

    def _call_llm(self, prompt: str) -> Dict:
        body = {
            "model": self.active_model,
            "messages": [
                {"role": "system", "content": "You are a careful biomedical evidence analyst. Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "knockout_phenotype", "strict": True, "schema": RESPONSE_SCHEMA},
            },
        }
        response = self._post(body)
        if response.status_code == 400:
            logger.info("LLM server rejected JSON-schema mode; retrying with JSON-object mode")
            body["response_format"] = {"type": "json_object"}
            response = self._post(body)
        if not response.ok:
            raise RuntimeError(f"Local LLM returned HTTP {response.status_code}: {response.text[:200]}")
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        if not content or not content.strip():
            raise ValueError("Local LLM response had no content")
        return _extract_json_object(content)

    def _with_metadata(self, prediction: PhenotypePrediction) -> PhenotypePrediction:
        prediction.model = self.active_model
        prediction.rag_mode = self.mode
        prediction.retrieval_stats = dict(getattr(self.retriever, "last_stats", {}) or {})
        prediction.degraded_from = self.degraded_from
        prediction.degradation_reason = self.degradation_reason
        prediction.inference_failed = self.inference_failed
        return prediction

    def _cache_key(self, gene_symbol: str, organism_taxid: str, include_compensatory: bool,
                   aliases: List[str], biological_context: Optional[str]) -> str:
        return json.dumps({
            "version": 3,
            "gene": gene_symbol.casefold(),
            "taxid": str(organism_taxid),
            "compensatory": include_compensatory,
            "aliases": sorted(set(aliases), key=str.casefold),
            "biological_context": biological_context or "",
            "model": self.active_model,
            "mode": self.mode,
            "prompt_variant": self.prompt_variant,
            "confidence_threshold": self.confidence_threshold,
            "context_budget": self.context_token_budget,
            "query_encoder": os.getenv("KSITES_RAG_QUERY_ENCODER", "ncbi/MedCPT-Query-Encoder"),
            "reranker": os.getenv("KSITES_RAG_RERANKER", "ncbi/MedCPT-Cross-Encoder"),
        }, sort_keys=True)

    def _reason_from_publications(self, gene_symbol: str, organism_taxid: str, aliases: List[str],
                                  publications: List[Dict], biological_context: Optional[str]) -> PhenotypePrediction:
        prompt = _build_prompt(
            gene_symbol, organism_taxid, aliases, publications, biological_context, self.prompt_variant
        )
        try:
            raw = self._call_llm(prompt)
        except Exception as error:
            if self.mode != "in_depth" or self.active_model != self.model:
                self.degraded_from = self.degraded_from or self.model
                self.degradation_reason = f"Model inference failed: {error}"
                self.inference_failed = True
                return self._with_metadata(_unknown_prediction(self.degradation_reason))
            self.degraded_from = self.model
            self.degradation_reason = f"In-depth model failed ({error}); used the fast model instead"
            self.active_model = os.getenv("KSITES_FAST_MODEL", DEFAULT_MODELS["fast"])
            self.base_url = self.fast_base_url
            logger.warning("%s; retrying %s with %s", self.degradation_reason, gene_symbol, self.active_model)
            try:
                raw = self._call_llm(prompt)
            except Exception as fallback_error:
                self.degradation_reason += f"; fast model also failed ({fallback_error})"
                self.inference_failed = True
                return self._with_metadata(_unknown_prediction(self.degradation_reason))
        self.inference_failed = False
        if self.mode == "fast" and self.active_model == self.model:
            self.degraded_from = None
            self.degradation_reason = None
        elif self.degradation_reason:
            self.degradation_reason = self.degradation_reason.split("; fast model also failed")[0]
        return self._with_metadata(_normalize_prediction(raw, publications, self.confidence_threshold))

    def predict_phenotype(
        self,
        gene_symbol: str,
        organism_taxid: str = "9606",
        include_compensatory: bool = True,
        aliases: Optional[List[str]] = None,
        biological_context: Optional[str] = None,
    ) -> PhenotypePrediction:
        self.inference_failed = False
        if self.mode == "fast":
            self.degraded_from = None
            self.degradation_reason = None
        cache_key = self._cache_key(
            gene_symbol, organism_taxid, include_compensatory, aliases or [], biological_context
        )
        if self.cache:
            cached = self.cache.get("phenotype-prediction", cache_key, ttl_seconds=self.cache_ttl)
            if cached:
                try:
                    return _prediction_from_cache(cached)
                except (KeyError, TypeError, ValueError):
                    logger.info("Ignoring an invalid cached prediction for %s", gene_symbol)
        publications = self._retrieve(
            gene_symbol, organism_taxid, include_compensatory, aliases or [], biological_context
        )
        if not publications:
            prediction = self._with_metadata(
                _unknown_prediction(f"No PubMed papers with usable abstracts were found for {gene_symbol}")
            )
        else:
            prediction = self._reason_from_publications(
                gene_symbol, organism_taxid, aliases or [], publications, biological_context
            )
        if self.cache and not prediction.inference_failed:
            cache_key = self._cache_key(
                gene_symbol, organism_taxid, include_compensatory, aliases or [], biological_context
            )
            self.cache.set("phenotype-prediction", cache_key, _prediction_to_cache(prediction))
        return prediction
