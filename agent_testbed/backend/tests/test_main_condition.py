"""Fix 19 (2026-12-03): the main condition. From the record's Conditions
section: what a doctor recorded, else the health history, else none; the
doctor can change it. Every exercise's why starts with it: the AI's checked
part, else our research line, else "safe for it, but not aimed at it"."""
import pytest

from agent.draft import (NOT_AIMED, AIDraft, AIPick, AIPoint, AIWhyPart, build_draft, main_text, patient_for_ai,
                         why_parts)
from store import main_condition as main_store

P1 = {"age": 57, "sex": "MALE", "bmi": 31.2}
PICKS = ("walk", "sit_to_stand", "wall_pushup", "single_leg_stand", "slow_breathing")
BP_HISTORY = {"code": "bp_controlled", "name": "BP above target", "evidence": ['health history: "hypertension"',
                                                                             'visit 2026-10-27, diagnosis: "Htn"']}
OBESITY = {"code": "obesity", "name": "Obesity", "evidence": ['BMI measured 2026-10-27: "BMI 31.2"']}
TINEA = {"code": "skin_fungal", "name": "Fungal skin infection (tinea)",
         "evidence": ['visit 2026-10-27, diagnosis: "Tinea"']}
ASTHMA_DR = {"code": "asthma_controlled", "name": "Asthma", "evidence": ['doctor recorded: "Asthma"',
                                                                       'health history: "asthma"']}
DIABETES_DR = {"code": "diabetes_controlled", "name": "Diabetes", "evidence": ['doctor recorded: "Diabetes Mellitus"']}
BP_DR = {"code": "bp_controlled", "name": "BP under control", "evidence": ['doctor recorded: "Hypertension"']}
KNEE = {"code": "arthritis_knee", "name": "Knee pain", "evidence": ['visit 2026-10-07, diagnosis: "OA knee"']}


def assessment(conditions):
    return {"id": "a1", "codes": [c["code"] for c in conditions], "conditions": conditions,
            "severity": "moderate", "severe_reasons": [], "problem": "x", "body_area": "general", "concerns": [],
            "readings": {"bp": {"sys": 138.0, "dia": 90.0, "date": "2026-10-27", "count": 3, "from": "2026-09-17"},
                         "bmi": {"value": 31.2, "date": "2026-10-27"}}}


# ── Where a condition comes from ────────────────────────────────────────────

@pytest.mark.parametrize("line, kind", [('doctor recorded: "Asthma"', "doctor recorded"),
                                        ('recorded conditions, name: "Asthma"', "doctor recorded"),
                                        ('health history: "hypertension"', "health history"),
                                        ('visit 2026-10-27, diagnosis: "Tinea"', None),
                                        ('BMI measured 2026-10-27: "BMI 31.2"', None)])
def test_source(line, kind):
    assert main_store.source({"evidence": [line]}) == kind


def test_p1_bp_from_the_health_history():
    a = assessment([BP_HISTORY, OBESITY, TINEA])
    assert main_store.from_record(a, a["codes"]) == (["bp_controlled"], "health history")


def test_doctor_recorded_wins_over_the_health_history():
    a = assessment([BP_HISTORY, ASTHMA_DR, TINEA])
    assert main_store.from_record(a, a["codes"]) == (["asthma_controlled"], "doctor recorded")


def test_several_doctor_recorded_are_all_main():
    a = assessment([BP_DR, DIABETES_DR, OBESITY])
    assert main_store.from_record(a, a["codes"]) == (["bp_controlled", "diabetes_controlled"], "doctor recorded")


def test_nothing_in_the_conditions_section_means_no_main():
    a = assessment([KNEE, TINEA])
    assert main_store.from_record(a, a["codes"]) == ([], None)


# ── The doctor's choice ─────────────────────────────────────────────────────

def test_no_choice_the_records(db):
    a = assessment([BP_HISTORY, OBESITY, TINEA])
    assert main_store.choose(db, "p1", a, a["codes"]) == {"codes": ["bp_controlled"], "by": "health history",
                                                          "at": None, "note": None}


def test_the_doctors_choice_wins_and_empty_goes_back(db):
    a = assessment([BP_HISTORY, OBESITY, TINEA])
    main_store.set_main(db, "p1", ["obesity"], "d1")
    m = main_store.choose(db, "p1", a, a["codes"])
    assert m["codes"] == ["obesity"] and m["by"] == "d1" and main_store.by_doctor(m)
    main_store.set_main(db, "p1", [], "d1")
    assert main_store.choose(db, "p1", a, a["codes"])["codes"] == ["bp_controlled"]


