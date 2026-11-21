"""Fix 16 (2026-11-21): condition cards, the diabetes card first. While a
diabetic has no sugar or HbA1c reading in 90 days: sugar is not known (no
number is ever assumed) and vigorous exercise is left out, "order a fasting sugar or HbA1c" comes first in
"Ask before approving", the patient gets the sugar-meter line, and thirst
or passing urine often sends the patient to a doctor."""
from datetime import date

from agent.conditions import RuleResult, rule_findings
from agent.draft import build_draft
from agent.routing import finalize
from store import cards, plans
from tests.test_draft import ai_picking, assessment
from tests.test_safety import context, ref, visit  # noqa: F401 (ref is a fixture)

TODAY = date(2026, 10, 26)
ORDER = "No sugar or HbA1c reading in the last 90 days: order a fasting sugar or HbA1c, then Generate again."
METER = "If you have a sugar meter, check it before you exercise"
SUGAR_OK = {"sugar": {"high": 120.0, "low": 120.0, "date": "2026-10-20"}}


def allowed(db, codes, readings):
    return {e["activity_type"] for e in plans.candidates(db, codes, 45, 24.0, readings)[0]}


def test_the_diabetes_card_is_loaded(db):
    (card,) = [c for c in cards.load(db) if c.needs == "sugar"]
    assert (card.codes, card.needs, card.counts_also, card.if_missing) == (
        "diabetes_controlled", "sugar", "hba1c", "intensity=vigorous")


# ── No reading: not known, no vigorous (never an assumed number) ────────────

def test_no_sugar_reading_leaves_out_running(db):
    """03cf014c, 1123000d: 12 of 13 diabetes test patients have no recent sugar."""
    assert "running" not in allowed(db, ["diabetes_controlled"], {})
    blocked, lines = plans.reading_limits(db, ["diabetes_controlled"], {})
    note = ("Sugar not known (no sugar or HbA1c reading in the last 90 days): vigorous exercise left out until a "
            "reading is available.")
    assert lines == [note] and blocked == {"running": note}
    assert "mg/dL" not in note and "250" not in note and "treated as" not in note  # no sugar value is assumed


def test_a_sugar_reading_lifts_the_default(db):
    assert "running" in allowed(db, ["diabetes_controlled"], SUGAR_OK)


def test_an_hba1c_counts_instead_of_sugar(db):
    """016e4c77 had HbA1c 7.6% in a lab report."""
    assert "running" in allowed(db, ["diabetes_controlled"], {"hba1c": {"value": 7.6, "date": "2026-10-20"}})


def test_hba1c_10_or_above_leaves_out_running(db):
    assert "running" not in allowed(db, ["diabetes_controlled"], {"hba1c": {"value": 10.4, "date": "2026-10-20"}})


def test_no_card_no_default(db):
    assert "running" in allowed(db, ["none"], {})


# ── The ask list and the patient's advice ───────────────────────────────────

def draft(db, codes, readings):
    return build_draft(db, "p1", {**assessment(codes), "readings": readings}, {"age": 45, "sex": "MALE", "bmi": 24.0},
                       ask_ai=ai_picking("walk"))


def test_order_a_test_comes_first_in_the_ask_list(db):
    p = draft(db, ["diabetes_controlled"], {})
    assert p.ask_first[0] == ORDER
    assert METER in p.instructions


def test_with_a_sugar_reading_no_order_and_no_meter_line(db):
    p = draft(db, ["diabetes_controlled"], SUGAR_OK)
    assert ORDER not in p.ask_first and METER not in p.instructions


def test_without_diabetes_no_order(db):
    assert ORDER not in draft(db, ["bp_controlled"], {}).ask_first


# ── Signs of high sugar with no reading: a doctor decides ───────────────────

def judge(ctx, ref):
    return finalize(ctx, ref, rule_findings(ctx, ref, TODAY), {"severity": "mild", "problem": "x"}, [], TODAY)


def test_thirst_with_no_sugar_reading_sends_to_a_doctor(ref):
    ctx = context(visits=[visit("2026-10-20", complaint="Excessive thirst, tiredness", diagnosis="T2DM")])
    out = judge(ctx, ref)
    assert out["severity"] == "severe"
    assert 'No recent sugar or HbA1c reading, and signs of high sugar in the complaint on 2026-10-20: ' \
           '"Excessive thirst, tiredness"' in out["severe_reasons"]


def test_thirst_with_a_sugar_reading_is_not_a_card_stop(ref):
    ctx = context(visits=[visit("2026-10-20", complaint="Excessive thirst", diagnosis="T2DM", sugar_mg_dl=130)])
    assert not any("signs of high sugar" in r for r in judge(ctx, ref)["severe_reasons"])


