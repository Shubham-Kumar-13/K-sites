"""Phenotype prediction with an OpenAI-compatible, locally served language model."""

import json
import logging
import os
import re
from typing import Dict, List, Optional

import requests

from k_sites.rag_system.literature_context import (
    LiteratureMiner,
    LiteratureRecord,
    PhenotypePrediction,
    PhenotypeSeverity,
    RiskLevel,
)

logger = logging.getLogger(__name__)

RAG_MODES = ("fast", "in_depth")
DEFAULT_MODELS = {
    "fast": "meta-llama/Meta-Llama-3.1-8B-Instruct",
    "in_depth": "Qwen/Qwen2.5-32B-Instruct",
}
MAX_ABSTRACT_LENGTH = 2500
MAX_TOKENS = 1536

RISK_FOR_SEVERITY = {
    PhenotypeSeverity.LETHAL: RiskLevel.CRITICAL,
    PhenotypeSeverity.SEVERE: RiskLevel.HIGH,
    PhenotypeSeverity.MODERATE: RiskLevel.MEDIUM,
    PhenotypeSeverity.MILD: RiskLevel.LOW,
    PhenotypeSeverity.UNKNOWN: RiskLevel.UNKNOWN,
}


def _unknown_prediction(reason: str, publications: Optional[List[Dict]] = None) -> PhenotypePrediction:
    return PhenotypePrediction(
        severity=PhenotypeSeverity.UNKNOWN,
        risk_level=RiskLevel.UNKNOWN,
        confidence_score=0.0,
        predicted_phenotypes=[],
        supporting_evidence=[],
        lethality_stage=None,
        compensatory_mechanisms=[],
        confidence_reasoning=reason or "No literature-based prediction could be made",
    )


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
    }


def _normalize_prediction(raw: Dict, publications: List[Dict]) -> PhenotypePrediction:
    severity_value = str(raw.get("severity", "UNKNOWN")).upper()
    try:
        severity = PhenotypeSeverity(severity_value)
    except ValueError:
        severity = PhenotypeSeverity.UNKNOWN

    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence_score", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0

    by_pmid = {str(pub.get("pmid")): pub for pub in publications}
    cited_pmids = raw.get("supporting_pmids") or []
    if not isinstance(cited_pmids, list):
        cited_pmids = []
    supporting_evidence = [
        {
            "pmid": pmid,
            "pmcid": by_pmid[pmid].get("pmcid"),
            "title": by_pmid[pmid].get("title"),
            "publication_date": by_pmid[pmid].get("publication_date"),
            "journal": by_pmid[pmid].get("journal"),
            "evidence_quality": "abstract",
        }
        for pmid in dict.fromkeys(str(value) for value in cited_pmids)
        if pmid in by_pmid
    ]

    reasoning = str(raw.get("reasoning") or "").strip()
    if severity != PhenotypeSeverity.UNKNOWN and not supporting_evidence:
        return _unknown_prediction(
            "The model did not cite a retrieved PMID, so its severity call was not accepted",
            publications,
        )
    if severity == PhenotypeSeverity.UNKNOWN:
        confidence = 0.0

    predicted = raw.get("predicted_phenotypes") or []
    mechanisms = raw.get("compensatory_mechanisms") or []
    return PhenotypePrediction(
        severity=severity,
        risk_level=RISK_FOR_SEVERITY[severity],
        confidence_score=confidence,
        predicted_phenotypes=[str(item) for item in predicted] if isinstance(predicted, list) else [],
        supporting_evidence=supporting_evidence,
        lethality_stage=raw.get("lethality_stage") or None,
        compensatory_mechanisms=[str(item) for item in mechanisms] if isinstance(mechanisms, list) else [],
        confidence_reasoning=reasoning or "Phenotype inferred from the cited PubMed abstracts",
    )


