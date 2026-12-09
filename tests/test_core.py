import unittest
from eval_maintenance_drift_kit.core import (
    STATUSES, CHANGE_TYPES, CHANGELOG, DOCS, generate_cases, evaluate_case,
    evaluate_cases, flagged_case_ids, quarantine_payload, respondent_passes,
    suite_pass_rates, detection_summary, run_all, check_report,
)


class TestStructure(unittest.TestCase):
    def test_status_set_exact(self):
        self.assertEqual(STATUSES, ["active", "suspect", "quarantined"])

    def test_no_workflow_or_approval_states(self):
        for banned in ("approved", "pending", "in_review", "resolved", "workflow"):
            self.assertNotIn(banned, STATUSES)

    def test_changelog_covers_all_change_types(self):
        self.assertEqual({c.change_type for c in CHANGELOG}, set(CHANGE_TYPES))

    def test_every_change_links_to_a_real_doc(self):
        for ch in CHANGELOG:
            self.assertIn(ch.doc_id, DOCS)
            self.assertNotEqual(ch.from_hash, ch.to_hash)


class TestSourceDocLinkage(unittest.TestCase):
    def test_every_case_links_to_a_real_doc_with_matching_hash(self):
        for c in generate_cases():
            self.assertIn(c.source_doc_id, DOCS)
            self.assertEqual(c.source_hash, DOCS[c.source_doc_id].hash_at(c.source_doc_version))

    def test_stale_cases_authored_against_old_doc_version(self):
        for c in generate_cases():
            if c.planted_stale:
                doc = DOCS[c.source_doc_id]
                self.assertLess(c.source_doc_version, doc.current_version)

    def test_clean_cases_use_unchanged_docs(self):
        changed_docs = {ch.doc_id for ch in CHANGELOG}
        for c in generate_cases():
            if c.category == "clean":
                self.assertNotIn(c.source_doc_id, changed_docs)

    def test_unchanged_doc_case_is_always_active(self):
        status, reason = evaluate_case(
            "What is the Harbor session_limit setting?",
            "The Harbor session_limit is 500.", "doc-harbor")
        self.assertEqual(status, "active")
        self.assertIsNone(reason)


class TestGeneration(unittest.TestCase):
    def test_deterministic_cases(self):
        self.assertEqual(generate_cases(), generate_cases())

    def test_counts(self):
        cases = generate_cases()
        self.assertEqual(len(cases), 80)
        self.assertEqual(sum(1 for c in cases if c.planted_stale), 24)
        self.assertEqual(sum(1 for c in cases if c.is_hard_negative), 16)
        self.assertEqual(sum(1 for c in cases if c.category == "clean"), 40)

    def test_case_ids_unique(self):
        ids = [c.case_id for c in generate_cases()]
        self.assertEqual(len(ids), len(set(ids)))


class TestDetectorRules(unittest.TestCase):
    def test_rename_old_name_in_answer_quarantined(self):
        status, reason = evaluate_case(
            "What is the current name of the Aurora product?",
            "The product is called Aurora.", "doc-aurora")
        self.assertEqual(status, "quarantined")
        self.assertIn("renamed_entity_old_name_in_answer", reason)

    def test_new_name_in_answer_not_flagged(self):
        # "Aurora Prime" contains "Aurora" — a literal matcher would flag it.
        status, _ = evaluate_case(
            "What is the current name of the Aurora product?",
            "The product is called Aurora Prime.", "doc-aurora")
        self.assertEqual(status, "active")

    def test_stale_value_with_field_quarantined(self):
        status, reason = evaluate_case(
            "What is the Beacon rate limit?",
            "The Beacon rate limit is 1000 requests per minute.", "doc-beacon")
        self.assertEqual(status, "quarantined")
        self.assertIn("stale_value_in_answer", reason)

    def test_stale_value_without_field_is_suspect(self):
        status, reason = evaluate_case(
            "What value is configured for Nimbus?",
            "Nimbus is configured with 30.", "doc-nimbus")
        self.assertEqual(status, "suspect")
        self.assertIn("possible_stale_value", reason)

    def test_new_value_not_flagged(self):
        status, _ = evaluate_case(
            "What is the Beacon rate limit?",
            "The Beacon rate limit is 2000 requests per minute.", "doc-beacon")
        self.assertEqual(status, "active")

    def test_deprecated_entity_in_answer_quarantined(self):
        status, reason = evaluate_case(
            "Which ML platform should new projects use?",
            "New projects should use Vertex.", "doc-vertex")
        self.assertEqual(status, "quarantined")
        self.assertIn("deprecated_entity_in_answer", reason)

    def test_retired_alias_in_answer_quarantined(self):
        status, reason = evaluate_case(
            "How do I import the Nimbus client library?",
            "Import it as NimbusCloud.", "doc-nimbus")
        self.assertEqual(status, "quarantined")
        self.assertIn("retired_alias_in_answer", reason)

    def test_change_in_other_doc_does_not_flag(self):
        # Beacon's old value, but the case's source doc is Nimbus's — the
        # Beacon change is out of scope for this case.
        status, _ = evaluate_case(
            "What is the Beacon rate limit?",
            "The Beacon rate limit is 1000 requests per minute.", "doc-nimbus")
        self.assertEqual(status, "active")

    def test_verdicts_carry_only_status_and_reason(self):
        for v in evaluate_cases(generate_cases()):
            self.assertIn(v.status, STATUSES)
            if v.status == "active":
                self.assertIsNone(v.reason)
            else:
                self.assertIsInstance(v.reason, str)


