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


def test_a_part_with_no_research_line_is_dropped_for_the_slot_line(db):
    """Fix 21 (2026-12-03): no research line for obesity and Standing on One Leg, so the AI
    made it up (882c28d0: "Knee: calm breathing between knee exercises")."""
    w = whys(db, {"single_leg_stand": [("obesity", "steadier on the feet")],
                  "slow_breathing": [("obesity", "calm breathing")]})
    assert w["single_leg_stand"] == "Balance: trains steadiness on the feet."
    assert w["slow_breathing"] == "Breathing: slow, controlled breathing to end the session."
    assert "safety rules" not in " ".join(w.values())


def test_obesity_parts_from_the_new_research_lines_are_kept(db):
    """Fix 21: obesity lines for walking-type and strength exercises (research/OBESITY.md)."""
    w = whys(db, {"sit_to_stand": [("obesity", "keeps muscle while losing weight")],
                  "walk": [("obesity", "lowers belly fat even when weight doesn't change")]})
    assert w["sit_to_stand"] == "Weight: keeps muscle while losing weight"
    assert w["walk"] == "Weight: lowers belly fat even when weight doesn't change"


def test_a_long_part_is_dropped(db):
    w = whys(db, {"sit_to_stand": [("obesity", "builds thigh muscle as body weight changes over the months, "
                                               "which helps daily movement"), ("bp_controlled", "keeps effort light")]})
    assert w["sit_to_stand"] == "BP: keeps effort light"


def test_a_part_for_a_concern_or_unknown_code_or_twice_is_dropped(db):
    w = whys(db, {"sit_to_stand": [("weakness", "builds strength"), ("obesity", "keeps muscle"),
                                   ("obesity", "a second obesity part")]})
    assert w["sit_to_stand"] == "Weight: keeps muscle"


def test_a_number_from_another_conditions_research_is_dropped(db):
    """Numbers must come from that condition's own research line for this exercise."""
    w = whys(db, {"wall_pushup": [("obesity", "lowers resting BP about 4-5 mmHg"),
                                  ("bp_controlled", "lowers resting BP about 4-5 mmHg")]})
    assert w["wall_pushup"] == "BP: lowers resting BP about 4-5 mmHg"


def test_an_invented_number_falls_back_to_the_short_line(db):
    w = whys(db, {"wall_pushup": [("bp_controlled", "lowers resting BP about 10 mmHg")]})
    assert w["wall_pushup"] == "Upper-body strength: works the arm, shoulder and chest muscles."


def test_the_patients_bmi_may_be_quoted(db):
    w = whys(db, {"sit_to_stand": [("obesity", "At BMI 31.2 keeps thigh muscle")]})
    assert w["sit_to_stand"] == "Weight: at BMI 31.2 keeps thigh muscle"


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
    assert "(EVIDENCE bp_controlled: " in _option(push) and "(EVIDENCE obesity: " in _option(push)  # fix 21
    breathe = next(e for e in allowed if e["activity_type"] == "slow_breathing")
    assert "(EVIDENCE bp_controlled: " in _option(breathe) and "EVIDENCE obesity" not in _option(breathe)


def test_882c28d0_the_made_up_knee_parts_are_dropped(db):
    """Fix 21 (2026-12-03): 882c28d0 (knee, tinea, no main condition) got "Knee: arm strength without
    knee load", "Knee: steadier balance around the knee", "Knee: calm breathing between knee
    exercises": no knee research line for those exercises."""
    parts = {"walk": [("arthritis_knee", "walking is core knee arthritis care")],
             "wall_pushup": [("arthritis_knee", "arm strength without knee load")],
             "single_leg_stand": [("arthritis_knee", "steadier balance around the knee")],
             "slow_breathing": [("arthritis_knee", "calm breathing between knee exercises")]}

    def ask(_a, _p, _allowed, _facts=None):  # as on 3 Dec: Seated Knee Straightening for leg strength
        return AIDraft(exercises=[AIPick(activity_type=k, parts=[AIWhyPart(condition=c, text=t)
                                                                 for c, t in parts.get(k, [])])
                                  for k in ("walk", "seated_knee_extension", "wall_pushup", "single_leg_stand",
                                            "slow_breathing")], instructions="Go slowly.")
    p = build_draft(db, "p1", assessment(["arthritis_knee", "skin_fungal"]), {"age": 63, "sex": "MALE", "bmi": 20.8},
                    ask_ai=ask)
    assert p.source == "ai", p.reason
    w = {e["activity_type"]: e["why"] for e in p.exercises}
    assert w["walk"] == "Knee: walking is core knee arthritis care"
    assert w["wall_pushup"] == "Upper-body strength: works the arm, shoulder and chest muscles."
    # fix 22 C: 63, so the balance exercise gives the age reason
    assert w["single_leg_stand"] == "Age 63: balance work is advised for older adults, to lower the risk of falls"
    assert w["slow_breathing"] == "Breathing: slow, controlled breathing to end the session."


def test_every_obesity_research_line_loads():
    """Fix 21: 11 obesity lines (research/OBESITY.md); a line with no grid rule would be dropped."""
    from store.seed import _from_csv
    _, _, rules = _from_csv()
    lines = {a for (c, a), r in rules.items() if c == "obesity" and r["benefit"]}
    assert lines == {"walk", "march_in_place", "seated_march", "running", "sit_to_stand", "calf_raise",
                     "seated_knee_extension", "standing_hip_abduction", "mini_squat", "glute_bridge", "wall_pushup"}
