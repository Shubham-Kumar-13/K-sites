#!/usr/bin/env python3
"""Evaluate open-LLM phenotype prediction on disjoint calibration and hold-out genes.

Examples:
    python tools/evaluate_rag_phenotype.py --split tests/fixtures/benchmark/rag_split.json --regenerate-split
    python tools/evaluate_rag_phenotype.py --mode fast --prompt-variant evidence --calibrate
    python tools/evaluate_rag_phenotype.py --mode in_depth --prompt-variant concise --include-keyword
    python tools/evaluate_rag_phenotype.py --keyword-only

The measured genes are evaluation data, not examples of unmeasured genes. Results therefore
measure literature-reasoning accuracy under a selection bias towards studied genes.
"""

import argparse
import collections
import hashlib
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from k_sites.rag_system.literature_context import PhenotypeSeverity

THRESHOLDS = (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80)


def make_split(data_dir: Path, calibration_per_class: int, holdout_per_class: int, seed: int) -> dict:
    mouse = json.loads((data_dir / "10090.json").read_text(encoding="utf-8"))["genes"]
    lethal = sorted(
        symbol for symbol, record in mouse.items()
        if record.get("v") == "L" and not record.get("x") and record.get("n", [0, 0, 0])[0] >= 2
    )
    viable = sorted(
        symbol for symbol, record in mouse.items()
        if record.get("v") == "V" and not record.get("x") and record.get("n", [0, 0, 0])[2] >= 2
    )
    required = calibration_per_class + holdout_per_class
    if min(len(lethal), len(viable)) < required:
        raise ValueError(f"Need {required} genes per class; found {len(lethal)} lethal and {len(viable)} viable")
    rng = random.Random(seed)
    selected = []
    for truth, symbols in (("L", lethal), ("V", viable)):
        chosen = rng.sample(symbols, required)
        selected.extend({"symbol": symbol, "truth": truth, "split": "calibration"} for symbol in chosen[:calibration_per_class])
        selected.extend({"symbol": symbol, "truth": truth, "split": "holdout"} for symbol in chosen[calibration_per_class:])
    return {
        "format": 1,
        "seed": seed,
        "source": "Measured mouse knockout records with at least two concordant lines; mixed records excluded",
        "calibration_per_class": calibration_per_class,
        "holdout_per_class": holdout_per_class,
        "genes": selected,
    }


def load_or_create_split(path: Path, data_dir: Path, regenerate: bool,
                         calibration_per_class: int, holdout_per_class: int, seed: int) -> dict:
    if path.exists() and not regenerate:
        return json.loads(path.read_text(encoding="utf-8"))
    split = make_split(data_dir, calibration_per_class, holdout_per_class, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(split, indent=2) + "\n", encoding="utf-8")
    return split