class TestScoring(unittest.TestCase):
    def setUp(self):
        self.cases = generate_cases()
        self.verdicts = evaluate_cases(self.cases)
        self.summary = detection_summary(self.cases, self.verdicts)

    def test_precision_recall_honestly_imperfect(self):
        self.assertGreater(self.summary["precision"], 0.5)
        self.assertLess(self.summary["precision"], 1.0)
        self.assertGreater(self.summary["recall"], 0.5)
        self.assertLess(self.summary["recall"], 1.0)

    def test_confusion_sums(self):
        s = self.summary
        self.assertEqual(s["true_positives"] + s["false_negatives"], s["planted_stale_cases"])
        self.assertEqual(s["false_positives"] + s["true_negatives"], s["planted_valid_cases"])
        self.assertEqual(sum(s["status_counts"].values()), s["total_cases"])

    def test_hard_negatives_mostly_survive(self):
        self.assertEqual(self.summary["hard_negatives_total"], 16)
        self.assertGreaterEqual(self.summary["hard_negatives_correctly_active"], 12)

    def test_quarantine_payload_matches_flagged_ids(self):
        payload = quarantine_payload(self.cases, self.verdicts)
        self.assertEqual(payload["num_flagged"], len(flagged_case_ids(self.verdicts)))
        self.assertEqual(
            [f["case_id"] for f in payload["flagged_cases"]], flagged_case_ids(self.verdicts))
        for f in payload["flagged_cases"]:
            self.assertIn(f["status"], ("suspect", "quarantined"))


class TestSuiteScores(unittest.TestCase):
    def setUp(self):
        self.cases = generate_cases()
        self.scores = suite_pass_rates(self.cases, evaluate_cases(self.cases))

    def test_stale_cases_pass_spuriously(self):
        stale = [c for c in self.cases if c.planted_stale]
        self.assertTrue(all(respondent_passes(c) for c in stale))
        self.assertEqual(
            self.scores["planted_stale_cases_passing_spuriously"], len(stale))

    def test_stale_cases_inflate_pass_rate(self):
        self.assertGreater(
            self.scores["pass_rate_before"],
            self.scores["pass_rate_after_removing_planted_stale"])
        self.assertGreater(self.scores["inflation_vs_oracle_removal"], 0.0)

    def test_flagged_removal_also_lowers_pass_rate(self):
        self.assertLess(
            self.scores["pass_rate_after_removing_flagged"],
            self.scores["pass_rate_before"])


class TestReport(unittest.TestCase):
    def test_report_deterministic(self):
        self.assertEqual(run_all(), run_all())

    def test_report_structure(self):
        r = run_all()
        self.assertEqual(r["num_cases"], 80)
        self.assertEqual(r["statuses"], STATUSES)
        self.assertIn("detection", r)
        self.assertIn("suite_scores", r)
        self.assertIn("source_docs", r)
        self.assertIn("changelog", r)
        self.assertEqual(r["num_flagged"], len(r["detection"]["status_counts"]) and
                         r["detection"]["true_positives"] + r["detection"]["false_positives"])

    def test_check_report_passes(self):
        ok, problems = check_report()
        self.assertTrue(ok, problems)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
