"""Fix 16, diabetes card follow-ups (2026-11-30).

Item 8: diabetes complication wordings had no alias (research/DIABETES.md §4).
"Diabetic foot ulcer" matched only "diabetic", so the patient could count as
sugar under control and get an AI draft. Now foot ulcer, diabetic foot,
gangrene and retinopathy are `diabetes_complication` (refer), and DPN and
burning feet are `neurological` (refer, like neuropathy): a doctor writes
the plan. Bare "DR" is left out on purpose: it also means doctor."""
from datetime import date

import pytest

from agent.conditions import load_reference, rule_findings
from agent.routing import finalize
from store.models import ConditionAlias, WarningComplaint
from store.seed import _aliases, _from_csv, _rows, time_windows

TODAY = date(2026, 11, 30)
SUGAR_OK = {"sugar_mg_dl": 120}


@pytest.fixture
def ref(db):
    ref = load_reference(db)
    ref.aliases = [ConditionAlias(**a) for a in _aliases(_from_csv()[0])]
    ref.warnings = [WarningComplaint(phrase=r["phrase"].strip().lower(), label=r["label"])
                    for r in _rows("warning_complaints.csv")]
    ref.windows = {(w["what"], w["counts_from"]): w["days"] for w in time_windows(_from_csv()[0])}
    return ref


def context(diagnosis=None, complaint=None, day="2026-11-20", vitals=None, labs=()):
    """labs: extra dated records, e.g. {"date": ..., "hba1c": 7.6} (an HbA1c from a lab report)."""
    visit = {"date": day, "diagnosis_provisional": diagnosis, "complaint": complaint,
             "vitals": SUGAR_OK if vitals is None else vitals}
    vitals_recent = sorted([{"date": day, **visit["vitals"]}, *labs], key=lambda v: v["date"], reverse=True)
    return {"visits": [visit], "vitals_recent": vitals_recent, "vital_flags": [], "alerts": {"emergencies": []},
            "conditions": {"doctor_recorded": [], "long_term_conditions": [], "health_history": []},
            "body": {"bmi": None, "measured_on": None}, "patient": {"age": 50}}


def codes(ref, **kw):
    return {f.code for f in rule_findings(context(**kw), ref, TODAY).findings}


def test_the_complication_condition_is_refer(ref):
    assert ref.conditions["diabetes_complication"]["bucket"] == "refer"


@pytest.mark.parametrize("text, expected", [
    ("Diabetic foot ulcer", {"diabetes_any", "diabetes_complication"}),  # diabetes is kept, not hidden by "diabetic foot"
    ("T2DM with diabetic foot", {"diabetes_any", "diabetes_complication"}),
    ("DM, foot ulcer left", {"diabetes_any", "diabetes_complication"}),
    ("Ulcer foot", {"diabetes_complication"}),
    ("Dry gangrene right toe", {"diabetes_complication"}),
    ("Gangrenous toe", {"diabetes_complication"}),
    ("Diabetic retinopathy", {"diabetes_any", "diabetes_complication"}),
    ("DM with NPDR", {"diabetes_any", "diabetes_complication"}),
    ("PDR both eyes", {"diabetes_complication"}),
    ("T2DM, DPN", {"diabetes_any", "neurological"}),
    ("Burning feet", {"neurological"}),
    ("Diabetic neuropathy", {"diabetes_any", "neurological"}),  # already worked
])
def test_complication_wordings_are_found(ref, text, expected):
    assert codes(ref, diagnosis=text) == expected


@pytest.mark.parametrize("text", ["DR advised rest", "Dr. review in 2 weeks", "Diabetes"])
def test_dr_and_plain_diabetes_are_no_complication(ref, text):
    found = codes(ref, diagnosis=text)
    assert "diabetes_complication" not in found and "neurological" not in found


def test_burning_feet_in_a_complaint_counts_too(ref):
    assert "neurological" in codes(ref, complaint="burning feet since 1 month")


