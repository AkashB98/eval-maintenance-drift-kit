"""CLI: python -m eval_maintenance_drift_kit run|demo|check"""
from __future__ import annotations

import argparse
import json
import sys

from .core import check_report, run_all


def main(argv=None):
    parser = argparse.ArgumentParser(prog="eval-maintenance-drift-kit", description="Flag eval cases whose ground truth likely went stale after a product/doc change.")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("run", help="Run the full evaluation and print the report as JSON")
    sub.add_parser("demo", help="Print a short human-readable demo summary")
    sub.add_parser("check", help="Verify report invariants; exit 0 only if all pass")
    args = parser.parse_args(argv)
    if args.cmd == "check":
        ok, problems = check_report()
        if ok:
            print("check: OK — detector is honestly imperfect, hard negatives planted and partly survived, stale cases inflate the pass rate, report deterministic.")
            return 0
        for p in problems:
            print(f"check: FAIL — {p}")
        return 1
    report = run_all()
    if args.cmd == "demo":
        det = report["detection"]
        sc = report["suite_scores"]
        print("Eval maintenance drift kit — demo (synthetic changelog + eval cases)")
        print(f"  cases={det['total_cases']} changes={report['num_changes']} "
              f"planted_stale={det['planted_stale_cases']} hard_negatives={det['hard_negatives_total']}")
        print(f"  HEADLINE: suite pass rate {sc['pass_rate_before']:.3f} before removing stale cases "
              f"vs {sc['pass_rate_after_removing_planted_stale']:.3f} after — stale cases inflate the score")
        print(f"  stale detection: precision={det['precision']:.3f} recall={det['recall']:.3f} "
              f"(TP={det['true_positives']} FP={det['false_positives']} FN={det['false_negatives']} TN={det['true_negatives']})")
        print(f"  pass rate after removing detector-flagged cases: {sc['pass_rate_after_removing_flagged']:.3f} "
              f"({report['num_flagged']} flagged, listed in quarantine.json)")
        print(f"  hard negatives correctly left active: {det['hard_negatives_correctly_active']}/{det['hard_negatives_total']}")
        print("  Status counts:")
        for status, n in det["status_counts"].items():
            print(f"    {status}: {n}")
        return 0
    # default / run
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
