"""Fix 17 F (2026-12-01): a doctor crosses out a condition that is no longer
active (e.g. tinea cured). It stops counting for choosing exercises (the
doctor's list, the warnings and the next draft), stays everywhere else, and
comes back when uncrossed or when a later visit records it again."""
from datetime import datetime, timezone

import pytest

from agent.draft import AIDraft, AIPick, AIWhyPart, AIPoint, build_draft
from store import crossed, plans
from store.models import CrossedCondition, PlanProposal

P = "p1"
DR = "dr-1"
TINEA_EVIDENCE = ['visit 2026-10-27, diagnosis: "Tinea"', 'visit 2026-09-17, diagnosis: "Tinea"']


def at(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


def cross(db, code, action, day, by=DR, note=None):
    db.add(CrossedCondition(patient_id=P, code=code, action=action, by_doctor=by, note=note, created_at=at(day)))
    db.flush()


def assessment(codes, evidence=None, bp=True):
    readings = {"bp": {"sys": 125.0, "dia": 80.0, "date": "2026-10-27"}} if bp else {}
    return {"id": "a1", "codes": codes, "severity": "moderate", "severe_reasons": [], "problem": "x",
            "body_area": "general", "concerns": [], "readings": readings,
            "conditions": [{"code": c, "name": c, "evidence": (evidence or {}).get(c, [])} for c in codes]}


# ── The state: one row per action, the latest counts ───────────────────────

def test_cross_and_uncross_keep_the_history(db):
    crossed.set_crossed(db, P, "skin_fungal", DR, True)
    assert set(crossed.state(db, P)) == {"skin_fungal"}
    crossed.set_crossed(db, P, "skin_fungal", DR, True)  # already crossed: no new row
    crossed.set_crossed(db, P, "skin_fungal", "dr-2", False)
    assert crossed.state(db, P) == {}
    assert [r.action for r in db.query(CrossedCondition).order_by(CrossedCondition.created_at)] == ["crossed", "uncrossed"]


def test_a_refer_condition_cant_be_crossed_out(db):
    with pytest.raises(ValueError):
        crossed.set_crossed(db, P, "heart_condition", DR, True)
    with pytest.raises(ValueError):
        crossed.set_crossed(db, P, "high_bp", DR, True)


def test_every_condition_crossed_out_leaves_none(db):
    assert crossed.active(["skin_fungal"], {"skin_fungal": {}}) == ["none"]
    assert crossed.active(["bp_controlled", "skin_fungal"], {"skin_fungal": {}}) == ["bp_controlled"]


# ── Back on its own: a visit after the cross-out records it again ──────────

def test_recorded_again_after_the_cross_out_is_active_again(db):
    cross(db, "skin_fungal", "crossed", "2026-12-01")
    a = assessment(["skin_fungal"], {"skin_fungal": ['visit 2026-12-15, diagnosis: "Tinea"', *TINEA_EVIDENCE]})
    assert crossed.state(db, P, a) == {}
    assert crossed.recently_back(db, P, a) == {"skin_fungal": "recorded again on 2026-12-15"}
    assert crossed.auto_uncross(db, P, a) == ["skin_fungal"]
    last = db.query(CrossedCondition).order_by(CrossedCondition.created_at.desc()).first()
    assert (last.action, last.by_doctor, last.note) == ("uncrossed", "auto", "recorded again on 2026-12-15")


def test_older_visits_dont_undo_a_cross_out(db):
    cross(db, "skin_fungal", "crossed", "2026-12-01")
    a = assessment(["skin_fungal"], {"skin_fungal": TINEA_EVIDENCE})  # latest 27 Oct
    assert set(crossed.state(db, P, a)) == {"skin_fungal"} and crossed.auto_uncross(db, P, a) == []


def test_cured_again_only_a_visit_after_the_new_cross_out_counts(db):
    """Crossed 1 Dec, back 15 Dec, crossed again 5 Jan: the 15 Dec visit no longer undoes it."""
    cross(db, "skin_fungal", "crossed", "2026-12-01")
    cross(db, "skin_fungal", "uncrossed", "2026-12-16", by="auto", note="recorded again on 2026-12-15")
    cross(db, "skin_fungal", "crossed", "2027-01-05")
    a = assessment(["skin_fungal"], {"skin_fungal": ['visit 2026-12-15, diagnosis: "Tinea"']})
    assert set(crossed.state(db, P, a)) == {"skin_fungal"}
    a2 = assessment(["skin_fungal"], {"skin_fungal": ['visit 2027-02-01, diagnosis: "Tinea"']})
    assert crossed.state(db, P, a2) == {}


# ── What it changes: only the choice of exercises ──────────────────────────

FLOOR = {"Glute Bridge", "Dead Bug", "Seated Hamstring Stretch", "Side-Lying Thigh Stretch"}


def names(xs):
    return {x["name"] for x in xs}


def test_crossing_out_tinea_brings_its_floor_exercises_back(db):
    with_tinea, _ = plans.candidates(db, ["bp_controlled", "skin_fungal"], 45, 24.0)
    without, _ = plans.candidates(db, crossed.active(["bp_controlled", "skin_fungal"], {"skin_fungal": {}}), 45, 24.0)
    assert not FLOOR & names(with_tinea) and FLOOR & names(without)


def test_a_crossed_out_conditions_card_still_applies(db):
    """No BP reading: the BP card leaves out holding exercises, even with BP crossed out."""
    active = crossed.active(["bp_controlled", "skin_fungal"], {"bp_controlled": {}})
    allowed, lines = plans.candidates(db, active, 45, 24.0, {}, card_codes=["bp_controlled", "skin_fungal"])
    assert "Wall Sit" not in names(allowed) and any(l.startswith("BP not known") for l in lines)


def test_the_doctors_warnings_follow_the_cross_out(db):
    bridge = [{"activity_type": "glute_bridge", "sets": 2, "amount": 5}]
    assert plans.doctor_warnings(db, bridge, ["skin_fungal"])
    assert not plans.doctor_warnings(db, bridge, crossed.active(["bp_controlled", "skin_fungal"], {"skin_fungal": {}}),
                                     {"bp": {"sys": 125.0, "dia": 80.0, "date": "2026-10-27"}},
                                     card_codes=["bp_controlled", "skin_fungal"])


def ai_with_tinea_parts(seen):
    def ask(_a, patient, _allowed, _facts=None):
        seen["patient"] = patient
        return AIDraft(exercises=[AIPick(activity_type="walk", parts=[
                           AIWhyPart(condition="bp_controlled", text="lowers resting BP about 4-5 mmHg"),
                           AIWhyPart(condition="skin_fungal", text="walk when it is cool")])],
                       instructions="Go slowly.",
                       points=[AIPoint(condition="skin_fungal", text="walk when cool"),
                               AIPoint(condition="bp_controlled", text="walking helps BP")])
    return ask


def test_the_next_draft_leaves_the_crossed_condition_out_of_the_exercises_only(db):
    seen = {}
    x = {"skin_fungal": {"by": DR, "at": "2026-12-01", "by_name": "Dr. Rao"}}
    p = build_draft(db, P, assessment(["bp_controlled", "skin_fungal"]), {"age": 45, "sex": "F", "bmi": 24.0},
                    ask_ai=ai_with_tinea_parts(seen), crossed=x)
    assert p.source == "ai", p.reason
    # the exercises: tinea doesn't count (its why part is dropped, its floor exercises may be chosen)
    assert p.exercises[0]["why"] == "BP: lowers resting BP about 4-5 mmHg"
    # "Why this draft": the one line, no point for tinea
    assert "- skin_fungal: crossed out by Dr. Rao on 2026-12-01; not used to choose exercises." \
        in p.reason.splitlines()  # the test names conditions by their code
    assert "walk when cool" not in p.reason
    # everything else still has it
    assert p.conditions == ["bp_controlled", "skin_fungal"] and "This draft is for: bp_controlled, skin_fungal." in p.reason
    assert any("skin" in q.lower() for q in p.ask_first)
    # the AI was told, and the draft keeps what was crossed out
    assert {"code": "skin_fungal", "name": "skin_fungal", "crossed_out": True} in \
        __import__("agent.draft", fromlist=["patient_for_ai"]).patient_for_ai(
            assessment(["bp_controlled", "skin_fungal"]), seen["patient"])["conditions"]
    assert p.crossed_out == [{"code": "skin_fungal", "by": DR, "at": "2026-12-01"}]


# ── The buttons and approval ───────────────────────────────────────────────

def test_the_buttons_say_what_each_condition_leaves_out(db):
    out = plans.condition_buttons(db, ["bp_controlled", "skin_fungal", "high_bp"], {"bp_controlled": "BP above target"},
                                  {"skin_fungal": {"by": DR, "at": "2026-12-01", "note": None}}, {},
                                  {"bp": {"sys": 150.0, "dia": 95.0, "date": "2026-10-27"}})
    by = {c["code"]: c for c in out["conditions"]}
    assert by["bp_controlled"]["name"] == "BP above target" and by["bp_controlled"]["crossable"]
    assert set(by["skin_fungal"]["left_out"]) == FLOOR and by["skin_fungal"]["crossed"]["at"] == "2026-12-01"
    assert not by["high_bp"]["crossable"]  # refer: locked
    assert any("Neck Hold" in f["left_out"] for f in out["fixed"])  # the reading: can't be crossed out


def test_approval_keeps_what_was_crossed_out(db):
    p = PlanProposal(patient_id=P, kind="starter", source="ai", instructions="x", exercises=[], reason="r",
                     conditions=["skin_fungal"])
    db.add(p)
    db.flush()
    plan = plans.approve(db, p, DR, None, None, None, [{"code": "skin_fungal", "by": DR, "at": "2026-12-01"}])
    assert plan.crossed_out == [{"code": "skin_fungal", "by": DR, "at": "2026-12-01"}]
