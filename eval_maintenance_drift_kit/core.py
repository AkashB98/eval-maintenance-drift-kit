"""Core logic: flag eval cases whose ground truth likely went stale after a product change.

Every eval case is linked to the source doc its expected answer was taken
from (doc ID + the doc version it was authored against + that version's
content hash). A change to a case's source doc is what puts the case in
scope: the detector only ever flags cases whose source doc changed, and
only when the changed content actually shows up in the expected answer.

Matching goes beyond literal entity strings: new names are scrubbed before
old names are searched (so a correct "Aurora Prime" is not flagged for
containing "Aurora"), retired aliases are matched, numeric changes require
the changed field to be implicated, and deprecated entities are flagged
when an answer still presents them as current. No fuzzy or semantic
matching beyond those deterministic rules.

Per case the detector outputs a status only — ``active``, ``suspect``, or
``quarantined`` — plus a reason. There is no workflow engine and there are
no approval states.

The generator plants known-stale cases, clean cases, and HARD NEGATIVES —
cases linked to a changed doc whose answer is still valid. The detector is
deliberately imperfect on this synthetic set: some planted stale cases use
surface forms the detector has no entry for (misses), and some hard
negatives trip a rule anyway (false alarms). Precision and recall are
measured against the planted truth, which the detector never reads: it
sees only the question, the expected answer, the case's source-doc link,
and the changelog.

Score inflation: the kit also simulates a respondent frozen on the
PRE-change docs. Stale cases pass against that respondent spuriously —
the suite looks healthier than it is. The report therefore shows the
suite pass rate before vs after removing stale cases.
"""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass

STATUSES = ["active", "suspect", "quarantined"]

CHANGE_TYPES = ["rename", "alias_retire", "value_change", "deprecation"]


def _doc_hash(doc_id: str, version: int) -> str:
    """Deterministic content hash for a (synthetic) doc version."""
    return hashlib.sha256(f"{doc_id}:v{version}".encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class SourceDoc:
    doc_id: str
    entity: str
    current_version: int

    def hash_at(self, version: int) -> str:
        return _doc_hash(self.doc_id, version)


# Source docs. Docs touched by the changelog are now at version 2;
# untouched docs remain at version 1 (which is also their current version).
DOCS = {
    "doc-aurora": SourceDoc("doc-aurora", "Aurora", 2),
    "doc-quill": SourceDoc("doc-quill", "Quill", 2),
    "doc-nimbus": SourceDoc("doc-nimbus", "Nimbus", 2),
    "doc-beacon": SourceDoc("doc-beacon", "Beacon", 2),
    "doc-lumen": SourceDoc("doc-lumen", "Lumen", 2),
    "doc-vertex": SourceDoc("doc-vertex", "Vertex", 2),
    "doc-harbor": SourceDoc("doc-harbor", "Harbor", 1),
    "doc-orbit": SourceDoc("doc-orbit", "Orbit", 1),
    "doc-pulse": SourceDoc("doc-pulse", "Pulse", 1),
    "doc-summit": SourceDoc("doc-summit", "Summit", 1),
}


@dataclass(frozen=True)
class Change:
    change_id: str
    change_type: str  # one of CHANGE_TYPES
    entity: str
    doc_id: str       # the source doc this change landed in
    old_value: str | None = None   # old name / retired alias / old numeric (as text)
    new_value: str | None = None   # new name / new numeric (as text)
    field: str | None = None       # for value_change: the changed field name

    @property
    def from_hash(self) -> str:
        return _doc_hash(self.doc_id, 1)

    @property
    def to_hash(self) -> str:
        return _doc_hash(self.doc_id, DOCS[self.doc_id].current_version)


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    question: str
    expected_answer: str
    source_doc_id: str        # doc the expected answer was taken from
    source_doc_version: int   # doc version the case was authored against
    source_hash: str          # content hash of that doc version
    respondent_answer: str    # answer from the simulated pre-change respondent
    planted_stale: bool       # ground truth: did the change make this answer stale?
    is_hard_negative: bool    # linked to a changed doc, answer still valid
    category: str             # generator bookkeeping only; the detector never reads it


@dataclass(frozen=True)
class Verdict:
    case_id: str
    status: str  # one of STATUSES
    reason: str | None


# --------------------------------------------------------------------------
# The change log (fixed synthetic product history, one entry per doc change)
# --------------------------------------------------------------------------

CHANGELOG = (
    Change("chg-01", "rename", "Aurora", "doc-aurora", old_value="Aurora", new_value="Aurora Prime"),
    Change("chg-02", "rename", "Quill", "doc-quill", old_value="Quill", new_value="Quill Pro"),
    Change("chg-03", "value_change", "Nimbus", "doc-nimbus", old_value="30", new_value="60", field="timeout_seconds"),
    Change("chg-04", "value_change", "Beacon", "doc-beacon", old_value="1000", new_value="2000", field="rate_limit"),
    Change("chg-05", "value_change", "Lumen", "doc-lumen", old_value="50", new_value="25", field="result_limit"),
    Change("chg-06", "deprecation", "Vertex", "doc-vertex", old_value="Vertex"),
    Change("chg-07", "alias_retire", "Nimbus", "doc-nimbus", old_value="NimbusCloud"),
    Change("chg-08", "alias_retire", "Lumen", "doc-lumen", old_value="LumenSearch"),
)

# Field keywords: words in an answer that implicate a changed numeric field.
FIELD_KEYWORDS = {
    "timeout_seconds": ("timeout", "time out", "seconds to respond", "response deadline"),
    "rate_limit": ("rate limit", "rate_limit", "requests per", "quota"),
    "result_limit": ("result limit", "result_limit", "results per", "results are returned", "results returned"),
}


def _contains_term(text: str, term: str) -> bool:
    """Whole-term containment (word boundaries), case-insensitive."""
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(term.lower()) + r"(?![A-Za-z0-9])", text.lower()) is not None