def test_thirst_without_diabetes_is_not_a_card_stop(ref):
    ctx = context(visits=[visit("2026-10-20", complaint="Excessive thirst", diagnosis="knee pain")])
    assert not any("signs of high sugar" in r for r in judge(ctx, ref)["severe_reasons"])


def test_an_old_complaint_is_not_a_stop(ref):
    ctx = context(visits=[visit("2026-10-20", diagnosis="T2DM"), visit("2026-01-10", complaint="Excessive thirst")])
    assert not any("signs of high sugar" in r for r in judge(ctx, ref)["severe_reasons"])


# ── The BP card (2026-11-21): no BP reading → not known, no number ─────────

BP_NOTE = ("BP not known (no BP reading in the last 90 days): holding and vigorous exercises left out until a "
           "reading is available.")
BP_ORDER = "No BP reading in the last 90 days: check BP before approving, then Generate again."
BP_OK = {"bp": {"sys": 125.0, "dia": 80.0, "date": "2026-10-20", "count": 2, "from": "2026-09-20"}}


def test_the_bp_card_is_loaded_with_two_leave_outs(db):
    (card,) = [c for c in cards.load(db) if c.needs == "bp"]
    assert card.codes == "bp_controlled|high_bp|bp_any"
    assert cards.leave_out(card) == [("exercise_type", {"isometric"}), ("intensity", {"vigorous"})]


def test_no_bp_reading_leaves_out_holds_and_vigorous_with_no_number(db):
    """011f5bcd (diabetes and BP): no BP reading at all."""
    kinds = allowed(db, ["bp_controlled"], {})
    assert not {"wall_sit", "neck_isometric", "running"} & kinds and "walk" in kinds
    blocked, lines = plans.reading_limits(db, ["bp_controlled"], {})
    assert lines == [BP_NOTE] and set(blocked) == {"wall_sit", "neck_isometric", "running"}
    assert "140/90" not in BP_NOTE and "treated as" not in BP_NOTE


def test_a_normal_bp_reading_lifts_the_bp_card(db):
    assert {"wall_sit", "running"} <= allowed(db, ["bp_controlled"], BP_OK)


def test_no_bp_reading_asks_to_check_bp_first(db):
    p = draft(db, ["bp_controlled"], {})
    assert p.ask_first[0] == BP_ORDER and "If you have a BP machine" in p.instructions
    p = draft(db, ["bp_controlled"], BP_OK)
    assert BP_ORDER not in p.ask_first and "If you have a BP machine" not in p.instructions


def test_diabetes_and_bp_with_no_readings_get_both_cards(db):
    p = draft(db, ["diabetes_controlled", "bp_controlled"], {})
    assert ORDER in p.ask_first and BP_ORDER in p.ask_first
    _, lines = plans.reading_limits(db, ["diabetes_controlled", "bp_controlled"], {})
    assert len(lines) == 2


def test_a_card_with_an_unknown_exercise_property_is_dropped():
    from store.seed import condition_cards
    import store.seed as seed
    rows = [{"condition": "bp_controlled", "needs": "bp", "counts_also": "", "if_missing": "colour=red",
             "missing_note": "", "ask": "", "advice": "", "stop_signs": "", "stop_reason": ""}]
    real = seed._rows
    seed._rows = lambda name: rows if name == "condition_cards.csv" else real(name)
    try:
        assert condition_cards({"bp_controlled": {}}) == []
    finally:
        seed._rows = real


# ── The thyroid card (2026-11-21): no resting pulse or TSH → not known ─────

PULSE_NOTE = ("Resting pulse not known (no pulse reading in the last 30 days and no TSH in 90 days): vigorous "
              "exercise left out until a reading is available.")
PULSE_ORDER = ("No resting pulse in the last 30 days and no TSH in 90 days: check the resting pulse before approving "
               "(90/min or above: possibly overactive, a doctor decides), then Generate again.")
PULSE_OK = {"pulse": {"value": 78.0, "date": "2026-10-20"}}


def test_the_thyroid_card_is_loaded(db):
    (card,) = [c for c in cards.load(db) if c.needs == "pulse"]
    assert (card.codes, card.counts_also, card.if_missing) == ("hypothyroid", "tsh", "intensity=vigorous")


def test_no_pulse_or_tsh_leaves_out_running_with_no_number(db):
    """00d6acb5 (thyroid only)."""
    assert "running" not in allowed(db, ["hypothyroid"], {})
    blocked, lines = plans.reading_limits(db, ["hypothyroid"], {})
    assert lines == [PULSE_NOTE] and blocked == {"running": PULSE_NOTE}


def test_a_pulse_or_a_tsh_lifts_the_thyroid_card(db):
    assert "running" in allowed(db, ["hypothyroid"], PULSE_OK)
    assert "running" in allowed(db, ["hypothyroid"], {"tsh": {"value": 3.2, "date": "2026-10-20"}})


