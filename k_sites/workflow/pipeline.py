"""
K-Sites Pipeline Module

This module orchestrates the complete K-Sites workflow by integrating all components:
- Organism resolution
- GO term to gene mapping
- Pleiotropy scoring
- Safety recommendation for gene knockout
"""

import collections
import logging
from typing import Callable, Dict, List, Any, Optional
from datetime import datetime
import traceback

# Set up logging
logger = logging.getLogger(__name__)


class JobCancelled(Exception):
    """Raised when the user requests cancellation of a running job."""


# Genes are listed safest first, then by knockout-evidence reliability and composite score.
SAFETY_TIER = {"SAFE": 0, "CAUTION": 1, "MODERATE_CONCERN": 2, "HIGH_CONCERN": 3, "AVOID": 4}
EVIDENCE_TIER = {"measured": 0, "essentiality": 1, "ortholog": 2, "distant": 2,
                 "estimate": 3, "predicted": 4, "none": 4}


def gene_ranking_key(gene):
    recommendation = gene["safety_recommendation"]
    return (SAFETY_TIER.get(recommendation["safety_level"], len(SAFETY_TIER)),
            EVIDENCE_TIER.get(recommendation["evidence_basis"], len(EVIDENCE_TIER)),
            -(gene.get("composite_score") or 0))