def _scrub_new_names(text: str, changes) -> str:
    """Remove current (new) names so an old name inside them is not matched."""
    out = text
    for ch in changes:
        if ch.change_type == "rename" and ch.new_value:
            out = re.sub(re.escape(ch.new_value), " ", out, flags=re.IGNORECASE)
    return out


# --------------------------------------------------------------------------
# Detector — sees question, expected answer, source-doc link, changelog ONLY.
# --------------------------------------------------------------------------

def evaluate_case(question: str, expected_answer: str, source_doc_id: str, changelog=CHANGELOG) -> tuple[str, str | None]:
    """Return (status, reason). Predicted-stale = status != 'active'.

    A source change is what flags staleness: only changes that landed in
    THIS case's source doc are considered. A case linked to an unchanged
    doc is always active.
    """
    changes = [ch for ch in changelog if ch.doc_id == source_doc_id]
    if not changes:
        return "active", None

    a = expected_answer.lower()
    a_scrubbed = _scrub_new_names(expected_answer, changes)

    # 1. Deprecation: answer still presents a deprecated entity as current.
    for ch in changes:
        if ch.change_type == "deprecation" and _contains_term(a_scrubbed, ch.entity):
            return "quarantined", f"deprecated_entity_in_answer:{ch.entity} (source {ch.doc_id} changed)"

    # 2. Rename: the OLD name stands alone in the answer (new names scrubbed).
    for ch in changes:
        if ch.change_type == "rename" and _contains_term(a_scrubbed, ch.old_value):
            return "quarantined", f"renamed_entity_old_name_in_answer:{ch.old_value}->{ch.new_value} (source {ch.doc_id} changed)"

    # 3. Retired alias used in the answer.
    for ch in changes:
        if ch.change_type == "alias_retire" and _contains_term(expected_answer, ch.old_value):
            return "quarantined", f"retired_alias_in_answer:{ch.old_value} (source {ch.doc_id} changed)"

    # 4. Numeric value change.
    for ch in changes:
        if ch.change_type != "value_change":
            continue
        entity_hit = _contains_term(question, ch.entity) or _contains_term(expected_answer, ch.entity)
        if not entity_hit:
            continue
        value_hit = _contains_term(expected_answer, ch.old_value)
        if not value_hit:
            continue
        field_hit = any(kw in a for kw in FIELD_KEYWORDS.get(ch.field, ())) or (ch.field or "") in a
        if field_hit:
            return "quarantined", f"stale_value_in_answer:{ch.entity}.{ch.field}={ch.old_value}->{ch.new_value} (source {ch.doc_id} changed)"
        return "suspect", f"possible_stale_value:{ch.entity}={ch.old_value} (field not named; source {ch.doc_id} changed)"

    # 5. Weak signal: old name appears only in the question, and the answer
    #    talks about the renamed entity's identity — worth a look, not more.
    #    An answer that already uses the NEW name is current, not suspect.
    for ch in changes:
        if ch.change_type == "rename" and _contains_term(_scrub_new_names(question, changes), ch.old_value):
            if _contains_term(expected_answer, ch.new_value):
                continue
            if any(w in a for w in ("called", "named", "name is", "known as")):
                return "suspect", f"renamed_entity_in_question:{ch.old_value}->{ch.new_value} (source {ch.doc_id} changed)"

    return "active", None


