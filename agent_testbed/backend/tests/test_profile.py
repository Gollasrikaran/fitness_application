"""Fix 16a (2026-11-21): the patient profile, a status per reading (never an
invented value), and the new checks: HbA1c from lab reports, a weight
that jumps and comes back, a fast pulse at several visits."""
from datetime import date

from agent.assess import _record
from agent.draft import _ASKS
from agent.profile import build_profile, profile_text, pulse_concerns, weight_concerns
from app.clinic_api import lab_readings
from store import plans

TODAY = date(2026, 11, 21)


def ctx(*vitals, age=57, bmi=None):
    return {"patient": {"age": age, "sex": "MALE"}, "body": {"bmi": bmi}, "vitals_recent": list(vitals)}


# ── HbA1c from a lab report ─────────────────────────────────────────────────

def test_hba1c_is_read_from_a_lab_report():
    """016e4c77: "HbA1c 7.6%" in an uploaded report was ignored."""
    assert lab_readings([{"name": "HbA1c", "value": "7.6 %", "status": ""}]) == {"hba1c": 7.6}
    assert lab_readings([{"name": "Glycated Haemoglobin", "value": "8.1%", "status": ""}]) == {"hba1c": 8.1}


def test_hba1c_with_another_unit_is_not_read():
    assert lab_readings([{"name": "HbA1c", "value": "60 mmol/mol", "status": ""}]) == {}


def test_hba1c_counts_for_90_days():
    vitals = [{"date": "2026-10-01", "hba1c": 7.6}]
    assert plans.latest_readings(vitals, TODAY)["hba1c"] == {"value": 7.6, "date": "2026-10-01"}
    assert plans.latest_readings(vitals, date(2027, 2, 1))["hba1c"] is None


# ── Statuses: never an invented value ───────────────────────────────────────

def test_bp_average_of_three_is_measured():
    p = build_profile(ctx({"date": "2026-10-10", "bp": "133/87"}, {"date": "2026-09-17", "bp": "130/90"},
                          {"date": "2026-08-29", "bp": "150/93"}), TODAY)
    assert p["bp"]["status"] == "measured" and p["bp"]["count"] == 3
    assert p["bp"]["text"] == "BP: 138/90 (average of 3 readings, 2026-08-29 to 2026-10-10)"


def test_one_bp_reading_says_so():
    """03cf014c: one reading of 131/90 set the limits."""
    p = build_profile(ctx({"date": "2026-10-06", "bp": "131/90"}), TODAY)
    assert p["bp"]["status"] == "one_reading" and p["bp"]["text"] == "BP: one reading, 131/90 on 2026-10-06"


def test_an_old_reading_is_too_old_not_a_value():
    """30ca6dbf: SpO2 99% on 26 Sep, window 30 days."""
    p = build_profile(ctx({"date": "2026-09-26", "spo2": 99}), TODAY)
    assert p["spo2"]["status"] == "too_old" and p["spo2"]["value"] is None
    assert p["spo2"]["text"] == "SpO2: too old (latest 99% on 2026-09-26; counts for 30 days)"


def test_a_missing_reading_stays_missing():
    """12 of 13 diabetes test patients: no sugar reading. Never filled in."""
    p = build_profile(ctx({"date": "2026-10-06", "bp": "131/90"}), TODAY)
    assert p["sugar"] == {"status": "missing", "value": None, "date": None, "window": 90,
                          "text": "Sugar: missing (never recorded)"}


def test_heights_that_differ_make_height_and_bmi_conflicting():
    """6959e408: 158 cm now, 165 cm on 1 Jun."""
    p = build_profile(ctx({"date": "2026-10-10", "height_cm": 158, "weight_kg": 78},
                          {"date": "2026-06-01", "height_cm": 165, "weight_kg": 78}, bmi=31.2), TODAY)
    assert p["height"]["status"] == "conflicting" and "165 cm on 2026-06-01" in p["height"]["text"]
    assert p["bmi"]["status"] == "conflicting" and "check the height" in p["bmi"]["text"]