def split_digest(split: dict) -> str:
    canonical = json.dumps(split, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def outcome(severity: str) -> str:
    if severity == PhenotypeSeverity.LETHAL.value:
        return "lethal"
    if severity == PhenotypeSeverity.UNKNOWN.value:
        return "unknown"
    return "not_lethal"


def summarize(rows: list, threshold: float = 0.0) -> dict:
    counts = collections.Counter()
    for row in rows:
        severity = row["severity"]
        if severity != PhenotypeSeverity.UNKNOWN.value and row.get("confidence_score", 0.0) < threshold:
            severity = PhenotypeSeverity.UNKNOWN.value
        counts[(row["truth"], outcome(severity))] += 1
    total = len(rows)
    lethal_total = sum(row["truth"] == "L" for row in rows)
    viable_total = total - lethal_total
    lethal_unknown = counts[("L", "unknown")]
    viable_unknown = counts[("V", "unknown")]
    lethal_found = counts[("L", "lethal")]
    viable_flagged = counts[("V", "lethal")]
    unknown = lethal_unknown + viable_unknown
    answered_lethal = lethal_total - lethal_unknown
    answered_viable = viable_total - viable_unknown
    answered_sensitivity = lethal_found / answered_lethal if answered_lethal else None
    answered_false_alarm = viable_flagged / answered_viable if answered_viable else None
    balanced = None
    if answered_sensitivity is not None and answered_false_alarm is not None:
        balanced = (answered_sensitivity + (1 - answered_false_alarm)) / 2
    return {
        "genes": total,
        "threshold": threshold,
        "lethal_sensitivity": lethal_found / lethal_total if lethal_total else None,
        "viable_false_alarm_rate": viable_flagged / viable_total if viable_total else None,
        "unknown_rate": unknown / total if total else 0.0,
        "coverage": (total - unknown) / total if total else 0.0,
        "answered_lethal_sensitivity": answered_sensitivity,
        "answered_viable_false_alarm_rate": answered_false_alarm,
        "balanced_accuracy_answered": balanced,
        "counts": {
            "measured_lethal": {name: counts[("L", name)] for name in ("lethal", "not_lethal", "unknown")},
            "measured_viable": {name: counts[("V", name)] for name in ("lethal", "not_lethal", "unknown")},
        },
    }


def choose_threshold(rows: list, candidates=THRESHOLDS, default: float = 0.60) -> dict:
    evaluated = [summarize(rows, threshold) for threshold in candidates]
    eligible = [
        metrics for metrics in evaluated
        if metrics["coverage"] >= 0.50
        and metrics["balanced_accuracy_answered"] is not None
        and (metrics["viable_false_alarm_rate"] or 0.0) <= 0.10
    ]
    if not eligible:
        return {"threshold": default, "calibrated": False, "candidates": evaluated}
    best = max(
        eligible,
        key=lambda metrics: (
            (metrics["balanced_accuracy_answered"] or 0.0) - 0.25 * metrics["unknown_rate"],
            -(metrics["viable_false_alarm_rate"] or 0.0),
            metrics["coverage"],
        ),
    )
    return {"threshold": best["threshold"], "calibrated": True, "candidates": evaluated}


def run_open_model(entries: list, predictor) -> list:
    rows = []
    for index, entry in enumerate(entries, 1):
        symbol = entry["symbol"]
        try:
            prediction = predictor.predict_phenotype(
                symbol, "10090", biological_context="measured mouse knockout benchmark"
            )
            row = {
                "symbol": symbol,
                "truth": entry["truth"],
                "severity": prediction.severity.value,
                "confidence_score": prediction.confidence_score,
                "model": prediction.model,
                "degraded_from": prediction.degraded_from,
                "degradation_reason": prediction.degradation_reason,
                "supporting_pmids": [item.get("pmid") for item in prediction.supporting_evidence],
                "reasoning": prediction.confidence_reasoning,
            }
        except Exception as error:
            row = {
                "symbol": symbol, "truth": entry["truth"], "severity": "UNKNOWN",
                "confidence_score": 0.0, "model": predictor.active_model,
                "degraded_from": predictor.degraded_from,
                "degradation_reason": str(error), "supporting_pmids": [], "reasoning": str(error),
            }
        rows.append(row)
        print(f"  {index}/{len(entries)} {symbol:12} truth={entry['truth']} predicted={row['severity']} "
              f"confidence={row['confidence_score']:.2f}", flush=True)
    return rows


def run_keyword_model(entries: list) -> list:
    from k_sites.rag_system.literature_context import RAGPhenotypePredictor

    predictor = RAGPhenotypePredictor()
    rows = []
    for index, entry in enumerate(entries, 1):
        try:
            prediction = predictor.predict_phenotype(entry["symbol"], "10090")
            severity = prediction.severity.value
            confidence = prediction.confidence_score
            reasoning = prediction.confidence_reasoning
        except Exception as error:
            severity, confidence, reasoning = "UNKNOWN", 0.0, str(error)
        rows.append({
            "symbol": entry["symbol"], "truth": entry["truth"], "severity": severity,
            "confidence_score": confidence, "model": "all-MiniLM-L6-v2 + keyword rules",
            "degraded_from": None, "degradation_reason": None,
            "supporting_pmids": [], "reasoning": reasoning,
        })
        print(f"  keyword {index}/{len(entries)} {entry['symbol']:12} truth={entry['truth']} predicted={severity}", flush=True)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=ROOT / ".cache" / "evidence-out")
    parser.add_argument("--split", type=Path, default=ROOT / "tests" / "fixtures" / "benchmark" / "rag_split.json")
    parser.add_argument("--regenerate-split", action="store_true", help="Create a new split; do this only before evaluation")
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--calibration-per-class", type=int, default=10)
    parser.add_argument("--holdout-per-class", type=int, default=20)
    parser.add_argument("--mode", choices=("fast", "in_depth"), default="fast")
    parser.add_argument("--prompt-variant", choices=("evidence", "concise"), default="evidence")
    parser.add_argument("--calibrate", action="store_true", help="Select a threshold on calibration genes only")
    parser.add_argument("--threshold", type=float, default=0.60)
    parser.add_argument("--include-keyword", action="store_true", help="Also evaluate the retired MiniLM keyword predictor")
    parser.add_argument("--keyword-only", action="store_true", help="Run only the retired predictor; no local LLM needed")
    parser.add_argument("--out", type=Path, help="JSON report path (default: .cache/rag-benchmark-MODE-VARIANT.json)")
    args = parser.parse_args()

    split = load_or_create_split(
        args.split, args.data, args.regenerate_split,
        args.calibration_per_class, args.holdout_per_class, args.seed,
    )
    calibration = [entry for entry in split["genes"] if entry["split"] == "calibration"]
    holdout = [entry for entry in split["genes"] if entry["split"] == "holdout"]
    output = args.out or ROOT / ".cache" / f"rag-benchmark-{args.mode}-{args.prompt_variant}.json"
    report = {
        "split_sha256": split_digest(split),
        "mode": args.mode,
        "prompt_variant": args.prompt_variant,
        "notes": [
            "Calibration and hold-out genes are disjoint; the threshold is never fitted on hold-out genes.",
            "Measured genes are biased towards studied genes and do not represent the full unmeasured-gene distribution.",
            "UNKNOWN is counted separately, not silently treated as a correct viable or lethal call.",
        ],
    }

    if args.keyword_only:
        rows = run_keyword_model(holdout)
        report["keyword_holdout"] = {"metrics": summarize(rows), "genes": rows}
    else:
        from k_sites.rag_system.llm_predictor import LocalLlmPredictor

        predictor = LocalLlmPredictor(mode=args.mode, prompt_variant=args.prompt_variant)
        predictor.confidence_threshold = 0.0 if args.calibrate else args.threshold
        selected_threshold = args.threshold
        if args.calibrate:
            print("Evaluating calibration genes with thresholding disabled ...", flush=True)
            calibration_rows = run_open_model(calibration, predictor)
            calibration = choose_threshold(calibration_rows)
            selected_threshold = calibration["threshold"]
            report["calibration"] = {
                "selection": {key: value for key, value in calibration.items() if key != "candidates"},
                "candidates": calibration["candidates"],
                "genes": calibration_rows,
            }
            print(f"Selected threshold {selected_threshold:.2f}; evaluating hold-out ...", flush=True)
        holdout_rows = run_open_model(holdout, predictor)
        report["holdout"] = {"metrics": summarize(holdout_rows, selected_threshold), "genes": holdout_rows}
        if args.include_keyword:
            keyword_rows = run_keyword_model(holdout)
            report["keyword_holdout"] = {"metrics": summarize(keyword_rows), "genes": keyword_rows}

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value["metrics"] for key, value in report.items() if key.endswith("holdout")}, indent=2))
    print(f"Wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