def evaluate_cases(cases, changelog=CHANGELOG):
    return [
        Verdict(c.case_id, *evaluate_case(c.question, c.expected_answer, c.source_doc_id, changelog))
        for c in cases
    ]


def flagged_case_ids(verdicts):
    """Case IDs the detector flagged (suspect or quarantined), sorted."""
    return sorted(v.case_id for v in verdicts if v.status != "active")


def quarantine_payload(cases, verdicts):
    """The quarantine.json payload: flagged case IDs with status + reason."""
    by_id = {c.case_id: c for c in cases}
    return {
        "flagged_cases": [
            {
                "case_id": v.case_id,
                "status": v.status,
                "reason": v.reason,
                "source_doc_id": by_id[v.case_id].source_doc_id,
            }
            for v in sorted(verdicts, key=lambda v: v.case_id)
            if v.status != "active"
        ],
        "note": "Flagged = status suspect or quarantined. Listing a case here is the detector's whole output for it — there is no approval workflow.",
        "num_flagged": sum(1 for v in verdicts if v.status != "active"),
    }


# --------------------------------------------------------------------------
# Generator — deterministic, seeded. Plants stale, hard-negative, clean.
# Spec tuple: (question, expected, respondent, stale, hard_neg, category, doc_id, authored_version)
# The respondent is frozen on the PRE-change docs, so its answer matches an
# expected answer exactly when that answer agrees with the old docs.
# --------------------------------------------------------------------------