def test_a_crossed_out_choice_goes_back_to_the_record_and_says_so(db):
    a = assessment([BP_HISTORY, OBESITY, TINEA])
    main_store.set_main(db, "p1", ["skin_fungal"], "d1")
    m = main_store.choose(db, "p1", a, ["bp_controlled", "obesity"])  # tinea crossed out
    assert m["codes"] == ["bp_controlled"] and m["note"] == "the doctor's choice is no longer active"


def test_a_refer_condition_cant_be_main(db):
    with pytest.raises(ValueError):
        main_store.set_main(db, "p1", ["high_bp"], "d1")


def test_other_patients_are_not_affected(db):
    main_store.set_main(db, "p1", ["obesity"], "d1")
    a = assessment([BP_HISTORY, OBESITY])
    assert main_store.choose(db, "p2", a, a["codes"])["codes"] == ["bp_controlled"]


# ── The why under each exercise ─────────────────────────────────────────────

LABELS = {"bp_controlled": "BP", "obesity": "Weight"}
WALK = {"activity_type": "walk", "benefit_by_code": {"bp_controlled": "walking lowers resting BP by about 4-5 mmHg",
                                                     "obesity": "walking-type exercise lowers belly fat"}}
ONE_LEG = {"activity_type": "single_leg_stand", "benefit_by_code": {}}
CODES = ["bp_controlled", "obesity"]


def test_the_ais_checked_part_for_the_main_condition_comes_first():
    parts = [AIWhyPart(condition="obesity", text="burns energy"),
             AIWhyPart(condition="bp_controlled", text="lowers resting BP about 4-5 mmHg")]
    assert why_parts(WALK, parts, CODES, LABELS, main=["bp_controlled"]) == \
        ["BP: lowers resting BP about 4-5 mmHg", "Weight: burns energy"]


def test_no_ai_part_for_the_main_condition_our_research_line():
    parts = [AIWhyPart(condition="obesity", text="burns energy")]
    assert why_parts(WALK, parts, CODES, LABELS, main=["bp_controlled"])[0] == \
        "BP: walking lowers resting BP by about 4-5 mmHg"


def test_no_research_line_the_fixed_line_and_the_ais_part_is_dropped():
    """6959e408, 2 Dec: "BP: gentle balance work alongside walking" on Standing on One Leg."""
    parts = [AIWhyPart(condition="bp_controlled", text="gentle balance work alongside walking"),
             AIWhyPart(condition="obesity", text="steadier on the feet")]
    assert why_parts(ONE_LEG, parts, CODES, LABELS, main=["bp_controlled"]) == \
        [NOT_AIMED.format(label="BP")]  # fix 21: no obesity line for it either
    assert NOT_AIMED.format(label="BP") == "BP: safe for it, but not aimed at it"


def test_age_reason_for_balance():
    """Fix 22 C: at 60+ a balance exercise with no main-condition line gets the age reason, first."""
    one_leg = {**ONE_LEG, "exercise_type": "balance"}
    age = "Age 66: balance work is advised for older adults, to lower the risk of falls"
    assert why_parts(one_leg, [], CODES, LABELS, main=["bp_controlled"], age=66) == [age]
    assert why_parts(one_leg, [], CODES, LABELS, age=63) == [age.replace("66", "63")]  # no main condition
    assert why_parts(one_leg, [], CODES, LABELS, main=["bp_controlled"], age=57) == [NOT_AIMED.format(label="BP")]
    assert why_parts(one_leg, [], CODES, LABELS, main=["bp_controlled"]) == [NOT_AIMED.format(label="BP")]  # age unknown
    # a main condition with a balance line of its own (diabetes, 60+) keeps that line
    sugar = {**one_leg, "benefit_by_code": {"diabetes_controlled": "balance training for older people"}}
    assert why_parts(sugar, [], ["diabetes_controlled"], {"diabetes_controlled": "Sugar"},
                     main=["diabetes_controlled"], age=66) == ["Sugar: balance training for older people"]
    # not a balance exercise: unchanged
    assert why_parts(ONE_LEG, [], CODES, LABELS, main=["bp_controlled"], age=66) == [NOT_AIMED.format(label="BP")]


