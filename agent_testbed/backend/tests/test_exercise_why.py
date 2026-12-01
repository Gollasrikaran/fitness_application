"""Fix 17 C (2026-12-01): each exercise's "why" for the doctor, written by the
AI in short parts, one per condition it helps ("BP: … · Weight: …"); code
checks each part: a real condition (never a concern), at most 70
characters, numbers only from that condition's research line or the
patient's age / BMI, no claim words. Nothing passes: a short plain line."""
from agent.draft import AIDraft, AIPick, AIWhyPart, _option, build_draft
from store import plans
from tests.test_draft import ai_down

P1 = {"age": 57, "sex": "MALE", "bmi": 31.2}
PICKS = ("walk", "sit_to_stand", "wall_pushup", "single_leg_stand", "slow_breathing")


def assessment(codes):
    return {"id": "a1", "codes": codes, "severity": "moderate", "severe_reasons": [], "problem": "x",
            "body_area": "general", "concerns": [], "conditions": [{"code": c, "name": c} for c in codes],
            "readings": {"bp": {"sys": 138.0, "dia": 90.0, "date": "2026-10-27", "count": 3, "from": "2026-09-17"},
                         "bmi": {"value": 31.2, "date": "2026-10-27"}}}


def ai(parts_by_kind):
    """parts_by_kind: {activity_type: [(code, text), ...]}"""
    def ask(_a, _p, _allowed, _facts=None):
        return AIDraft(exercises=[AIPick(activity_type=k, parts=[AIWhyPart(condition=c, text=t)
                                                                 for c, t in parts_by_kind.get(k, [])])
                                  for k in PICKS], instructions="Go slowly.")
    return ask


def whys(db, parts_by_kind, codes=("bp_controlled", "obesity", "skin_fungal")):
    p = build_draft(db, "p1", assessment(list(codes)), P1, ask_ai=ai(parts_by_kind))
    assert p.source == "ai", p.reason
    return {e["activity_type"]: e["why"] for e in p.exercises}


def test_short_parts_with_short_labels_in_the_ais_order(db):
    """1 Dec: the full sentences were too much for the doctor to read."""
    w = whys(db, {"walk": [("bp_controlled", "Lowers resting BP about 4-5 mmHg"), ("obesity", "Burns energy"),
                           ("skin_fungal", "Walk when it is cool")]})
    assert w["walk"] == "BP: lowers resting BP about 4-5 mmHg · Weight: burns energy · Tinea: walk when it is cool"


def test_a_condition_with_no_research_gets_general_words(db):
    w = whys(db, {"single_leg_stand": [("obesity", "steadier on the feet")]})
    assert w["single_leg_stand"] == "Weight: steadier on the feet"
    assert "safety rules" not in " ".join(w.values())


def test_a_long_part_is_dropped(db):
    w = whys(db, {"single_leg_stand": [("obesity", "builds steadiness on the feet as body weight changes over "
                                                   "the months, which helps"), ("bp_controlled", "keeps effort light")]})
    assert w["single_leg_stand"] == "BP: keeps effort light"


def test_a_part_for_a_concern_or_unknown_code_or_twice_is_dropped(db):
    w = whys(db, {"single_leg_stand": [("weakness", "builds strength"), ("obesity", "keeps him steady"),
                                       ("obesity", "a second obesity part")]})
    assert w["single_leg_stand"] == "Weight: keeps him steady"


def test_a_number_from_another_conditions_research_is_dropped(db):
    """Numbers must come from that condition's own research line for this exercise."""
    w = whys(db, {"wall_pushup": [("obesity", "lowers resting BP about 4-5 mmHg"),
                                  ("bp_controlled", "lowers resting BP about 4-5 mmHg")]})
    assert w["wall_pushup"] == "BP: lowers resting BP about 4-5 mmHg"


def test_an_invented_number_falls_back_to_the_short_line(db):
    w = whys(db, {"wall_pushup": [("bp_controlled", "lowers resting BP about 10 mmHg")]})
    assert w["wall_pushup"] == "Upper-body strength: works the arm, shoulder and chest muscles."


def test_the_patients_bmi_may_be_quoted(db):
    w = whys(db, {"single_leg_stand": [("obesity", "At BMI 31.2 balance gets harder")]})
    assert w["single_leg_stand"] == "Weight: at BMI 31.2 balance gets harder"


def test_claim_words_are_dropped(db):
    w = whys(db, {"single_leg_stand": [("obesity", "prevents falls")],
                  "sit_to_stand": [("obesity", "treats obesity")]})
    assert w["single_leg_stand"] == "Balance: trains steadiness on the feet."
    assert "treats" not in w["sit_to_stand"]


def test_with_no_parts_every_line_is_short_with_no_internal_note(db):
    w = whys(db, {})
    assert w["walk"] == "The main exercise of the plan."
    assert w["single_leg_stand"] == "Balance: trains steadiness on the feet."
    assert all(len(x) < 80 for x in w.values())


def test_a_rules_draft_has_short_lines_and_no_internal_note(db):
    p = build_draft(db, "p1", assessment(["bp_controlled", "obesity"]), P1, ask_ai=ai_down)
    assert p.source == "rules"
    assert not any("safety rules" in e["why"] or len(e["why"]) > 80 for e in p.exercises)


def test_the_ai_sees_each_research_line_with_its_condition_code(db):
    allowed, _ = plans.candidates(db, ["bp_controlled", "obesity"], 57, 31.2)
    push = next(e for e in allowed if e["activity_type"] == "wall_pushup")
    assert "(EVIDENCE bp_controlled: " in _option(push) and "EVIDENCE obesity" not in _option(push)