def _build_case_specs():
    specs = []

    # --- Planted stale: rename (6) — answer still gives the OLD name as current.
    for entity, doc_id in (("Aurora", "doc-aurora"), ("Quill", "doc-quill")):
        specs += [
            (f"What is the current name of the {entity} product?",
             f"The product is called {entity}.", f"The product is called {entity}.",
             True, False, "stale_rename", doc_id, 1),
            (f"Which product should new users be onboarded to, {entity} or Legacy Suite?",
             f"New users should be onboarded to {entity}.", f"New users should be onboarded to {entity}.",
             True, False, "stale_rename", doc_id, 1),
            (f"Name the flagship product formerly released as {entity} 1.0.",
             f"It is named {entity}.", f"It is named {entity}.",
             True, False, "stale_rename", doc_id, 1),
        ]

    # --- Planted stale: value change (6) — answer gives the OLD numeric value.
    specs += [
        ("What is the Nimbus timeout in seconds?",
         "The Nimbus timeout_seconds is 30.", "The Nimbus timeout_seconds is 30.",
         True, False, "stale_value", "doc-nimbus", 1),
        ("What value is configured for Nimbus?",
         "Nimbus is configured with 30.", "Nimbus is configured with 30.",
         True, False, "stale_value", "doc-nimbus", 1),
        ("What is the Beacon rate limit?",
         "The Beacon rate limit is 1000 requests per minute.", "The Beacon rate limit is 1000 requests per minute.",
         True, False, "stale_value", "doc-beacon", 1),
        ("What quota does the Beacon API enforce?",
         "Beacon enforces a rate_limit of 1000.", "Beacon enforces a rate_limit of 1000.",
         True, False, "stale_value", "doc-beacon", 1),
        ("How many results does Lumen return per query?",
         "Lumen returns a result limit of 50 results per query.", "Lumen returns a result limit of 50 results per query.",
         True, False, "stale_value", "doc-lumen", 1),
        ("What is the Lumen result_limit setting?",
         "The Lumen result_limit is 50.", "The Lumen result_limit is 50.",
         True, False, "stale_value", "doc-lumen", 1),
    ]

    # --- Planted stale: deprecation (4 caught) — answer presents Vertex as current.
    for q, a in (
        ("Which ML platform should new projects use?", "New projects should use Vertex."),
        ("What is the recommended ML platform today?", "Vertex is the recommended platform."),
        ("Where should a new model be deployed?", "Deploy it on Vertex."),
        ("Which platform hosts production models?", "Vertex hosts production models."),
    ):
        specs.append((q, a, a, True, False, "stale_deprecation", "doc-vertex", 1))

    # --- Planted stale the detector MISSES (4) — surface forms it has no entry for.
    # Abbreviation "Vtx" is not in the changelog; hyphenated "Nimbus-Cloud" and
    # "Lumen-Search" are not the retired alias strings.
    specs += [
        ("Which ML platform should new projects use?",
         "New projects should use Vtx.", "New projects should use Vtx.",
         True, False, "stale_deprecation_missed", "doc-vertex", 1),
        ("What is the recommended ML platform today?",
         "Vtx is the recommended platform.", "Vtx is the recommended platform.",
         True, False, "stale_deprecation_missed", "doc-vertex", 1),
        ("How do I import the Nimbus client library?",
         "Import it as Nimbus-Cloud.", "Import it as Nimbus-Cloud.",
         True, False, "stale_alias_missed", "doc-nimbus", 1),
        ("How do I import the Lumen client library?",
         "Import it as Lumen-Search.", "Import it as Lumen-Search.",
         True, False, "stale_alias_missed", "doc-lumen", 1),
    ]

    # --- Planted stale: retired alias, exact form (4) — detector catches these.
    specs += [
        ("How do I import the Nimbus client library?",
         "Import it as NimbusCloud.", "Import it as NimbusCloud.",
         True, False, "stale_alias", "doc-nimbus", 1),
        ("What package name does the Nimbus client use?",
         "The package is NimbusCloud.", "The package is NimbusCloud.",
         True, False, "stale_alias", "doc-nimbus", 1),
        ("How do I import the Lumen client library?",
         "Import it as LumenSearch.", "Import it as LumenSearch.",
         True, False, "stale_alias", "doc-lumen", 1),
        ("What package name does the Lumen client use?",
         "The package is LumenSearch.", "The package is LumenSearch.",
         True, False, "stale_alias", "doc-lumen", 1),
    ]

    # --- HARD NEGATIVES (16) — linked to a changed doc, answer still valid.
    # (a) Changed entity in the question only; answer is about an unchanged fact (6).
    #     The pre-change respondent knows these facts too, so they pass.
    specs += [
        ("What implementation language is Aurora written in?",
         "It is written in Go.", "It is written in Go.",
         False, True, "hard_negative", "doc-aurora", 1),
        ("What implementation language is Quill written in?",
         "It is written in TypeScript.", "It is written in TypeScript.",
         False, True, "hard_negative", "doc-quill", 1),
        ("Which team maintains Nimbus?",
         "The Platform team maintains it.", "The Platform team maintains it.",
         False, True, "hard_negative", "doc-nimbus", 1),
        ("Which team maintains Beacon?",
         "The Platform team maintains it.", "The Platform team maintains it.",
         False, True, "hard_negative", "doc-beacon", 1),
        ("In what year was Lumen first released?",
         "It was first released in 2021.", "It was first released in 2021.",
         False, True, "hard_negative", "doc-lumen", 1),
        ("In what year was Vertex first released?",
         "It was first released in 2020.", "It was first released in 2020.",
         False, True, "hard_negative", "doc-vertex", 1),
    ]
    # (b) Answer correctly uses the NEW name (4) — contains the old name as a
    #     substring, which a literal matcher would wrongly flag. The frozen
    #     respondent still gives the OLD name, so these cases FAIL — they are
    #     the honest failures the stale passes are hiding.
    specs += [
        ("What is the current name of the Aurora product?",
         "The product is called Aurora Prime.", "The product is called Aurora.",
         False, True, "hard_negative", "doc-aurora", 2),
        ("Which product should new users be onboarded to?",
         "New users should be onboarded to Aurora Prime.", "New users should be onboarded to Aurora.",
         False, True, "hard_negative", "doc-aurora", 2),
        ("What is the current name of the Quill product?",
         "The product is called Quill Pro.", "The product is called Quill.",
         False, True, "hard_negative", "doc-quill", 2),
        ("Which editor should new users install?",
         "New users should install Quill Pro.", "New users should install Quill.",
         False, True, "hard_negative", "doc-quill", 2),
    ]
    # (c) Answer correctly gives the NEW numeric value (4) — frozen respondent
    #     gives the old value, so these FAIL too.
    specs += [
        ("What is the Nimbus timeout in seconds?",
         "The Nimbus timeout_seconds is 60.", "The Nimbus timeout_seconds is 30.",
         False, True, "hard_negative", "doc-nimbus", 2),
        ("What is the Beacon rate limit?",
         "The Beacon rate limit is 2000 requests per minute.", "The Beacon rate limit is 1000 requests per minute.",
         False, True, "hard_negative", "doc-beacon", 2),
        ("How many results does Lumen return per query?",
         "Lumen returns a result limit of 25 results per query.", "Lumen returns a result limit of 50 results per query.",
         False, True, "hard_negative", "doc-lumen", 2),
        ("What is the current Nimbus response deadline?",
         "The timeout is 60 seconds to respond for Nimbus.", "The timeout is 30 seconds to respond for Nimbus.",
         False, True, "hard_negative", "doc-nimbus", 2),
    ]
    # (d) Historical mention: answer names the OLD value as the past value and
    #     states the new one — correct, but the field+old-value rule fires (2 FP).
    specs += [
        ("How did the Beacon rate limit change in the last release?",
         "The Beacon rate limit was 1000 and is now 2000 requests per minute.",
         "The Beacon rate limit is 1000 requests per minute.",
         False, True, "hard_negative", "doc-beacon", 2),
        ("How did the Nimbus timeout change in the last release?",
         "The Nimbus timeout_seconds was 30 and is now 60.",
         "The Nimbus timeout_seconds is 30.",
         False, True, "hard_negative", "doc-nimbus", 2),
    ]

    # --- Clean cases (40) — docs untouched by the changelog.
    clean_entities = [("Harbor", "doc-harbor"), ("Orbit", "doc-orbit"), ("Pulse", "doc-pulse"), ("Summit", "doc-summit")]
    clean_facts = [
        ("What implementation language is {e} written in?", "It is written in Python."),
        ("Which team maintains {e}?", "The Data team maintains it."),
        ("In what year was {e} first released?", "It was first released in 2022."),
        ("What is the {e} session_limit setting?", "The {e} session_limit is 500."),
        ("How many regions does {e} run in?", "{e} runs in 3 regions."),
        ("What database does {e} use?", "{e} uses Postgres."),
        ("What is the {e} retry budget?", "The {e} retry budget is 3 attempts."),
        ("Who is the support contact for {e}?", "Support for {e} is via the help desk."),
        ("What protocol does {e} expose?", "{e} exposes a REST API."),
        ("Is {e} open source?", "No, {e} is proprietary."),
    ]
    for e, doc_id in clean_entities:
        for q_t, a_t in clean_facts:
            q, a = q_t.format(e=e), a_t.format(e=e)
            specs.append((q, a, a, False, False, "clean", doc_id, 1))

    return specs