def test_tsh_10_or_above_leaves_out_running(db):
    assert "running" not in allowed(db, ["hypothyroid"], {"tsh": {"value": 12.0, "date": "2026-10-20"}})


def test_no_pulse_asks_to_check_it_first(db):
    p = draft(db, ["hypothyroid"], {})
    assert p.ask_first[0] == PULSE_ORDER and "count your pulse" in p.instructions
    p = draft(db, ["hypothyroid"], PULSE_OK)
    assert PULSE_ORDER not in p.ask_first and "count your pulse" not in p.instructions


def test_tsh_is_read_from_a_lab_report():
    from app.clinic_api import lab_readings
    assert lab_readings([{"name": "TSH", "value": "4.8 uIU/mL", "status": ""}]) == {"tsh": 4.8}
    assert lab_readings([{"name": "Thyroid Stimulating Hormone", "value": "6.1 mIU/L", "status": ""}]) == {"tsh": 6.1}
    assert lab_readings([{"name": "TSH", "value": "4.8 mIU/mL", "status": ""}]) == {}  # 1000 times more: not read


def test_overactive_signs_with_no_pulse_send_to_a_doctor(ref):
    from store.models import ConditionAlias
    ref.aliases.append(ConditionAlias(source="text", phrase="hypothyroidism", code="hypothyroid"))
    ctx = context(visits=[visit("2026-10-20", complaint="Hand tremor, weight loss", diagnosis="hypothyroidism")])
    out = judge(ctx, ref)
    assert out["severity"] == "severe" and any("signs of an overactive thyroid" in r for r in out["severe_reasons"])
    ctx = context(visits=[visit("2026-10-20", complaint="Hand tremor", diagnosis="hypothyroidism", pulse=76)])
    assert not any("overactive thyroid" in r for r in judge(ctx, ref)["severe_reasons"])


# ── The asthma card (2026-11-21): no SpO2 in 30 days → not known ───────────

SPO2_NOTE = ("SpO2 not known (no SpO2 reading in the last 30 days): vigorous exercise left out until a reading is "
             "available.")
SPO2_ORDER = ("No SpO2 reading in the last 30 days: check a resting SpO2 before approving (below 94%: a doctor "
              "decides), then Generate again.")
SPO2_OK = {"spo2": {"value": 97.0, "date": "2026-10-20"}}


def test_the_asthma_card_is_loaded(db):
    (card,) = [c for c in cards.load(db) if c.needs == "spo2"]
    assert (card.codes, card.if_missing, card.advice) == ("asthma_controlled|asthma_any", "intensity=vigorous", "")


def test_no_spo2_leaves_out_running_with_no_number(db):
    """069d26fe, 30ca6dbf: asthma, no SpO2 in the last 30 days."""
    assert "running" not in allowed(db, ["asthma_controlled"], {})
    blocked, lines = plans.reading_limits(db, ["asthma_controlled"], {})
    assert lines == [SPO2_NOTE] and blocked == {"running": SPO2_NOTE}
    assert "running" in allowed(db, ["asthma_controlled"], SPO2_OK)


def test_no_spo2_asks_to_check_it_first(db):
    assert draft(db, ["asthma_controlled"], {}).ask_first[0] == SPO2_ORDER
    assert SPO2_ORDER not in draft(db, ["asthma_controlled"], SPO2_OK).ask_first


def test_chest_tightness_with_no_spo2_sends_to_a_doctor_but_a_cold_does_not(ref):
    from store.models import ConditionAlias
    ref.aliases.append(ConditionAlias(source="text", phrase="asthma", code="asthma_any"))
    ctx = context(visits=[visit("2026-10-20", complaint="Chest tightness at night", diagnosis="asthma")])
    out = judge(ctx, ref)
    assert out["severity"] == "severe" and any("asthma symptoms in the complaint" in r for r in out["severe_reasons"])
    ctx = context(visits=[visit("2026-10-20", complaint="Cough and cold", diagnosis="asthma")])
    assert not any("asthma symptoms" in r for r in judge(ctx, ref)["severe_reasons"])
    ctx = context(visits=[visit("2026-10-20", complaint="Chest tightness", diagnosis="asthma", spo2=97)])
    assert not any("asthma symptoms" in r for r in judge(ctx, ref)["severe_reasons"])


# ── The obesity card (2026-11-21): "obese" with no height or weight ────────

BMI_NOTE = ("BMI not known (no height or weight recorded): floor and high-impact exercises left out until a BMI is "
            "available.")
BMI_ORDER = "No height or weight recorded: measure height and weight before approving, then Generate again."