def _build_prompt(symbol: str, taxid: str, aliases: List[str], publications: List[Dict]) -> str:
    alias_text = f"Aliases: {', '.join(aliases)}." if aliases else ""
    abstract_list = []
    for pub in publications:
        abstract_list.append(
            f"PMID {pub.get('pmid')}\nTitle: {pub.get('title') or 'Untitled'}\n"
            f"Abstract: {(pub.get('abstract') or '')[:MAX_ABSTRACT_LENGTH]}"
        )

    return f"""Assess the likely phenotype of knocking out {symbol} in NCBI TaxID {taxid}. {alias_text}

Use only the supplied abstracts. Focus on loss of {symbol} itself through knockout, deletion, null mutation, or inactivation. Distinguish knockdown from knockout and the requested organism from ortholog evidence. Exclude drug inhibition, overexpression, synthetic lethality involving another gene, and passing mentions. Do not treat "not lethal", "non-lethal", or "viable" as lethality.

Return exactly one JSON object:
{{
  "severity": "LETHAL" | "SEVERE" | "MODERATE" | "MILD" | "UNKNOWN",
  "confidence_score": 0.0,
  "predicted_phenotypes": ["short phenotype term"],
  "lethality_stage": "Embryonic" | "Perinatal" | "Postnatal" | "Larval" | "Neonatal" | null,
  "compensatory_mechanisms": ["term"],
  "supporting_pmids": ["PMID that directly supports the call"],
  "reasoning": "brief explanation of the direct and conflicting evidence"
}}

Severity: LETHAL = death or non-viability; SEVERE = major viable developmental/physiological defects; MODERATE = partial defects or reduced fitness; MILD = subtle or no observed phenotype; UNKNOWN = no direct, clear knockout evidence. Use UNKNOWN rather than guessing. Confidence must reflect directness, agreement, organism match, and knockout versus knockdown.

Abstracts:
{chr(10).join(abstract_list)}"""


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
    ):
        if mode not in RAG_MODES:
            raise ValueError(f"RAG mode must be one of {', '.join(RAG_MODES)}")
        self.mode = mode
        self.model = model or os.getenv(
            "KSITES_FAST_MODEL" if mode == "fast" else "KSITES_DEEP_MODEL",
            DEFAULT_MODELS[mode],
        )
        self.base_url = (
            base_url or os.getenv("KSITES_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
        ).rstrip("/")
        self.timeout = timeout or float(os.getenv("KSITES_LLM_TIMEOUT", "300"))
        self.session = session or requests
        self.retriever = retriever
        self.literature_miner = LiteratureMiner() if retriever is None else None

    def _retrieve(self, gene_symbol: str, organism_taxid: str, include_compensatory: bool,
                  aliases: List[str]) -> List[Dict]:
        if self.retriever is not None:
            records = self.retriever.retrieve(
                gene_symbol=gene_symbol,
                organism_taxid=organism_taxid,
                include_compensatory=include_compensatory,
                aliases=aliases,
            )
            return [_publication_dict(record) if isinstance(record, LiteratureRecord) else dict(record)
                    for record in records]

        search_types = ["knockout", "phenotype", "viability", "mouse_knockout"]
        if include_compensatory:
            search_types.append("compensatory")
        publications = {}
        for search_type in search_types:
            try:
                for publication in self.literature_miner.search_pubmed(gene_symbol, search_type, retmax=20):
                    publications[publication.pmid] = _publication_dict(publication)
            except Exception as error:
                logger.warning("PubMed search failed for %s (%s): %s", gene_symbol, search_type, error)
        return list(publications.values())

    def _call_llm(self, prompt: str) -> Dict:
        headers = {"Content-Type": "application/json"}
        api_key = os.getenv("KSITES_LLM_API_KEY", "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        response = self.session.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": "You are a careful biomedical evidence analyst. Return only valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
                "max_tokens": MAX_TOKENS,
                "response_format": {"type": "json_object"},
            },
            timeout=self.timeout,
        )
        if not response.ok:
            raise RuntimeError(f"Local LLM returned HTTP {response.status_code}: {response.text[:200]}")
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        if not content or not content.strip():
            raise ValueError("Local LLM response had no content")
        return _extract_json_object(content)

    def predict_phenotype(
        self,
        gene_symbol: str,
        organism_taxid: str = "9606",
        include_compensatory: bool = True,
        aliases: Optional[List[str]] = None,
    ) -> PhenotypePrediction:
        publications = self._retrieve(
            gene_symbol, organism_taxid, include_compensatory, aliases or []
        )
        if not publications:
            return _unknown_prediction(f"No PubMed papers with usable abstracts were found for {gene_symbol}")
        prompt = _build_prompt(gene_symbol, organism_taxid, aliases or [], publications)
        raw = self._call_llm(prompt)
        return _normalize_prediction(raw, publications)