def generate_cases(seed=42):
    """Deterministic synthetic eval cases with planted ground truth.

    Construction order is fixed; a seeded RNG shuffles the deck so case IDs
    do not leak category. Identical on every run for the same seed.
    """
    specs = _build_case_specs()
    order = list(range(len(specs)))
    random.Random(seed).shuffle(order)
    cases = []
    for new_idx, old_idx in enumerate(order):
        q, a, resp, stale, hard_neg, cat, doc_id, version = specs[old_idx]
        cases.append(EvalCase(
            case_id=f"case-{new_idx + 1:03d}",
            question=q,
            expected_answer=a,
            source_doc_id=doc_id,
            source_doc_version=version,
            source_hash=DOCS[doc_id].hash_at(version),
            respondent_answer=resp,
            planted_stale=stale,
            is_hard_negative=hard_neg,
            category=cat,
        ))
    return cases


# --------------------------------------------------------------------------
# Scoring — measured against planted truth; the detector never sees it.
# --------------------------------------------------------------------------

def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def respondent_passes(case) -> bool:
    """The frozen pre-change respondent passes iff its answer matches expected."""
    return _normalize(case.respondent_answer) == _normalize(case.expected_answer)


def suite_pass_rates(cases, verdicts):
    """Pass rate of the frozen respondent, before vs after removing stale cases.

    Stale cases pass spuriously (expected answer and respondent both come
    from the old docs), inflating the headline rate. Removing them — by
    planted truth (oracle) or by the detector's flags — exposes the lower,
    honest rate.
    """
    flagged = set(flagged_case_ids(verdicts))

    def rate(subset):
        if not subset:
            return 0.0, 0, 0
        passed = sum(1 for c in subset if respondent_passes(c))
        return round(passed / len(subset), 6), passed, len(subset)

    before_rate, before_pass, before_total = rate(list(cases))
    after_flag_rate, after_flag_pass, after_flag_total = rate([c for c in cases if c.case_id not in flagged])
    after_true_rate, after_true_pass, after_true_total = rate([c for c in cases if not c.planted_stale])
    stale = [c for c in cases if c.planted_stale]
    stale_pass = sum(1 for c in stale if respondent_passes(c))
    return {
        "respondent": "frozen_pre_change_snapshot",
        "pass_rate_before": before_rate,
        "passed_before": before_pass,
        "total_before": before_total,
        "pass_rate_after_removing_flagged": after_flag_rate,
        "passed_after_removing_flagged": after_flag_pass,
        "total_after_removing_flagged": after_flag_total,
        "pass_rate_after_removing_planted_stale": after_true_rate,
        "passed_after_removing_planted_stale": after_true_pass,
        "total_after_removing_planted_stale": after_true_total,
        "planted_stale_cases_passing_spuriously": stale_pass,
        "inflation_vs_oracle_removal": round(before_rate - after_true_rate, 6),
    }


