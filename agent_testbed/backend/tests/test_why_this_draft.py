"""Fix 17 B (2026-12-01): "Why this draft": why the draft is what it is. Code
gives the facts (conditions as decided, leave-outs, concerns, dose); the AI
writes one point per condition and the concerns in a few words; code checks
them. Concerns never shape the exercises. Full rule lines in reason_details."""
from agent.draft import AIDraft, AIPick, AIPoint, build_draft
from tests.test_draft import ai_down

BP_ABOVE = {"code": "bp_controlled", "name": "BP above target (150/95 on 2026-10-20)"}
OBESITY = {"code": "obesity", "name": "Obesity"}
TINEA = {"code": "skin_fungal", "name": "Fungal skin infection (tinea)"}
LEG = ('Leg or muscle pain (ask: pain on walking?) in the complaint on 2026-07-14: "Muscles pain in legs". '
       "Not a stop on its own: please ask about it before approving.")
NOTE = "Note: the exercise screening (research, not a safety check) marks this patient not suitable for exercise."


def assessment(conditions, concerns=(), bp=(150, 95)):
    readings = {"bp": {"sys": float(bp[0]), "dia": float(bp[1]), "date": "2026-10-20"}} if bp else {}
    return {"id": "a1", "codes": [c["code"] for c in conditions], "severity": "moderate", "severe_reasons": [],
            "problem": "x", "body_area": "general", "concerns": list(concerns), "conditions": conditions,
            "readings": readings}


def ai(points=(), noted=""):
    def ask(_a, _p, _allowed, facts=None):
        ask.facts = facts
        return AIDraft(exercises=[AIPick(activity_type="walk", why="helps")], instructions="Go slowly.",
                       points=[AIPoint(condition=c, text=t) for c, t in points], noted=noted)
    return ask


def draft(conditions, db, ask, patient=None, **kw):
    return build_draft(db, "p1", assessment(conditions, **kw), patient or {"age": 57, "sex": "MALE", "bmi": 24.0},
                       ask_ai=ask)


GOOD = [("bp_controlled", "walking and strength help bring BP down; Neck Hold, Wall Sit and Running are left out."),
        ("skin_fungal", "walk at a cool time of day to limit sweating.")]


def test_the_summary_says_which_conditions_the_draft_is_for_then_a_point_each(db):
    p = draft([BP_ABOVE, TINEA], db, ai(GOOD))
    lines = p.reason.splitlines()
    assert lines[0] == "This draft is for: BP above target (150/95 on 2026-10-20), Fungal skin infection (tinea)."
    assert lines[1].startswith("No main condition:")  # fix 19: no evidence lines here, so nothing in the record's Conditions
    assert lines[2] == f"- BP above target: {GOOD[0][1]}"
    assert lines[3] == f"- Fungal skin infection: {GOOD[1][1]}"


def test_the_ai_gets_the_leave_outs(db):
    ask = ai(GOOD)
    draft([BP_ABOVE], db, ask)
    assert any("Left out: Neck Hold, Wall Sit" in line for line in ask.facts["left_out"])


def test_leave_outs_the_points_name_are_not_repeated(db):
    p = draft([BP_ABOVE, TINEA], db, ai(GOOD))
    assert "Left out:" not in p.reason and "150/95 on 2026-10-20 (" not in p.reason
    assert "Holding exercises raise BP" in p.reason_details  # the full lines are in the details


def test_a_leave_out_no_point_names_is_added_in_short(db):
    """6959e408: the AI wrote "holding exercises"; the full BP line came back with its reading."""
    p = draft([BP_ABOVE], db, ai([("bp_controlled", "walking helps; holding exercises and Running left out.")]))
    assert "- Also left out: Neck Hold, Wall Sit (see Details)." in p.reason.splitlines()
    assert "150/95 on 2026-10-20 (" not in p.reason and "Left out: Neck Hold" in p.reason_details


def test_the_grid_avoids_per_condition_are_facts_for_the_ai(db):
    """6959e408: the AI said tinea left nothing out; the grid avoids 4 floor exercises for it."""
    ask = ai(GOOD)
    p = draft([BP_ABOVE, TINEA], db, ask)
    tinea = ("Not advised for Fungal skin infection (tinea): Dead Bug, Glute Bridge, Seated Hamstring Stretch, "
             "Side-Lying Thigh Stretch.")
    assert tinea in ask.facts["left_out"] and tinea in p.reason_details
    assert ("- Also left out: Dead Bug, Glute Bridge, Seated Hamstring Stretch, Side-Lying Thigh Stretch "
            "(see Details).") in p.reason.splitlines()


def test_a_rules_draft_shows_each_leave_out_with_its_reason(db):
    p = draft([BP_ABOVE, TINEA], db, ai_down)
    assert "- Not advised for Fungal skin infection (tinea): Dead Bug, Glute Bridge" in p.reason
    assert "Left out: Neck Hold, Wall Sit." in p.reason


def test_a_point_for_a_concern_or_unknown_code_is_dropped(db):
    p = draft([BP_ABOVE], db, ai([("weakness", "balance work helps the weakness."), *GOOD[:1],
                                  ("bp_controlled", "a second point.")]))
    assert "weakness" not in p.reason and "a second point" not in p.reason and GOOD[0][1] in p.reason