@pytest.mark.parametrize("text", ["Diabetic foot ulcer", "Diabetic retinopathy", "T2DM, DPN", "Burning feet"])
def test_a_complication_means_a_doctor_writes_the_plan(ref, text):
    ctx = context(diagnosis=text)
    out = finalize(ctx, ref, rule_findings(ctx, ref, TODAY), {"severity": "mild", "problem": "diabetes"}, [])
    assert out["severity"] == "severe"
    assert "diabetes_complication" in out["codes"] or "neurological" in out["codes"]


# ── Item 9: blurred vision (option D, 2026-11-30) ───────────────────────────
# A diabetic with blurred vision: a doctor writes the plan (high sugar or eye
# damage). Anyone else: a concern for the doctor, asked before approving.

def assess_text(ref, diagnosis, complaint):
    ctx = context(diagnosis=diagnosis, complaint=complaint)
    return finalize(ctx, ref, rule_findings(ctx, ref, TODAY), {"severity": "mild", "problem": "diabetes"}, [])


@pytest.mark.parametrize("complaint", ["Blurred vision since 1 week", "blurr vission", "Blurring of vision",
                                       "vision blurry", "c/o blur vision both eyes"])
def test_blurred_vision_is_a_warning(ref, complaint):
    found = rule_findings(context(complaint=complaint), ref, TODAY).warnings
    assert [w["label"] for w in found] == ["Blurred vision"]


@pytest.mark.parametrize("diagnosis", ["T2DM", "Uncontrolled DM", "Diabetic foot ulcer"])
def test_blurred_vision_with_diabetes_stops_the_ai_draft(ref, diagnosis):
    out = assess_text(ref, diagnosis, "blurr vission")
    assert out["severity"] == "severe"
    assert any(r.startswith("Blurred vision in the complaint") for r in out["severe_reasons"])


@pytest.mark.parametrize("diagnosis", [None, "HTN", "Pre diabetes"])
def test_blurred_vision_without_diabetes_is_a_concern(ref, diagnosis):
    out = assess_text(ref, diagnosis, "Blurred vision")
    assert not any("Blurred vision" in r for r in out["severe_reasons"])
    assert any(c.startswith("Blurred vision in the complaint") and "please ask about it" in c.lower()
               for c in out["concerns"])


def test_old_blurred_vision_is_not_counted(ref):
    ctx = context(diagnosis="T2DM", complaint="blurr vission", day="2026-05-19")  # bd8b445c: past 6 months
    assert rule_findings(ctx, ref, TODAY).warnings == []


# ── Item 10: an HbA1c shows in the diabetes name and evidence (option A) ────
# Wording only: no sugar reading but an HbA1c within 90 days → the name and
# evidence show the HbA1c instead of only "no recent sugar reading". No rule
# changes: the decision stays "diabetes_controlled".

def diabetes(ref, labs=(), vitals=None):
    ctx = context(diagnosis="T2DM", vitals={} if vitals is None else vitals, labs=labs)
    out = finalize(ctx, ref, rule_findings(ctx, ref, TODAY), {"severity": "mild", "problem": "diabetes"}, [], TODAY)
    return out, next(c for c in out["conditions"] if c["code"].startswith("diabetes"))


def test_a_recent_hba1c_shows_in_the_name_and_evidence(ref):
    out, dm = diabetes(ref, labs=[{"date": "2026-10-01", "hba1c": 7.6}])
    assert dm["code"] == "diabetes_controlled"
    assert dm["name"] == "Diabetes, HbA1c 7.6% on 2026-10-01 (no recent sugar reading)"
    assert any("HbA1c 7.6% on 2026-10-01 (lab report, within 90 days)" in e for e in dm["evidence"])


def test_an_old_hba1c_is_mentioned_as_too_old(ref):
    """016e4c77: an HbA1c in a lab report, older than 90 days."""
    out, dm = diabetes(ref, labs=[{"date": "2026-06-01", "hba1c": 7.6}])
    assert dm["name"] == "Diabetes, control not known (no recent sugar reading)"
    assert any("HbA1c 7.6% on 2026-06-01 is older than its 90-day window" in e for e in dm["evidence"])