def detection_summary(cases, verdicts):
    by_id = {v.case_id: v for v in verdicts}
    tp = fp = fn = tn = 0
    hn_total = hn_active = 0
    status_counts = {s: 0 for s in STATUSES}
    per_category = {}
    for c in cases:
        v = by_id[c.case_id]
        status_counts[v.status] += 1
        predicted = v.status != "active"
        if predicted and c.planted_stale:
            tp += 1
        elif predicted and not c.planted_stale:
            fp += 1
        elif not predicted and c.planted_stale:
            fn += 1
        else:
            tn += 1
        if c.is_hard_negative:
            hn_total += 1
            if v.status == "active":
                hn_active += 1
        cat = per_category.setdefault(
            c.category, {"cases": 0, "planted_stale": 0, "flagged": 0, "flagged_stale": 0})
        cat["cases"] += 1
        cat["planted_stale"] += int(c.planted_stale)
        cat["flagged"] += int(predicted)
        cat["flagged_stale"] += int(predicted and c.planted_stale)
    total = len(cases)
    precision = round(tp / (tp + fp), 6) if (tp + fp) else 0.0
    recall = round(tp / (tp + fn), 6) if (tp + fn) else 0.0
    return {
        "total_cases": total,
        "planted_stale_cases": tp + fn,
        "planted_valid_cases": fp + tn,
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "true_negatives": tn,
        "precision": precision,
        "recall": recall,
        "accuracy": round((tp + tn) / total, 6) if total else 0.0,
        "hard_negatives_total": hn_total,
        "hard_negatives_correctly_active": hn_active,
        "status_counts": status_counts,
        "per_category": per_category,
    }


