"""Fix 15 (decided 2026-11-21): ability questions, repeat BP, the AI's
"severe" needs a quoted reason, the screening note shown once, the
armrest cue for everyone."""
from sqlalchemy import select

from agent.assess import AIAssessment, SevereReason, checked_severe
from agent.draft import build_draft, patient_for_ai
from store.models import SafetyRule
from tests.test_draft import ai_picking, assessment

WALK_10 = "Can they walk 10 minutes without stopping?"
FLOOR = "Can they get down to the floor and up again on their own?"


def asks(db, codes, age=45, bmi=24.0, readings=None):
    a = {**assessment(codes), "readings": readings or {}}
    return build_draft(db, "p1", a, {"age": age, "sex": "MALE", "bmi": bmi}, ask_ai=ai_picking("walk")).ask_first


# ── 1. Ability questions (R1, R2) ───────────────────────────────────────────

def test_bmi_30_under_60_gets_both_ability_questions(db):
    """6959e408, 03cf014c (BMI 31.2): no floor exercises, and nobody asked if they can."""
    q = asks(db, ["obesity"], age=45, bmi=31.2)
    assert WALK_10 in q and FLOOR in q


def test_age_60_gets_both_ability_questions(db):
    q = asks(db, ["none"], age=66, bmi=24.0)
    assert WALK_10 in q and FLOOR in q


def test_under_60_and_bmi_under_30_gets_neither(db):
    q = asks(db, ["none"], age=45, bmi=25.0)
    assert WALK_10 not in q and FLOOR not in q


# ── 2. Repeat BP when one reading sets the limits (R3) ──────────────────────

def test_one_bp_reading_that_sets_limits_asks_for_a_repeat(db):
    """03cf014c: one reading of 131/90 left out Neck Hold, Wall Sit and Running."""
    q = asks(db, ["diabetes_controlled"], readings={"bp": {"sys": 131.0, "dia": 90.0, "date": "2026-10-06"}})
    assert "Repeat BP before approving: the limits come from one reading (131/90 on 2026-10-06)." in q


def test_an_average_of_readings_asks_no_repeat(db):
    bp = {"sys": 138.0, "dia": 90.0, "date": "2026-10-10", "count": 3, "from": "2026-08-29"}
    assert not any(x.startswith("Repeat BP") for x in asks(db, ["bp_controlled"], readings={"bp": bp}))


def test_one_normal_reading_asks_no_repeat(db):
    """1123000d: one reading of 113/76 limits nothing."""
    q = asks(db, ["diabetes_controlled"], readings={"bp": {"sys": 113.0, "dia": 76.0, "date": "2026-09-09"}})
    assert not any(x.startswith("Repeat BP") for x in q)


def test_no_reading_asks_no_repeat(db):
    assert not any(x.startswith("Repeat BP") for x in asks(db, ["bp_controlled"]))


# ── 4. The AI's "severe" needs a reason found in the record ─────────────────

def answer(severity, quote=None):
    return AIAssessment(conditions=[], problem="p", body_area="general", severity=severity,
                        severe_because=SevereReason(quote=quote, where="visit 2026-10-06, complaint") if quote else None)


RECORD = {"visits": [{"date": "2026-10-06", "complaint": "Chest pain on walking since 2 days"}]}


def test_a_reason_quoted_from_the_record_is_kept():
    assert checked_severe(answer("severe", "chest pain on walking"), RECORD) == {
        "quote": "chest pain on walking", "where": "visit 2026-10-06, complaint", "from_diagnosis": False}


def test_from_diagnosis_is_checked_in_the_diagnosis_texts_not_taken_from_where():
    """Middle way (2026-12-01): only a reason from a diagnosis stops the draft."""
    record = {"visits": [{"date": "2026-10-06", "complaint": "weakness since 2 weeks",
                          "diagnosis_provisional": "Pancytopenia, under evaluation"}]}
    from_dx = AIAssessment(conditions=[], problem="p", body_area="general", severity="severe",
                           severe_because=SevereReason(quote="pancytopenia", where="visit 2026-10-06, complaint"))
    claims_dx = AIAssessment(conditions=[], problem="p", body_area="general", severity="severe",
                             severe_because=SevereReason(quote="weakness", where="visit 2026-10-06, diagnosis"))
    assert checked_severe(from_dx, record)["from_diagnosis"] is True
    assert checked_severe(claims_dx, record)["from_diagnosis"] is False  # the AI's "where" doesn't count


def test_a_reason_not_in_the_record_is_dropped():
    assert checked_severe(answer("severe", "fainting at work"), RECORD) is None


def test_no_reason_or_not_severe_gives_none():
    assert checked_severe(answer("severe"), RECORD) is None
    assert checked_severe(answer("severe", "  "), RECORD) is None
    assert checked_severe(answer("moderate", "chest pain on walking"), RECORD) is None


# ── 6. The screening note: once, last, never to the draft AI (B3) ───────────

NOTE = "Note: the exercise screening (research, not a safety check) marks this patient not suitable for exercise."


def test_the_screening_note_ends_the_reason_once(db):
    p = build_draft(db, "p1", assessment(["none"]), {"age": 45, "sex": "F", "bmi": 24.0, "eligibility_note": NOTE},
                    ask_ai=ai_picking("walk"))
    assert p.reason.endswith(NOTE) and p.reason.count(NOTE) == 1


def test_the_draft_ai_never_reads_the_screening_note():
    a = {"problem": "p", "body_area": "general", "conditions": [], "concerns": []}
    seen = patient_for_ai(a, {"age": 45, "sex": "F", "eligibility_note": NOTE})
    assert "eligibility_note" not in seen and "screening" not in str(seen)


# ── 7. The armrest cue (I5) ─────────────────────────────────────────────────

def test_the_sit_to_stand_cue_fits_any_age(db):
    """03cf014c (33): "chair with armrests, push with the hands" read as a frail-patient cue."""
    note = db.scalars(select(SafetyRule.note).where(SafetyRule.condition_code == "obesity",
                                                    SafetyRule.activity_type == "sit_to_stand")).one()
    assert note == "Use a sturdy chair; armrests help if standing up is hard."
