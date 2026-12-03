"""Fix 20 (2026-12-03): the balance slot follows the patient. Balance stays at
60+, under-weight (BMI < 18.5) or with no main condition; otherwise that place
goes to an exercise our research links to the main condition (strength,
mobility or stretch, not already offered). None: balance stays."""
from store import plans

BP = ["bp_controlled", "obesity", "skin_fungal"]
P1_READINGS = {"bp": {"sys": 138.0, "dia": 90.0, "date": "2026-10-27", "count": 3, "from": "2026-09-17"},
               "bmi": {"value": 31.2, "date": "2026-10-27"}}


def slots(db, codes, main, age, bmi, readings=None):
    allowed, _ = plans.candidates(db, codes, age, bmi, readings or {}, card_codes=codes)
    shape = plans.plan_shape(main, age, bmi)
    return {name: [e["activity_type"] for e in options] for name, options in plans.plan_slots(allowed, shape)}


def test_plan_shape():
    assert plans.plan_shape(["bp_controlled"], 57, 31.2) == {"balance": False, "main": ["bp_controlled"]}
    assert plans.plan_shape(["bp_controlled"], 60, 31.2)["balance"]      # 60+
    assert plans.plan_shape(["bp_controlled"], 45, 17.5)["balance"]      # under-weight
    assert plans.plan_shape([], 45, 24.0)["balance"]                     # no main condition
    assert plans.plan_shape(["bp_controlled"], None, 24.0)["balance"]    # age not known


def test_p1_the_balance_place_goes_to_bp(db):
    """6959e408 (57, BP main): Side Leg Raise or Mini Squat, both with a BP research line."""
    s = slots(db, BP, ["bp_controlled"], 57, 31.2, P1_READINGS)
    assert "balance" not in s
    assert s[plans.MAIN_SLOT] == ["standing_hip_abduction", "mini_squat"]
    assert s["breathing"][0] == "slow_breathing"  # breathing keeps its own place
    assert list(s) == ["leg strength", "upper-body strength", plans.MAIN_SLOT, "breathing"]


def test_at_60_plus_balance_stays(db):
    assert "balance" in slots(db, BP, ["bp_controlled"], 63, 31.2, P1_READINGS)


def test_under_weight_balance_stays(db):
    assert "balance" in slots(db, ["bp_controlled"], ["bp_controlled"], 45, 17.5)


def test_no_main_condition_balance_stays(db):
    assert "balance" in slots(db, ["arthritis_knee", "skin_fungal"], [], 45, 22.0)


def test_asthma_main_gets_a_second_breathing_exercise(db):
    """069d26fe (57, asthma main), fix 22 B: the balance place goes to a breathing exercise with an asthma
    line; the breathing slot keeps its own best (Belly Breathing), so the two never clash."""
    s = slots(db, ["asthma_controlled", "skin_fungal"], ["asthma_controlled"], 57, 24.0)
    assert "balance" not in s
    assert s[plans.MAIN_SLOT] == ["pursed_lip_breathing", "slow_breathing"]
    assert s["breathing"] == ["belly_breathing"]
    assert s["leg strength"][0] == "sit_to_stand" and s["upper-body strength"] == ["wall_pushup"]


def test_breathing_first_is_for_asthma_only(db):
    """Depression has breathing lines too, but strength has the stronger trials: no breathing in its place."""
    s = slots(db, ["depression"], ["depression"], 45, 24.0)
    assert all(not k.endswith("breathing") for k in s[plans.MAIN_SLOT])
    assert len(s["breathing"]) == 3


def test_main_condition_with_nothing_for_it_balance_stays(db):
    """Tinea as the main condition: our skin lines are for walking-type exercises only."""
    s = slots(db, ["skin_fungal"], ["skin_fungal"], 45, 24.0)
    assert "balance" in s and plans.MAIN_SLOT not in s


def test_no_shape_is_todays_plan(db):
    allowed, _ = plans.candidates(db, BP, 57, 31.2, P1_READINGS, card_codes=BP)
    assert plans.plan_slots(allowed) == plans.plan_slots(allowed, None)
    assert "balance" in dict(plans.plan_slots(allowed))


def test_asthma_rules_draft(db):
    codes = ["asthma_controlled", "skin_fungal"]
    shape = plans.plan_shape(["asthma_controlled"], 57, 21.0)
    exercises, _ = plans.starter_exercises(db, codes, 57, 21.0, {}, codes, shape=shape)
    assert [e["activity_type"] for e in exercises] == [
        "walk", "sit_to_stand", "wall_pushup", "pursed_lip_breathing", "belly_breathing"]


def test_the_rules_draft_has_the_same_shape(db):
    shape = plans.plan_shape(["bp_controlled"], 57, 31.2)
    exercises, _ = plans.starter_exercises(db, BP, 57, 31.2, P1_READINGS, BP, shape=shape)
    kinds = [e["activity_type"] for e in exercises]
    assert "single_leg_stand" not in kinds and "standing_hip_abduction" in kinds