def test_no_main_condition_only_research_backed_parts():
    """Fix 21: with no main condition, a part with no research line is still dropped."""
    assert why_parts(ONE_LEG, [AIWhyPart(condition="obesity", text="steadier on the feet")], CODES, LABELS) == []
    assert why_parts(WALK, [AIWhyPart(condition="obesity", text="lowers belly fat")], CODES, LABELS) == \
        ["Weight: lowers belly fat"]


# ── The whole draft (P1) ────────────────────────────────────────────────────

def ai(seen, picks=PICKS):
    def ask(_a, patient, _allowed, _facts=None):
        seen["patient"] = patient
        return AIDraft(exercises=[AIPick(activity_type=k, parts=[
                           AIWhyPart(condition="bp_controlled", text="gentle balance work alongside walking"
                                     if k == "single_leg_stand" else "lowers resting BP about 4-5 mmHg"),
                           AIWhyPart(condition="obesity", text="supports weight loss")]) for k in picks],
                       instructions="Go slowly.",
                       points=[AIPoint(condition="obesity", text="walking and strength build daily activity"),
                               AIPoint(condition="bp_controlled", text="walking, strength and breathing chosen")])
    return ask


P1_PICKS = ("walk", "sit_to_stand", "wall_pushup", "standing_hip_abduction", "slow_breathing")  # fix 20: 57, BP main


def test_p1_every_exercise_starts_with_bp(db):
    seen = {}
    p = build_draft(db, "p1", assessment([BP_HISTORY, OBESITY, TINEA]), P1, ask_ai=ai(seen, P1_PICKS))
    assert p.source == "ai", p.reason
    whys = {e["activity_type"]: e["why"] for e in p.exercises}
    assert all(w.startswith("BP: ") for w in whys.values()), whys
    assert "safe for it, but not aimed at it" not in " ".join(whys.values())  # fix 20: every exercise is a BP one
    # saved with the draft, said in "Why this draft", main point first
    assert p.main_condition == {"codes": ["bp_controlled"], "by": "health history", "at": None, "note": None}
    lines = p.reason.splitlines()
    assert lines[1] == "Main condition: BP above target (from the health history; you can change it below)."
    assert lines[2] == ("No balance exercise: under 60, and BP above target is the main condition; Side Leg Raise "
                        "added for it instead. Add a balance exercise if you want one.")
    assert lines[3].startswith("- BP above target:") and lines[4].startswith("- Obesity:")
    # the AI is told which condition is main, on the condition itself
    about = patient_for_ai(assessment([BP_HISTORY, OBESITY, TINEA]), seen["patient"])
    assert {c["code"]: c.get("main") for c in about["conditions"]} == \
        {"bp_controlled": True, "obesity": None, "skin_fungal": None}
    assert "main" not in about


def test_rules_draft_starts_with_the_main_condition_too(db):
    def down(*_args):
        raise TimeoutError("no answer")
    p = build_draft(db, "p1", assessment([BP_HISTORY, OBESITY, TINEA]), P1, ask_ai=down)
    assert p.source == "rules"
    assert all(e["why"].startswith("BP: ") for e in p.exercises), [e["why"] for e in p.exercises]


def test_main_text():
    names = {"bp_controlled": "BP above target (138/90)", "diabetes_controlled": "Diabetes"}
    assert main_text({"codes": ["bp_controlled", "diabetes_controlled"], "by": "doctor recorded", "note": None},
                     names) == "Main conditions: BP above target, Diabetes (recorded by a doctor; you can change it below)."
    assert main_text({"codes": ["bp_controlled"], "by": "d1", "note": None}, names) == \
        "Main condition: BP above target (chosen by a doctor; you can change it below)."
    assert main_text({"codes": [], "by": "none", "note": None}, names).startswith("No main condition:")


def test_at_60_plus_balance_stays_with_the_age_reason(db):
    """Fix 20: 63 with BP as main: the balance place stays; fix 22 C: its why gives the age reason
    instead of "BP: safe for it, but not aimed at it"; the made-up BP part dropped."""
    p = build_draft(db, "p1", assessment([BP_HISTORY, OBESITY, TINEA]), {**P1, "age": 63}, ask_ai=ai({}))
    assert p.source == "ai", p.reason
    whys = {e["activity_type"]: e["why"] for e in p.exercises}
    assert whys["single_leg_stand"] == "Age 63: balance work is advised for older adults, to lower the risk of falls"
    assert "gentle balance work" not in " ".join(whys.values())
    assert "No balance exercise" not in p.reason