def run_k_sites_pipeline(
    go_term: str,
    organism: str,
    max_pleiotropy: int = 3,
    evidence_filter: str = "experimental",
    species_validation: List[str] = None,
    predict_phenotypes: bool = False,
    databases: List[str] = None,
    max_annotations: int = 2000,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
    knockout_context: str = "auto",
    evidence_provider: Any = None,
    use_measured_evidence: bool = True,
    rag_mode: Optional[str] = None,
    go_term_name: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    Execute the complete K-Sites pipeline.
    
    Args:
        go_term: GO term identifier (e.g., "GO:0006281")
        organism: Organism identifier (TaxID or scientific name)
        max_pleiotropy: Pleiotropy cutoff on the 0-10 score; genes scoring above it are excluded
            (0 keeps only the most specific genes, 10 keeps everything; default: 3)
        evidence_filter: Type of evidence to include ("experimental", "computational", "all")
        species_validation: List of species taxids for cross-species validation
        predict_phenotypes: Whether to predict knockout phenotypes using RAG (default: False)
        databases: List of databases to query (e.g., ['quickgo', 'uniprot', 'mygene'])
        max_annotations: Safety limit on the GO annotations read for the GO term (default: 2000).
            If the limit stops the read early, ``warnings`` says how much was read.
        progress_callback: Optional ``callback(stage, done, total)`` for long runs; stages are
            'Reading GO annotations', 'Scoring genes' and 'Assessing genes'
        knockout_context: What is being knocked out: "cells" (cultured cells), "organism" (whole animal, plant or
            yeast) or "auto" (cells for human, organism otherwise). It decides which measurement the verdict follows.
        evidence_provider: Source of the measured knockout data (``k_sites.knockout_evidence.EvidenceProvider``);
            by default the files named by KSITES_EVIDENCE_DIR / KSITES_EVIDENCE_URL.
        use_measured_evidence: Set False to ignore measured knockout data and rely on annotations and predictions.
        rag_mode: "fast" or "in_depth" selects the server-side open language model. RAG runs for every
            eligible gene without a measured knockout result or estimate. The legacy predict_phenotypes flag
            selects fast mode when rag_mode is omitted.

    Returns:
        Dictionary with pipeline results:
        {
            "metadata": {
                "go_term": "...",
                "organism": "...",
                "timestamp": "...",
                "max_pleiotropy": 3,
                "evidence_filter": "experimental",
                "species_validation": [...],
                "predict_phenotypes": false,
                "databases": [...]
            },
            "genes": [
                {
                    "symbol": "BRCA1",
                    "pleiotropy_score": 2,
                    "specificity_score": 8.0,
                    "evidence_quality": 0.9,
                    "conservation_score": 0.8,
                    "composite_score": 8.5,
                    "cross_species_validation": {...},
                    "phenotype_prediction": {...},  # Present if predict_phenotypes=True
                    "safety_recommendation": {...}
                }
            ],
            "insufficient_data_genes": [
                {"symbol": "...", "lookup_failed": true, "reasons": ["..."]}
            ],
            "warnings": ["Only 39% of annotations were read (2,000 of 5,120). ..."],
            "statistics": {
                "total_genes_screened": 45,
                "genes_passed_filter": 12,
                "avg_pleiotropy": 1.8,
                "most_specific_gene": {...},
                "least_specific_gene": {...}
            }
        }
    """
    logger.info(f"Starting K-Sites pipeline for GO term {go_term} in organism {organism}")
    
    start_time = datetime.now()
    
    # Set default species for validation if not provided
    if species_validation is None:
        # Common model organisms for validation
        species_validation = ["9606", "10090", "10116", "7227", "6239"]  # human, mouse, rat, fly, worm
    
    try:
        # Step 1: Resolve organism
        logger.info("Step 1: Resolving organism...")
        from k_sites.data_retrieval.organism_resolver import resolve_organism
        organism_info = resolve_organism(organism)
        taxid = organism_info["taxid"]
        logger.info(f"Resolved organism: {organism_info['scientific_name']} (TaxID: {taxid})")

        from k_sites.knockout_evidence import (
            EvidenceUnavailable, assess_gene, default_provider, evidence_disabled, resolve_context)
        provider = None
        if use_measured_evidence:
            provider = evidence_provider if evidence_provider is not None else default_provider()
        context = resolve_context(taxid, knockout_context)
        # Measured evidence was asked for (and not switched off): without it no gene is rated better than CAUTION
        evidence_expected = use_measured_evidence and not (provider is None and evidence_disabled())
        organism_covered = False
        if provider is not None:
            try:
                organism_covered = provider.organism(taxid) is not None
            except EvidenceUnavailable as error:
                # the analysis still runs, and says that its verdicts are not backed by measurements
                logger.warning(f"Measured knockout data for this organism could not be loaded: {error}")
                provider = None
        
        # Helper to abort as soon as the user hits Cancel
        def _check_cancelled():
            if is_cancelled and is_cancelled():
                raise JobCancelled("Job cancelled by user")

        def _progress(stage, done, total):
            _check_cancelled()
            if progress_callback:
                progress_callback(stage, done, total)

        # Step 2: Map GO term to genes with evidence filtering
        logger.info(f"Step 2: Mapping GO term to genes with {evidence_filter} evidence...")
        from k_sites.data_retrieval.go_gene_mapper import get_genes_for_go_term_with_coverage
        genes, annotation_coverage = get_genes_for_go_term_with_coverage(
            go_term, taxid, evidence_filter,
            max_annotations=max_annotations,
            progress_callback=_progress
        )
        warnings = []
        if annotation_coverage.get("message"):
            warnings.append(annotation_coverage["message"])
        if annotation_coverage.get("unnamed_records"):
            warnings.append(
                f"{annotation_coverage['unnamed_records']} protein records without a gene name (unreviewed UniProt entries "
                "such as A8K1L8) were left out; they are not genes and cannot be scored.")
        if evidence_expected and provider is None:
            warnings.append(
                "Measured knockout data could not be loaded, so every verdict rests on annotations and predictions "
                "alone and none is rated better than CAUTION.")
        elif provider is not None and not organism_covered:
            warnings.append(
                f"K-Sites has no measured knockout data for {organism_info['scientific_name']}, so every verdict rests on "
                "annotations and predictions alone and none is rated better than CAUTION.")
        logger.info(f"Found {len(genes)} genes associated with GO term {go_term} with {evidence_filter} evidence")

        # What the evidence files know about each gene without searching a database: in how many model species it has
        # an ortholog (conservation) and how many PubMed articles are linked to it (literature)
        facts_lookup = None
        if provider is not None:
            def facts_lookup(symbol, _provider=provider, _taxid=taxid, _context=context):
                known = assess_gene(_provider, _taxid, symbol, _context)
                return {"conservation": known["conservation"]["score"] if known["conservation"] else None,
                        "literature_count": known["literature"]["count"] if known["literature"] else None}

        _check_cancelled()

        # Step 3: Rank genes by specificity using multi-database integration
        logger.info("Step 3: Ranking genes by specificity (multi-database query)...")
        from k_sites.gene_analysis.pleiotropy_scorer import rank_genes_by_specificity
        ranked_genes = rank_genes_by_specificity(
            genes,
            taxid,
            target_go_term=go_term,
            evidence_filter=evidence_filter,
            include_literature=True,  # Real PubMed queries
            include_cross_species=species_validation is not None,
            max_pleiotropy_threshold=max_pleiotropy,
            progress_callback=_progress,
            facts_lookup=facts_lookup,
            databases=databases
        )
        logger.info(f"Ranked {len(ranked_genes)} genes by specificity")
        
        # Genes whose data could not be retrieved are reported separately; they are never
        # treated as "specific" just because nothing came back.
        scored_genes = [g for g in ranked_genes if g.get("data_status", "ok") == "ok"]
        insufficient_genes = [g for g in ranked_genes if g.get("data_status", "ok") != "ok"]
        if insufficient_genes:
            logger.warning(
                f"{len(insufficient_genes)} of {len(ranked_genes)} genes have insufficient data and are not scored"
            )

        # Step 4: Process each gene
        processed_genes = []
        logger.info(f"Step 4: Processing {len(scored_genes)} scored genes...")

        # The phenotype predictor (a language model) is only loaded when a gene has no measured knockout data
        phenotype_predictor = None
        predictions_skipped = 0
        predictions_run = 0
        predictions_failed = 0
        predictions_degraded = 0
        excluded_genes = []
        rag_mode = rag_mode or ("fast" if predict_phenotypes else "off")
        if rag_mode not in ("off", "fast", "in_depth"):
            raise ValueError("rag_mode must be off, fast or in_depth")
        predict_phenotypes = rag_mode != "off"

        def get_phenotype_predictor():
            nonlocal phenotype_predictor
            if phenotype_predictor is None and predict_phenotypes:
                from k_sites.rag_system.llm_predictor import LocalLlmPredictor
                phenotype_predictor = LocalLlmPredictor(mode=rag_mode)
                logger.info("Initialized %s open-LLM phenotype predictor", rag_mode)
            return phenotype_predictor

        evidence_cache = {}
        prediction_total = 0
        if predict_phenotypes:
            for gene_info in scored_genes:
                if gene_info["pleiotropy_score"] > max_pleiotropy:
                    continue
                symbol = gene_info.get("symbol", "unknown")
                try:
                    evidence = assess_gene(provider, taxid, symbol, context) if (provider is not None or evidence_expected) else None
                    evidence_cache[id(gene_info)] = evidence
                    if not (evidence and (evidence["has_measured"] or evidence.get("estimate"))):
                        prediction_total += 1
                except Exception:
                    logger.debug("Could not pre-check measured evidence for %s", symbol, exc_info=True)

        for i, gene_info in enumerate(scored_genes):
            _check_cancelled()
            gene_symbol = gene_info.get("symbol", "unknown")
            logger.info(f"Processing gene {i+1}/{len(scored_genes)}: {gene_symbol}")
            _progress("Assessing genes", i, len(scored_genes))
            
            try:
                # a. Pleiotropy score from the ranking step (computed once, from the same data)
                pleiotropy_score = gene_info["pleiotropy_score"]

                # b. Skip if score exceeds threshold (before any further lookups); the gene stays on the
                # "not shown" list with the measured knockout result, so nothing disappears silently
                evidence = evidence_cache.get(id(gene_info))
                if evidence is None:
                    evidence = assess_gene(provider, taxid, gene_symbol, context) if (provider is not None or evidence_expected) else None
                if pleiotropy_score > max_pleiotropy:
                    logger.info(f"Skipping {gene_symbol} (pleiotropy score {pleiotropy_score} > {max_pleiotropy})")
                    excluded_genes.append({
                        "symbol": gene_symbol,
                        "description": gene_info.get("description", ""),
                        "reason": "pleiotropy",
                        "detail": f"Pleiotropy score {pleiotropy_score:.1f} is above the cutoff of {max_pleiotropy}",
                        "pleiotropy_score": pleiotropy_score,
                        "composite_score": gene_info.get("composite_score"),
                        "knockout_evidence": evidence,
                    })
                    continue

                # c. Perform cross-species validation if requested
                cross_species_validation = {}
                if evidence and evidence.get("conservation"):
                    # the orthologs in the evidence files answer this without a database search
                    cross_species_validation = {"conservation_score": evidence["conservation"]["score"],
                                                "found_in": evidence["conservation"]["found_in"], "source": "orthologs"}
                elif species_validation:
                    logger.debug(f"Performing cross-species validation for {gene_symbol}...")
                    from k_sites.gene_analysis.pleiotropy_scorer import validate_gene_specificity_across_species
                    cross_species_validation = validate_gene_specificity_across_species(
                        gene_symbol, go_term, species_validation
                    )

                # d. Predict phenotype if requested, but only for genes without a measured knockout result:
                # a measurement is better than a guess from abstracts, and skipping the guess saves most of the time
                phenotype_prediction = None
                if predict_phenotypes and evidence and (evidence["has_measured"] or evidence.get("estimate")):
                    predictions_skipped += 1
                elif predict_phenotypes and get_phenotype_predictor():
                    predictions_run += 1
                    logger.debug(f"Predicting knockout phenotype for {gene_symbol}...")
                    try:
                        description = gene_info.get("description", "")
                        aliases = [description] if description and not description.startswith(("PMID:", "GO_REF:")) else []
                        phenotype_prediction = phenotype_predictor.predict_phenotype(
                            gene_symbol, taxid, aliases=aliases,
                            biological_context=go_term_name or go_term,
                        )
                    except Exception as e:
                        predictions_failed += 1
                        logger.warning(f"Failed to predict phenotype for {gene_symbol}: {str(e)}")
                    if phenotype_prediction and phenotype_prediction.degradation_reason:
                        if phenotype_prediction.severity.value == "UNKNOWN":
                            predictions_failed += 1
                        else:
                            predictions_degraded += 1
                    _progress("RAG phenotype predictions", predictions_run, prediction_total)

                # e. Generate comprehensive safety recommendation using the safety recommender
                from k_sites.workflow.safety_recommender import SafetyRecommender, get_safety_recommendation
                
                safety_rec = get_safety_recommendation(
                    gene_symbol=gene_symbol,
                    pleiotropy_score=pleiotropy_score,
                    phenotype_prediction=phenotype_prediction.__dict__ if phenotype_prediction else None,
                    cross_species_validation=cross_species_validation,
                    literature_support=gene_info.get("literature_score", 0.5),
                    knockout_evidence=evidence
                )
                
                logger.info(f"Safety recommendation for {gene_symbol}: {safety_rec.safety_level.value} - {safety_rec.primary_recommendation.value}")
                
                # Store safety recommendation in gene result
                gene_result = {
                    "symbol": gene_symbol,
                    "pleiotropy_score": pleiotropy_score,
                    "specificity_score": gene_info.get("specificity_score"),
                    "evidence_quality": gene_info.get("evidence_quality", 0.5),
                    "literature_support": gene_info.get("literature_score", 0.5),
                    "literature_score": gene_info.get("literature_score", 0.5),
                    "pubmed_count": gene_info.get("pubmed_count", 0),
                    "conservation_score": gene_info.get("conservation_score", 0.0),
                    "composite_score": gene_info.get("composite_score", 5.0),
                    "bp_term_count": gene_info.get("bp_term_count", 0),
                    "data_issues": gene_info.get("data_issues", []),
                    "experimental_evidence_count": gene_info.get("experimental_evidence_count", 0),
                    "computational_evidence_count": gene_info.get("computational_evidence_count", 0),
                    "iea_evidence_count": gene_info.get("iea_evidence_count", 0),
                    "cross_species_validation": cross_species_validation,
                    "phenotype_prediction": phenotype_prediction.__dict__ if phenotype_prediction else None,
                    "knockout_evidence": evidence,
                    "safety_recommendation": {
                        "evidence_basis": safety_rec.evidence_basis,
                        "safety_level": safety_rec.safety_level.value,
                        "primary_recommendation": safety_rec.primary_recommendation.value,
                        "alternative_recommendations": [alt.value for alt in safety_rec.alternative_recommendations],
                        "justification": safety_rec.justification,
                        "concerns": safety_rec.concerns,
                        "mitigation_strategies": safety_rec.mitigation_strategies,
                        "experimental_considerations": safety_rec.experimental_considerations,
                        "confidence_score": safety_rec.confidence_score
                    },
                    "safety_recommendation_object": safety_rec,  # Keep object for report generation
                    "description": gene_info.get("description", ""),
                    "entrez_id": gene_info.get("entrez_id", "")
                }
                
                processed_genes.append(gene_result)
                logger.info(f"Successfully processed {gene_symbol}")
                
            except Exception as e:
                logger.warning(f"Failed to process gene {gene_symbol}: {str(e)}")
                logger.debug(f"Traceback: {traceback.format_exc()}")
                continue  # Skip this gene and continue with others
        
        _progress("Assessing genes", len(scored_genes), len(scored_genes))

        if predictions_degraded:
            warnings.append(
                f"The in-depth model was unavailable for {predictions_degraded} gene(s); the fast open model completed those predictions."
            )
        if predictions_failed:
            warnings.append(
                f"Literature prediction failed for {predictions_failed} gene(s); those genes were rated without it."
            )

        processed_genes.sort(key=gene_ranking_key)

        # Step 5: Aggregate results
        logger.info("Step 5: Aggregating results...")
        end_time = datetime.now()
        duration = (end_time - start_time).total_seconds()
        
        # Calculate pipeline statistics
        statistics = {
            "total_genes_screened": len(ranked_genes),
            "genes_passed_filter": len(processed_genes),
            "genes_insufficient_data": len(insufficient_genes),
            "genes_above_pleiotropy_cutoff": len(excluded_genes),
            "by_safety_level": dict(collections.Counter(g["safety_recommendation"]["safety_level"] for g in processed_genes)),
            "by_evidence_basis": dict(collections.Counter(g["safety_recommendation"]["evidence_basis"] for g in processed_genes)),
            "phenotype_predictions_skipped": predictions_skipped,
            "phenotype_predictions_run": predictions_run,
            "phenotype_predictions_failed": predictions_failed,
            "phenotype_predictions_degraded": predictions_degraded,
            "phenotype_predictions_over_limit": 0,
            "avg_pleiotropy": 0.0,
            "most_specific_gene": None,
            "least_specific_gene": None
        }
        
        if processed_genes:
            total_pleiotropy = sum(gene["pleiotropy_score"] for gene in processed_genes)
            statistics["avg_pleiotropy"] = total_pleiotropy / len(processed_genes)
            
            # Find most and least specific genes (lowest and highest pleiotropy scores)
            sorted_by_pleiotropy = sorted(processed_genes, key=lambda x: x["pleiotropy_score"])
            statistics["most_specific_gene"] = sorted_by_pleiotropy[0] if sorted_by_pleiotropy else None
            statistics["least_specific_gene"] = sorted_by_pleiotropy[-1] if sorted_by_pleiotropy else None
        
        results = {
            "metadata": {
                "go_term": go_term,
                "organism": organism,
                "resolved_organism": organism_info,
                "timestamp": start_time.isoformat(),
                "execution_duration": duration,
                "max_pleiotropy": max_pleiotropy,
                "rag_mode": rag_mode,
                "evidence_filter": evidence_filter,
                "species_validation": species_validation,
                "predict_phenotypes": predict_phenotypes,
                "databases": databases or ['all'],
                "annotation_coverage": annotation_coverage,
                "knockout_context": context,
                "knockout_evidence_data": {
                    "available": provider is not None,
                    "organism_covered": organism_covered,
                    "version": provider.index.get("built") if provider is not None else None,
                    "sources": provider.index.get("sources", []) if provider is not None else [],
                },
            },
            "genes": processed_genes,
            "excluded_genes": excluded_genes,
            "insufficient_data_genes": [
                {
                    "symbol": g.get("symbol", ""),
                    "description": g.get("description", ""),
                    "lookup_failed": g.get("lookup_failed", False),
                    "reasons": g.get("data_issues", []),
                }
                for g in insufficient_genes
            ],
            "warnings": warnings,
            "statistics": statistics
        }
        
        logger.info(f"Pipeline completed successfully. Processed {len(processed_genes)} genes out of {len(ranked_genes)} total "
                    f"({len(insufficient_genes)} with insufficient data).")
        return results
        
    except Exception as e:
        logger.error(f"Pipeline failed: {str(e)}")
        logger.debug(f"Full traceback: {traceback.format_exc()}")
        raise