def test_obesity_with_no_bmi_leaves_out_floor_and_high_impact(db):
    kinds = allowed(db, ["obesity"], {})
    assert not {"running", "glute_bridge", "dead_bug"} & kinds and "walk" in kinds
    _, lines = plans.reading_limits(db, ["obesity"], {})
    assert lines == [BMI_NOTE]


def test_a_measured_bmi_lifts_the_obesity_card(db):
    _, lines = plans.reading_limits(db, ["obesity"], {"bmi": {"value": 31.2, "date": "2026-10-06"}})
    assert BMI_NOTE not in lines


def test_obesity_with_no_bmi_asks_to_measure_first(db):
    assert draft(db, ["obesity"], {}).ask_first[0] == BMI_ORDER
    assert BMI_ORDER not in draft(db, ["obesity"], {"bmi": {"value": 31.2, "date": "2026-10-06"}}).ask_first


def test_bmi_reading_comes_from_the_body():
    assert plans.bmi_reading({"body": {"bmi": 31.2, "measured_on": "2026-10-06"}}) == {"value": 31.2,
                                                                                      "date": "2026-10-06"}
    assert plans.bmi_reading({"body": {"bmi": None}}) is None


# ── Cards with no reading (2026-11-21): back, knee and hip ─────────────────

BACK_ASK = ("Back red flags: numbness around the bottom or groin, a change in bladder or bowel control, or pain at "
            "night with weight loss or fever? Any of these: a doctor first.")
KNEE_ASK = "Is the knee or hip hot, red or swollen, or does it lock or give way? Hot, red and swollen: a doctor first."


def test_cards_with_no_reading_are_loaded_and_leave_nothing_out(db):
    no_reading = [c for c in cards.load(db) if not c.needs]
    assert {c.codes.split("|")[0] for c in no_reading} == {"chronic_back_pain", "arthritis_knee", "skin_fungal"}
    assert all(cards.needed(c) == [] and cards.leave_out(c) == [] for c in no_reading)
    _, lines = plans.reading_limits(db, ["arthritis_knee"], {})
    assert lines == []  # no reading, no "not known" line


def test_the_red_flag_question_always_comes_first(db):
    assert draft(db, ["chronic_back_pain"], {}).ask_first[0] == BACK_ASK
    assert draft(db, ["arthritis_knee"], SUGAR_OK).ask_first[0] == KNEE_ASK
    assert KNEE_ASK not in draft(db, ["chronic_back_pain"], {}).ask_first


def test_a_back_red_flag_sends_to_a_doctor(ref):
    from store.models import ConditionAlias
    ref.aliases.append(ConditionAlias(source="text", phrase="low back pain", code="chronic_back_pain"))
    ctx = context(visits=[visit("2026-10-20", complaint="Low back pain, loss of bowel control", diagnosis="LBA")])
    out = judge(ctx, ref)
    assert out["severity"] == "severe" and any("Back pain with a red flag" in r for r in out["severe_reasons"])
    ctx = context(visits=[visit("2026-10-20", complaint="Low back pain, worse at night", diagnosis="LBA")])
    assert not any("red flag" in r for r in judge(ctx, ref)["severe_reasons"])  # night pain alone: asked


def test_a_hot_swollen_knee_sends_to_a_doctor_but_swelling_alone_does_not(ref):
    ctx = context(visits=[visit("2026-10-20", complaint="Knee pain, hot and swollen since 2 days")])
    out = judge(ctx, ref)
    assert out["severity"] == "severe" and any("hot or red, swollen joint" in r for r in out["severe_reasons"])
    ctx = context(visits=[visit("2026-10-20", complaint="Knee pain with swelling")])
    assert not any("swollen joint" in r for r in judge(ctx, ref)["severe_reasons"])


# ── The skin cards (2026-11-21): questions only ─────────────────────────────

HANDS_ASK = "Are the hands sore or cracked? Wall Push-up puts weight on them: if so, leave it out."
BOIL_ASK = "Any boil, pus or spreading redness now? That is an infection: a doctor first."


def test_dermatitis_asks_about_the_hands_not_boils(db):
    """1123000d: dermatitis with white patches on the hands, Wall Push-up in the plan."""
    q = draft(db, ["skin_dermatitis"], {}).ask_first
    assert HANDS_ASK in q and BOIL_ASK not in q


def test_fungal_asks_about_the_hands_and_boils(db):
    """882c28d0: a boil on the buttock beside tinea."""
    q = draft(db, ["skin_fungal"], {}).ask_first
    assert q.index(HANDS_ASK) < q.index(BOIL_ASK) < q.index("Is the skin broken or oozing anywhere?")


def test_skin_cards_leave_nothing_out(db):
    _, lines = plans.reading_limits(db, ["skin_fungal", "skin_dermatitis"], {})
    assert lines == []