def test_no_hba1c_keeps_the_old_name(ref):
    out, dm = diabetes(ref)
    assert dm["name"] == "Diabetes, control not known (no recent sugar reading)"
    assert not any("HbA1c" in e for e in dm["evidence"])


def test_with_a_sugar_reading_the_hba1c_is_only_added_to_the_evidence(ref):
    out, dm = diabetes(ref, vitals=SUGAR_OK, labs=[{"date": "2026-10-01", "hba1c": 7.6}])
    assert dm["name"] == "Sugar under control"
    assert any("HbA1c 7.6%" in e for e in dm["evidence"])


def test_the_hba1c_never_changes_the_decision(ref):
    """A high HbA1c is limited by the reading rule (10%+: no vigorous), not by sending to a doctor."""
    out, dm = diabetes(ref, labs=[{"date": "2026-10-01", "hba1c": 11.2}])
    assert dm["code"] == "diabetes_controlled" and out["severity"] != "severe"


# ── Item 11: the rules draft uses the decided names (2026-11-30) ────────────
# When the AI is down, the rules draft's reason said "Sugar under control"
# (the condition's plain name) for a diabetic whose sugar is not known.

from agent.draft import build_draft  # noqa: E402
from tests.test_draft import PATIENT, ai_down  # noqa: E402


def rules_reason(db, conditions):
    a = {"id": "a1", "codes": [c["code"] for c in conditions], "severity": "moderate", "severe_reasons": [],
         "problem": "diabetes", "body_area": "general", "concerns": [], "conditions": conditions}
    p = build_draft(db, "p1", a, PATIENT, ask_ai=ai_down)
    assert p.source == "rules"
    return p.reason


def test_rules_draft_says_control_not_known(db):
    reason = rules_reason(db, [{"code": "diabetes_controlled",
                                "name": "Diabetes, control not known (no recent sugar reading)"}])
    assert "This draft is for: Diabetes, control not known (no recent sugar reading)." in reason
    assert "Sugar under control" not in reason


def test_rules_draft_says_bp_above_target(db):
    reason = rules_reason(db, [{"code": "bp_controlled", "name": "BP above target (average 138/90 of 3 readings)"},
                               {"code": "obesity", "name": "Obesity"}])
    assert "This draft is for: BP above target (average 138/90 of 3 readings), Obesity." in reason
    assert "BP under control" not in reason


def test_a_code_with_no_decided_name_keeps_its_plain_name(db):
    reason = rules_reason(db, [{"code": "diabetes_controlled", "name": ""}])
    assert "This draft is for: Sugar under control." in reason


# ── TEST_RUN_2026-11-30 item 3: the refer reason names what triggered it ────

def refer_reasons(ref, *visits):
    ctx = context()
    ctx["visits"] = [{"date": d, "diagnosis_provisional": dx, "complaint": None, "vitals": {}} for d, dx in visits]
    ctx["vitals_recent"] = []
    out = finalize(ctx, ref, rule_findings(ctx, ref, TODAY), {"severity": "mild", "problem": "x"}, [], TODAY)
    return [r for r in out["severe_reasons"] if "needs a doctor" in r]


def test_the_refer_reason_quotes_the_record_without_the_code(ref):
    """03cf014c (P4): "Vertigo and Generalised weakness" on 28 Oct."""
    (reason,) = refer_reasons(ref, ("2026-10-28", "Vertigo and Generalised weakness"))
    assert reason == ('Something else / not listed needs a doctor: '
                      'visit 2026-10-28, diagnosis: "Vertigo and Generalised weakness"')
    assert "other_unlisted" not in reason


def test_more_evidence_is_counted_not_listed(ref):
    (reason,) = refer_reasons(ref, ("2026-11-10", "Gangrene toe"), ("2026-10-01", "Diabetic foot ulcer"))
    assert reason.startswith("Diabetes complication (feet or eyes) needs a doctor: visit 2026-11-10")
    assert reason.endswith("(and 1 more)")
