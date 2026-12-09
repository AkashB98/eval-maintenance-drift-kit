#!/usr/bin/env python3
"""Run evals and write byte-stable eval_report.json + quarantine.json (sorted keys, no timestamps)."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from eval_maintenance_drift_kit.core import evaluate_cases, generate_cases, quarantine_payload, run_all


def main():
    report = run_all()
    out = pathlib.Path(__file__).parent / "eval_report.json"
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {out}")

    cases = generate_cases()
    payload = quarantine_payload(cases, evaluate_cases(cases))
    q_out = pathlib.Path(__file__).parent / "quarantine.json"
    q_out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {q_out}")

    det = report["detection"]
    sc = report["suite_scores"]
    print(f"cases={det['total_cases']} planted_stale={det['planted_stale_cases']} hard_negatives={det['hard_negatives_total']}")
    print(f"precision={det['precision']} recall={det['recall']} accuracy={det['accuracy']}")
    print(f"TP={det['true_positives']} FP={det['false_positives']} FN={det['false_negatives']} TN={det['true_negatives']} "
          f"hard_negatives_correctly_active={det['hard_negatives_correctly_active']}")
    print(f"pass_rate_before={sc['pass_rate_before']} after_removing_planted_stale={sc['pass_rate_after_removing_planted_stale']} "
          f"after_removing_flagged={sc['pass_rate_after_removing_flagged']} flagged={payload['num_flagged']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
