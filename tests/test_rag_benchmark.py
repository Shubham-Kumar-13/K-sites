import json

from k_sites.rag_system.llm_predictor import _build_prompt
from tools.evaluate_rag_phenotype import choose_threshold, make_split, split_digest, summarize


def test_split_is_balanced_disjoint_and_reproducible(tmp_path):
    genes = {}
    for index in range(6):
        genes[f"L{index}"] = {"v": "L", "n": [2, 0, 0]}
        genes[f"V{index}"] = {"v": "V", "n": [0, 0, 2]}
    (tmp_path / "10090.json").write_text(json.dumps({"genes": genes}), encoding="utf-8")

    first = make_split(tmp_path, calibration_per_class=2, holdout_per_class=2, seed=17)
    second = make_split(tmp_path, calibration_per_class=2, holdout_per_class=2, seed=17)

    assert first == second
    assert len(first["genes"]) == 8
    for split in ("calibration", "holdout"):
        rows = [entry for entry in first["genes"] if entry["split"] == split]
        assert sum(entry["truth"] == "L" for entry in rows) == 2
        assert sum(entry["truth"] == "V" for entry in rows) == 2
    calibration = {entry["symbol"] for entry in first["genes"] if entry["split"] == "calibration"}
    holdout = {entry["symbol"] for entry in first["genes"] if entry["split"] == "holdout"}
    assert calibration.isdisjoint(holdout)
    assert split_digest(first) == split_digest(second)


def test_summary_counts_unknown_separately_and_applies_threshold():
    rows = [
        {"symbol": "L1", "truth": "L", "severity": "LETHAL", "confidence_score": 0.9},
        {"symbol": "L2", "truth": "L", "severity": "MILD", "confidence_score": 0.9},
        {"symbol": "V1", "truth": "V", "severity": "LETHAL", "confidence_score": 0.5},
        {"symbol": "V2", "truth": "V", "severity": "UNKNOWN", "confidence_score": 0.0},
    ]

    unthresholded = summarize(rows)
    thresholded = summarize(rows, threshold=0.6)

    assert unthresholded["viable_false_alarm_rate"] == 0.5
    assert thresholded["viable_false_alarm_rate"] == 0.0
    assert thresholded["lethal_sensitivity"] == 0.5
    assert thresholded["unknown_rate"] == 0.5
    assert thresholded["counts"]["measured_viable"]["unknown"] == 2


def test_threshold_is_selected_only_when_both_classes_have_answers():
    rows = []
    for index in range(4):
        rows.append({"symbol": f"L{index}", "truth": "L", "severity": "LETHAL", "confidence_score": 0.9})
        rows.append({"symbol": f"V{index}", "truth": "V", "severity": "MILD", "confidence_score": 0.9})
    rows.append({"symbol": "Lx", "truth": "L", "severity": "UNKNOWN", "confidence_score": 0.0})
    rows.append({"symbol": "Vx", "truth": "V", "severity": "LETHAL", "confidence_score": 0.4})

    selection = choose_threshold(rows)

    assert selection["calibrated"] is True
    assert selection["threshold"] == 0.5
    best = next(item for item in selection["candidates"] if item["threshold"] == 0.5)
    assert best["balanced_accuracy_answered"] == 1.0
    assert best["viable_false_alarm_rate"] == 0.0


def test_prompt_ab_variant_changes_examples_not_evidence_contract():
    publications = [{"pmid": "1", "title": "T", "abstract": "GeneX null mice died."}]
    evidence = _build_prompt("GeneX", "10090", [], publications, variant="evidence")
    concise = _build_prompt("GeneX", "10090", [], publications, variant="concise")

    assert "Two miniature examples" in evidence
    assert "Two miniature examples" not in concise
    assert "paper_evidence" in concise
    assert "evidence_sentence must be one exact consecutive sentence" in concise
