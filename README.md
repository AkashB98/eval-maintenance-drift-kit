# eval-maintenance-drift-kit

**Stale eval cases inflate your scores — this kit finds them, and shows how much they were hiding.**

> This kit works on a synthetic changelog and synthetic eval cases with staleness planted at known positions, so detection can be scored against ground truth. It makes no claim about any real eval suite. Its rules are deterministic, so the numbers show how the *detection method* behaves — nothing more.

## Why this exists

Eval suites rot quietly. A product gets renamed, a limit changes, a platform is deprecated — and the eval cases written against the old docs keep passing against anything that still behaves the old way. The suite's pass rate stays reassuring while the cases stop measuring the current product. Maintenance is the unglamorous half of eval engineering: knowing *which cases a change just invalidated*, without throwing out the ones that still hold.

This kit models that job end to end: every eval case is linked to the source doc its expected answer came from (doc ID + authored version + content hash), a changelog lands in some of those docs, and a deterministic detector flags the cases the change likely made stale.

## Headline numbers (from the actual eval run)

From `eval_report.json` (`python3 run_evals.py`, 80 cases, seed 42). The respondent is a simulated snapshot frozen on the **pre-change** docs:

> **Suite pass rate: 87.5% (70/80) before removing stale cases → 82.1% (46/56) after.**

All 24 planted stale cases pass spuriously against the frozen respondent — their expected answers and the respondent both come from the old docs — so they contribute passes while measuring a product that no longer exists. Removing the detector's 22 flagged cases instead (the realistic path, no oracle) gives 86.2% (50/58): most of the inflation found, not all of it, because the detector misses 4 stale cases.

Stale detection against the planted truth (predicted stale = status `suspect` or `quarantined`):

| Metric | Value |
|---|---|
| precision | 0.909 (20 / 22 flagged) |
| recall | 0.833 (20 / 24 stale) |
| accuracy | 0.925 |
| hard negatives correctly left active | 14 / 16 |

Confusion: TP 20, FP 2, FN 4, TN 54. Status counts: `quarantined` 21, `suspect` 1, `active` 58. The 22 flagged case IDs, with status and reason, are written to `quarantine.json`.

## What it proves

About the builder: designing eval maintenance as a measurement problem — source-doc linkage so a change has a blast radius, matching rules that go beyond literal strings, hard negatives planted on purpose so precision is earned rather than assumed, and an honest before/after pass-rate comparison showing what stale cases do to a headline metric. That is applied-AI / forward-deployed work: keeping the measurement trustworthy after the product moves.

## How it works

- **Source docs (10):** each eval case carries `source_doc_id`, `source_doc_version` (the version it was authored against), and `source_hash` (that version's content hash). Six docs were changed by the changelog (now v2); four are untouched (v1).
- **Changelog (8 changes, 4 types):** 2 renames (Aurora → Aurora Prime, Quill → Quill Pro), 3 numeric value changes (Nimbus `timeout_seconds` 30 → 60, Beacon `rate_limit` 1000 → 2000, Lumen `result_limit` 50 → 25), 1 deprecation (Vertex), 2 alias retirements (`NimbusCloud`, `LumenSearch`). Each change names the doc it landed in and its from/to content hashes.
- **A source change is what flags staleness.** The detector only considers changes that landed in the case's own source doc; a case linked to an unchanged doc is always `active`. Within scope, deterministic rules decide:
  - deprecated entity still presented as current in the answer → `quarantined`
  - old name standing alone in the answer → `quarantined` — new names are scrubbed first, so a correct "Aurora Prime" is *not* flagged for containing "Aurora"
  - retired alias used in the answer → `quarantined`
  - old numeric value in the answer with the changed field implicated → `quarantined`; old value present but the field not named → `suspect`
  - No fuzzy or semantic matching beyond these rules.
- **Output per case is a status only** — `active` / `suspect` / `quarantined` — plus a reason string. There is no workflow engine and there are no approval states; `quarantine.json` is just the list of flagged case IDs.
- **Cases (80, seed 42):** 24 planted stale (6 rename, 6 value, 4 deprecation, 4 retired-alias, 4 deliberately hard surface forms), 16 hard negatives, 40 clean.
- **Hard negatives** are cases linked to a changed doc whose answer is still valid: the changed entity appears only in the question, the answer already uses the new name or new value, or the answer mentions the old value *historically* ("was 1000, is now 2000"). 14 of 16 stay `active`; the 2 historical-mention cases trip the field+old-value rule and are the detector's false positives — reported, not hidden.

## Run it

```bash
python3 demo.py                  # short summary, exit 0
python3 run_evals.py             # writes byte-stable eval_report.json + quarantine.json
python3 -m eval_maintenance_drift_kit run    # full report as JSON
python3 -m eval_maintenance_drift_kit demo
python3 -m eval_maintenance_drift_kit check  # invariant self-check, exit 0/1
python3 -m unittest discover -s tests -v     # 30 tests
```

Stdlib only. No network, no API keys, no personal data. Deterministic: `eval_report.json` and `quarantine.json` are byte-stable across runs (sorted keys, no timestamps, rounded values).

## Honest limits

- The detector's misses are planted, not discovered: 4 stale cases use surface forms with no changelog entry (the abbreviation "Vtx", hyphenated "Nimbus-Cloud" / "Lumen-Search") and are missed by construction. They show where a rule-based detector's edge is; a real suite's misses would be less tidy.
- The historical-mention false positives are the known cost of the field+old-value rule: the rule cannot distinguish "the limit is 1000" from "the limit was 1000, now 2000" without parsing tense, and this kit deliberately does not add semantic matching to pretend otherwise.
- The frozen respondent is a simulation: it answers from the pre-change snapshot by construction, so stale cases pass against it tautologically. The inflation number demonstrates the *mechanism* — stale cases cannot fail against old behaviour — it estimates nothing about a real model.
- One change per doc area, one fact per case, exact-match respondent scoring. Real suites have multi-fact cases, partial credit, and changes that interact; detection and inflation both get messier.
- 80 synthetic cases demonstrate the maintenance protocol; they estimate nothing about any real system.

## POC framing

This is a proof-of-concept maintenance harness. To use the design on a real suite: link every case to its source doc and version, feed the detector your real changelog, keep the deterministic in-scope rules (add surface forms as your misses teach you them), publish the flagged list for human review, and report the suite pass rate before and after removing stale cases so the inflation is visible instead of absorbed. The contribution is the protocol, not the simulated scores.

## License

MIT — see `LICENSE`.