def test_a_point_with_an_invented_number_is_dropped(db):
    p = draft([BP_ABOVE], db, ai([("bp_controlled", "lowers BP by 5 mmHg; Neck Hold, Wall Sit, Running left out.")]))
    assert "5 mmHg" not in p.reason and "Left out: Neck Hold, Wall Sit." in p.reason


def test_the_concerns_are_named_and_said_not_to_change_the_exercises(db):
    p = draft([BP_ABOVE], db, ai(GOOD, noted="leg muscle pain (14 Jul)"), concerns=[LEG])
    assert ("Also noted: leg muscle pain (14 Jul). These don't change the exercises; check them before approving."
            in p.reason)


def test_a_concern_line_with_an_invented_number_falls_back_to_a_count(db):
    p = draft([BP_ABOVE], db, ai(GOOD, noted="leg pain for 3 weeks"), concerns=[LEG, "Pulse 90+"])
    assert "3 weeks" not in p.reason
    assert "Also noted: 2 concerns for you under Concerns. They don't change the exercises." in p.reason


def test_no_concerns_no_line_and_medicine_notes_dont_count(db):
    p = draft([BP_ABOVE], db, ai(GOOD), concerns=["Medicine: amlodipine may cause ankle swelling."])
    assert "Also noted" not in p.reason


def test_the_dose_line_and_the_screening_note_last(db):
    p = draft([BP_ABOVE], db, ai(GOOD), patient={"age": 57, "sex": "MALE", "bmi": 24.0, "eligibility_note": NOTE})
    lines = p.reason.splitlines()
    assert lines[-2] == ("Dose: walking starts at 50 minutes a week, building to about 150 (the amount the research "
                         "is based on); review 28 days after approval.")
    assert lines[-1] == NOTE


def test_a_provisional_draft_says_so_first_in_short(db):
    patient = {"age": 57, "sex": "MALE", "bmi": 24.0, "record": {"first": "2026-09-26", "last": "2026-09-26", "dates": 1}}
    from datetime import date
    p = build_draft(db, "p1", assessment([BP_ABOVE]), patient, ask_ai=ai(GOOD), today=date(2026, 11, 20))
    assert p.reason.splitlines()[0] == "Provisional draft: only 1 visit (2026-09-26), 55 days ago."


def test_obesity_points_cover_the_bmi_leave_outs(db):
    point = ("obesity", "low-impact exercises only; Running left out, and Glute Bridge, Dead Bug, Seated Hamstring "
                        "Stretch, Side-Lying Thigh Stretch left out (on the floor).")
    a = {**assessment([OBESITY], bp=None), "readings": {"bmi": {"value": 31.2, "date": "2026-10-06"}}}
    p = build_draft(db, "p1", a, {"age": 45, "sex": "F", "bmi": 31.2}, ask_ai=ai([point]))
    assert f"- Obesity: {point[1]}" in p.reason and "Left out" not in p.reason
    assert "left out (on the floor): BMI 31.2" in p.reason_details


def test_ai_down_the_summary_is_code_only(db):
    p = draft([BP_ABOVE, OBESITY], db, ai_down)
    lines = p.reason.splitlines()
    assert p.source == "rules" and lines[0].startswith("AI draft not used: the AI was unavailable")
    assert lines[1] == "This draft is for: BP above target (150/95 on 2026-10-20), Obesity."
    assert "Left out: Neck Hold, Wall Sit." in p.reason
    assert "Exercises chosen by the safety grid for:" in p.reason_details


def test_no_condition_says_a_general_plan(db):
    p = build_draft(db, "p1", {**assessment([{"code": "none", "name": "None of these"}], bp=None)},
                    {"age": 40, "sex": "F", "bmi": 24.0}, ask_ai=ai())
    assert p.reason.startswith("This draft is for: no long-term condition in the record; a general starter plan.")


def test_a_long_concern_list_keeps_the_first_four(db):
    """6959e408: the AI listed 12 concerns (324 characters) and the whole line was dropped."""
    noted = ("leg muscle pain (14 Jul), weakness (20 Jul), pulse of 90 or above at 5 visits, height 158 cm or "
             "165 cm, weight 71 kg (10 Jul), tinea not settling")
    concerns = [LEG, "Weakness on 2026-07-20.", "Pulse 90/min or above at 5 visits.",
                "Height 158 cm or 165 cm.", "Weight 71 kg on 2026-07-10.", "Tinea not settling."]
    p = draft([BP_ABOVE], db, ai(GOOD, noted=noted), concerns=concerns)
    assert ("Also noted: leg muscle pain (14 Jul), weakness (20 Jul), pulse of 90 or above at 5 visits, height 158 cm "
            "or 165 cm, and more under Concerns. These don't change the exercises" in p.reason)


def test_an_ai_severe_warning_comes_first_and_is_not_an_also_noted_concern(db):
    """Option B (2026-12-01): the AI's "severe" is a warning on top of the draft, never a stop."""
    warning = 'AI suggests a doctor writes this plan: weakness and leg pain ("weakness", visit 2026-07-20, complaint)'
    p = draft([BP_ABOVE], db, ai(GOOD), concerns=[warning])
    assert p.source == "ai" and p.reason.splitlines()[0] == warning
    assert "Also noted" not in p.reason