def test_the_ai_reads_every_reading_with_its_status():
    c = {**ctx({"date": "2026-10-06", "bp": "131/90"}), "medicines": {}, "visits": [], "vital_flags": [],
         "alerts": {}, "history_other": [], "conditions": {"doctor_recorded": [], "long_term_conditions": [],
                                                          "health_history": []}}
    lines = _record(c, TODAY)["readings"]
    assert "BP: one reading, 131/90 on 2026-10-06" in lines and "Sugar: missing (never recorded)" in lines
    assert "HbA1c: missing (never recorded)" in lines


# ── A weight that jumps and comes back ──────────────────────────────────────

def test_a_weight_slip_between_two_agreeing_readings_is_a_concern():
    """6959e408: 71 kg on 2026-07-10, while the others are 77 to 78."""
    c = ctx({"date": "2026-07-14", "weight_kg": 78}, {"date": "2026-07-10", "weight_kg": 71},
            {"date": "2026-06-15", "weight_kg": 77})
    assert weight_concerns(c) == ["Weight recorded as 71 kg on 2026-07-10, between 77 kg (2026-06-15) and 78 kg "
                                  "(2026-07-14). Please check the weight (a recording slip, or a real change)."]
    assert build_profile(c, TODAY)["weight"]["status"] == "conflicting"


def test_a_steady_loss_is_not_a_slip():
    c = ctx({"date": "2026-10-01", "weight_kg": 72}, {"date": "2026-08-01", "weight_kg": 76},
            {"date": "2026-06-01", "weight_kg": 80})
    assert weight_concerns(c) == [] and build_profile(c, TODAY)["weight"]["status"] == "measured"


# ── A fast pulse at several visits ──────────────────────────────────────────

def test_a_fast_pulse_at_several_visits_is_asked_about():
    """6959e408: 80 in May-June, 90-96 since August; older than the 30-day reading window."""
    c = ctx({"date": "2026-10-10", "pulse": 96}, {"date": "2026-09-17", "pulse": 92},
            {"date": "2026-06-15", "pulse": 80})
    lines = pulse_concerns(c, TODAY, 183)
    assert lines == ["Pulse 90/min or above at 2 visits in the last 183 days (96 on 2026-10-10, 92 on 2026-09-17). "
                     "Not a stop on its own: please ask about it before approving (cause of the fast pulse?)."]
    assert _ASKS.search(lines[0])  # so it is in "Ask before approving" too


def test_one_fast_pulse_or_old_ones_are_not_a_concern():
    assert pulse_concerns(ctx({"date": "2026-10-10", "pulse": 96}, {"date": "2026-09-17", "pulse": 80}),
                          TODAY, 183) == []
    assert pulse_concerns(ctx({"date": "2026-03-01", "pulse": 96}, {"date": "2026-02-01", "pulse": 98}),
                          TODAY, 183) == []


def test_profile_text_lists_body_then_readings():
    lines = profile_text(build_profile(ctx({"date": "2026-10-06", "bp": "131/90", "height_cm": 153,
                                            "weight_kg": 73}, bmi=31.2), TODAY))
    assert lines[:3] == ["Height: 153 cm (2026-10-06)", "Weight: 73 kg (2026-10-06)", "BMI: 31.2"]
    assert [x.split(":")[0] for x in lines[3:]] == ["BP", "Sugar", "HbA1c", "Hb", "SpO2", "Pulse", "TSH"]


def test_a_quote_from_our_readings_summary_is_not_evidence(db):
    """03cf014c, 6959e408 (2026-11-21): "readings, BMI: "BMI: 31.2"" was accepted as evidence."""
    from agent.assess import AIAssessment, AIFinding, _check
    from agent.conditions import load_reference
    record = {"readings": ["BMI: 31.2", "Sugar: missing (never recorded)"], "visits": [{"diagnosis": "obese"}]}
    ai = AIAssessment(conditions=[AIFinding(code="obesity", quote="BMI: 31.2", where="readings, BMI"),
                                  AIFinding(code="obesity", quote="obese", where="visit 2026-10-06, diagnosis")],
                      problem="p", body_area="general", severity="moderate")
    kept, dropped, _ = _check(ai, load_reference(db), record)
    assert [f.quote for f in kept] == ["obese"] and dropped[0]["why"] == "quote not found in the record"