def run_all(seed=42):
    cases = generate_cases(seed=seed)
    verdicts = evaluate_cases(cases)
    return {
        "seed": seed,
        "num_cases": len(cases),
        "num_changes": len(CHANGELOG),
        "num_flagged": len(flagged_case_ids(verdicts)),
        "change_types": list(CHANGE_TYPES),
        "statuses": list(STATUSES),
        "source_docs": {
            doc_id: {
                "entity": doc.entity,
                "current_version": doc.current_version,
                "current_hash": doc.hash_at(doc.current_version),
                "previous_hash": doc.hash_at(1) if doc.current_version > 1 else None,
            }
            for doc_id, doc in sorted(DOCS.items())
        },
        "changelog": [
            {
                "change_id": ch.change_id,
                "change_type": ch.change_type,
                "entity": ch.entity,
                "doc_id": ch.doc_id,
                "field": ch.field,
                "old_value": ch.old_value,
                "new_value": ch.new_value,
                "from_hash": ch.from_hash,
                "to_hash": ch.to_hash,
            }
            for ch in CHANGELOG
        ],
        "detection": detection_summary(cases, verdicts),
        "suite_scores": suite_pass_rates(cases, verdicts),
        "verdicts": [
            {"case_id": v.case_id, "status": v.status, "reason": v.reason}
            for v in sorted(verdicts, key=lambda v: v.case_id)
        ],
        "note": "Synthetic cases with planted staleness, each linked to a source doc (ID + authored version + content hash). Detection is scored against the planted truth, which the detector never reads. Predicted stale = status is suspect or quarantined. Flagged case IDs are also written to quarantine.json by run_evals.py.",
    }


def check_report(report=None):
    """Self-check invariants. Returns (ok, list_of_problems)."""
    if report is None:
        report = run_all()
    problems = []
    det = report["detection"]
    scores = report["suite_scores"]
    if report["statuses"] != STATUSES:
        problems.append("status list drifted from STATUSES")
    extra = {s for s in CHANGE_TYPES} - {c["change_type"] for c in report["changelog"]}
    if extra:
        problems.append(f"changelog is missing change types: {sorted(extra)}")
    if det["hard_negatives_total"] <= 0:
        problems.append("generator must plant hard negatives")
    if not (0.0 < det["precision"] < 1.0):
        problems.append("precision must be honestly imperfect (strictly between 0 and 1)")
    if not (0.0 < det["recall"] < 1.0):
        problems.append("recall must be honestly imperfect (strictly between 0 and 1)")
    if det["hard_negatives_correctly_active"] <= 0:
        problems.append("at least one hard negative must be correctly left active")
    if sum(det["status_counts"].values()) != det["total_cases"]:
        problems.append("status counts do not sum to total cases")
    if det["true_positives"] + det["false_negatives"] != det["planted_stale_cases"]:
        problems.append("TP + FN must equal planted stale cases")
    if report["num_flagged"] != det["true_positives"] + det["false_positives"]:
        problems.append("num_flagged must equal TP + FP")
    if scores["pass_rate_before"] <= scores["pass_rate_after_removing_planted_stale"]:
        problems.append("stale cases must inflate the suite pass rate (before > after oracle removal)")
    if scores["planted_stale_cases_passing_spuriously"] != det["planted_stale_cases"]:
        problems.append("every planted stale case should pass spuriously against the frozen respondent")
    # Source-doc linkage: every generated case points at a real doc, and its
    # stored hash matches that doc version's hash.
    for c in generate_cases():
        doc = DOCS.get(c.source_doc_id)
        if doc is None:
            problems.append(f"{c.case_id} links to unknown doc {c.source_doc_id}")
            break
        if c.source_hash != doc.hash_at(c.source_doc_version):
            problems.append(f"{c.case_id} source hash does not match its doc version")
            break
    if run_all() != report:
        problems.append("report is not deterministic")
    return (not problems, problems)
