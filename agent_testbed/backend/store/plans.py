"""Exercise plans: the safety rules every draft must follow, and the doctor's
review. Ported from medical_agent/backend/app/agent/plans.py (see
medical_agent/EXERCISE_ALLOCATION.md). agent.draft turns an assessment into
a draft using what is here.

Every draft is a PlanProposal that waits for a doctor. Only an approved one
becomes a Plan, which is what the patient sees and follows.

- candidates(): the exercises the safety grid allows for *all* the patient's
  conditions, most useful first, at the starting doses (POC values, not clinically reviewed yet).
- starter_exercises(): the rule-built plan (no AI), the fallback when the
  AI can't draft one.
- violations(): why a draft breaks the rules. Every AI or rules draft is
  checked before it is saved, and one that breaks them is never saved.
- Doctor edits are different: the doctor has the final say. The grid never
  blocks them; doctor_warnings() shows a small warning instead.
- reading_limits(): what the patient's latest readings (BP, sugar, Hb,
  SpO2, resting pulse) rule out (data/reading_rules.csv, by exercise property). Applied like the grid: AI
  and rules drafts never hold a ruled-out exercise; the doctor gets a warning.

Plans never get harder on their own. A "refer" condition allows no exercise:
the doctor writes the plan.
"""
from __future__ import annotations

import operator
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from store import cards as condition_cards
from store.models import Assessment, Condition, Exercise, Plan, PlanProposal, ReadingRule, SafetyRule, TimeWindow

# PROVISIONAL thresholds so we can build; the doctor confirms or replaces them.
OLDER_AGE = 60         # at or above: high-impact and floor exercises left out, doses one step lower
HIGH_BMI = 30.0        # at or above: high-impact and floor exercises left out (Exercise.impact, Exercise.position)
# Underweight (2026-11-13; QUESTIONS_FOR_DOCTOR.md 1b, research/SOURCES_LOW_BP_UNDERWEIGHT_CKD.md):
UNDERWEIGHT_BMI = 18.5  # below: vigorous left out, strength and balance first, a concern for the doctor
SEVERE_THIN_BMI = 16.0  # below: a doctor writes the plan (agent/routing.py)
MAX_EXERCISES = 5      # in any draft the agent makes
# Hand or wrist pain (2026-11-17, research/JOINT_AND_BACK_PAIN.md): only these
# patients are offered hand exercises (Exercise.body_part "hand").
HAND_CODES = {"hand_pain", "carpal_tunnel"}
# Walking is the core of the plan for BP, diabetes and asthma (research/*.md):
# the first of these the patient is allowed always leads a draft, and the
# others are left out (they repeat it). Marching is walking indoors.
CORE_AEROBIC = ("walk", "march_in_place", "seated_march")

# Which reading counts: the latest, if within its window. No recent reading
# means no reading rule; what a missing reading means for a condition is on
# its card (data/condition_cards.csv, fix 16): never an assumed number.
READING_DAYS = 90
# Each reading's window (2026-11-13, POC; data/time_windows.csv, rows
# "reading", overrides these): SpO2 and pulse change within days (a fever
# lowers SpO2 and raises the pulse), BP and sugar over weeks, Hb over months.
# The same for a vital or a lab result from an uploaded report.
READING_WINDOWS = {"bp": 90, "sugar": 90, "hba1c": 90, "hb": 180, "spo2": 30, "pulse": 30, "tsh": 90}
# The doctor may include older readings when generating a plan. An older
# reading can only make the plan stricter: the rules only ever rule things
# out, and an old BP reading counts only if high (else BP stays not known:
# the BP card's leave-out applies).
READING_DAY_CHOICES = (90, 180, 365)
BP_CODES = {"bp_controlled", "high_bp", "bp_any"}
BP_TARGET = (140.0, 90.0)  # at or above: "above target" (the 140-159/90-99 band of data/reading_rules.csv)


# ── Reading ─────────────────────────────────────────────────────────────────

def latest_plan(db: Session, patient_id: str) -> Plan | None:
    return db.scalars(select(Plan).where(Plan.patient_id == patient_id)
                      .order_by(Plan.created_at.desc()).limit(1)).first()


def pending_proposal(db: Session, patient_id: str) -> PlanProposal | None:
    return db.scalars(select(PlanProposal).where(PlanProposal.patient_id == patient_id,
                                                 PlanProposal.status == "pending")
                      .order_by(PlanProposal.created_at.desc()).limit(1)).first()


def plan_dict(p: Plan | None) -> dict | None:
    if p is None:
        return None
    return {"id": p.id, "doctor_id": p.doctor_id, "instructions": p.instructions, "exercises": p.exercises,
            "conditions": p.conditions, "given_on": p.created_at.date().isoformat(),
            "minutes_per_week": minutes_per_week(p.exercises)}


def _num(value) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def dose_text(sets: int, amount: float, unit: str, kind: str | None, per_side: bool) -> str:
    """The dose in plain words for the patient, e.g. "2 sets × 5 repetitions,
    each side", "2 sets × hold 10 seconds", "1 km", "5 minutes"."""
    if kind == "reps" or unit == "count":
        each = f"{_num(amount)} repetitions"
    elif kind == "hold" or unit == "sec":
        each = f"hold {_num(amount)} seconds"
    elif unit == "min":
        each = f"{_num(amount)} minutes"
    else:
        each = f"{_num(amount)} {unit}"
    text = each if kind in ("distance", "time") and sets == 1 else f"{sets} sets × {each}"
    return text + (", each side" if per_side else "")


def patient_plan(db: Session, p: Plan | None, doctor_name: str | None) -> dict | None:
    """What the patient sees: the approved doses, with each exercise's fixed
    details (rest, each side, steps) from the exercise table. Nothing about
    drafts, conditions or the assessment."""
    if p is None:
        return None
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    exercises, weekly = [], []
    for x in p.exercises:
        ex = by_type.get(x.get("activity_type"))
        per_side = bool(ex and ex.per_side)
        rest = ex.rest_seconds if ex and ex.rest_seconds and x["sets"] > 1 else None
        # A plan approved before fix 14 has no days: the exercise's default.
        days = x.get("days_per_week") or (ex.days_per_week if ex else None)
        weekly.append({**x, "days_per_week": days})
        exercises.append({"name": x.get("name") or (ex.display_name if ex else x.get("activity_type")),
                          "dose": dose_text(x["sets"], x["amount"], x.get("unit") or (ex.amount_unit if ex else ""),
                                            ex.prescription_type if ex else None, per_side),
                          "how_often": days_text(days), "effort": ex.effort if ex else "",
                          "rest_seconds": rest, "steps": list(ex.instructions) if ex else [],
                          "notes": x.get("notes") or ""})
    review_on = (p.created_at + timedelta(days=review_days(db))).date().isoformat()
    return {"doctor_name": doctor_name, "given_on": p.created_at.date().isoformat(),
            "instructions": p.instructions, "exercises": exercises,
            "minutes_per_week": minutes_per_week(weekly), "review_on": review_on}


def proposal_dict(p: PlanProposal | None, full: bool = False) -> dict | None:
    if p is None:
        return None
    out = {"id": p.id, "kind": p.kind, "source": p.source, "status": p.status, "assessment_id": p.assessment_id,
           "requested_on": p.created_at.date().isoformat()}
    if full:  # for the doctor; the patient only sees the status
        out |= {"instructions": p.instructions, "exercises": p.exercises, "changes": p.changes,
                "minutes_per_week": minutes_per_week(p.exercises),
                "ask_first": p.ask_first or [],
                "reason": p.reason, "reason_details": p.reason_details or "", "conditions": p.conditions,
                "crossed_out": p.crossed_out or [], "main_condition": p.main_condition, "patient_note": p.patient_note,
                "review_note": p.review_note}
    return out


# ── The rules ───────────────────────────────────────────────────────────────

# A research line's prefix: the condition, not its control, which the
# assessment decides and may name differently ("BP above target", "Diabetes,
# control not known"; fix 09, 2026-11-20).
EVIDENCE_NAMES = {"bp_controlled": "BP", "diabetes_controlled": "Diabetes", "asthma_controlled": "Asthma"}


# Short labels for an exercise's why, "BP: … · Weight: …" (fix 17 C, shortened 2026-12-01: the doctor
# reads it in seconds). Codes not here use the plain name without brackets.
WHY_LABELS = {**EVIDENCE_NAMES, "obesity": "Weight", "skin_fungal": "Tinea", "skin_dermatitis": "Skin",
              "chronic_back_pain": "Back", "herniated_disk": "Back", "degenerative_disc": "Back",
              "spinal_stenosis": "Back", "spondylosis": "Back", "arthritis_knee": "Knee", "arthritis_hip": "Hip",
              "hand_pain": "Hands", "carpal_tunnel": "Hands", "prediabetes": "Prediabetes",
              "high_cholesterol": "Cholesterol", "hypothyroid": "Thyroid", "bursitis": "Hip",
              "sprain_strain": "Sprain", "depression": "Mood", "anxiety": "Mood", "pcos": "PCOS", "gout": "Gout"}


def condition_labels(db: Session, codes: list[str]) -> dict[str, str]:
    """Short labels for an exercise's why (fix 17 C): "BP", "Weight", "Tinea"…,
    else the plain name without brackets."""
    return {c.code: WHY_LABELS.get(c.code) or re.sub(r"\s*\(.*?\)", "", c.display_name)
            for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}


def approved_exercises(db: Session, codes: list[str]) -> list[dict]:
    """Exercises allowed for *every* condition. Fails closed: a "refer"
    condition allows nothing; a missing rule means not approved; "avoid" for
    any condition excludes it; "modify" carries its note along."""
    conditions = db.scalars(select(Condition).where(Condition.code.in_(codes))).all()
    if not conditions or any(c.bucket == "refer" for c in conditions):
        return []
    rules: dict[str, dict[str, SafetyRule]] = defaultdict(dict)
    for rule in db.scalars(select(SafetyRule).where(SafetyRule.condition_code.in_(codes))):
        rules[rule.activity_type][rule.condition_code] = rule
    approved = []
    for ex in db.scalars(select(Exercise).order_by(Exercise.display_name)):
        by_condition = rules.get(ex.activity_type, {})
        if set(by_condition) != set(codes) or any(r.verdict == "avoid" for r in by_condition.values()):
            continue
        notes = [r.note for r in by_condition.values() if r.verdict == "modify" and r.note]
        names = {c.code: EVIDENCE_NAMES.get(c.code) or re.sub(r"\s*\(.*?\)", "", c.display_name)
                 for c in conditions}  # "Fungal skin infection (tinea)" -> "Fungal skin infection"
        benefits = [f"{names[code]}: {by_condition[code].benefit}" for code in codes
                    if code in by_condition and by_condition[code].benefit]
        approved.append({"activity_type": ex.activity_type, "display_name": ex.display_name,
                         "unit": ex.amount_unit, "default_sets": ex.default_sets,
                         "default_amount": ex.default_amount, "verdict": "modify" if notes else "safe",
                         "notes": notes, "benefits": benefits,
                         # per condition, for checking the AI's "why" part by part (fix 17 C)
                         "benefit_by_code": {code: by_condition[code].benefit for code in codes
                                             if code in by_condition and by_condition[code].benefit}})
    return approved


def _usefulness(db: Session, codes: list[str]) -> dict[str, int]:
    """Best (lowest) rank per exercise across the patient's conditions."""
    rows = db.execute(select(SafetyRule.activity_type, func.min(SafetyRule.usefulness_rank))
                      .where(SafetyRule.condition_code.in_(codes), SafetyRule.verdict != "avoid",
                             SafetyRule.usefulness_rank.is_not(None))
                      .group_by(SafetyRule.activity_type)).all()
    return dict(rows)


def candidates(db: Session, codes: list[str], age: int | None,
               bmi: float | None, readings: dict | None = None,
               card_codes: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """Every exercise allowed for this patient, most suitable first, at its
    starting dose; and a line per provisional profile rule that changed them.
    Entries: {activity_type, name, unit, sets, amount, notes, verdict}."""
    out, rules, _ = candidates_detail(db, codes, age, bmi, readings, card_codes)
    return out, rules


def candidates_detail(db: Session, codes: list[str], age: int | None, bmi: float | None,
                      readings: dict | None = None,
                      card_codes: list[str] | None = None) -> tuple[list[dict], list[str], list[dict]]:
    """candidates(), and what the readings and the age / BMI rules left out,
    one group per reason: [{line, names}] (line: as in the rules lines), for
    "Why this draft" (fix 17 B). The safety grid's "avoid" per condition come
    first (6959e408: the AI said tinea left nothing out; the grid avoids 4
    floor exercises for it)."""
    groups: list[dict] = []
    display = {c.code: c.display_name for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}
    exercise_names = {e.activity_type: e.display_name for e in db.scalars(select(Exercise))}
    avoided: dict[str, list[str]] = defaultdict(list)
    for r in db.scalars(select(SafetyRule).where(SafetyRule.condition_code.in_(codes), SafetyRule.verdict == "avoid")
                        .order_by(SafetyRule.activity_type)):
        avoided[r.condition_code].append(exercise_names.get(r.activity_type, r.activity_type))
    for code in codes:
        if avoided.get(code):
            groups.append({"line": f"Not advised for {display.get(code, code)}: {', '.join(avoided[code])}.",
                           "names": avoided[code]})
    approved = approved_exercises(db, codes)
    blocked, reading_lines = reading_limits(db, codes, readings, card_codes)
    names = {e["activity_type"]: e["display_name"] for e in approved}
    rules: list[str] = []
    for why in reading_lines:  # say what each reading rule took out of this patient's list
        out_now = [names[k] for k, w in blocked.items() if w == why and k in names]
        if out_now:
            rules.append(f"{why} Left out: {', '.join(out_now)}.")
            groups.append({"line": rules[-1], "names": out_now})
    approved = [e for e in approved if e["activity_type"] not in blocked]
    ranks = _usefulness(db, codes)
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    if not HAND_CODES & set(codes):  # hand exercises only for hand or wrist pain (the doctor can still add them)
        approved = [e for e in approved if by_type[e["activity_type"]].body_part != "hand"]
    older = age is not None and age >= OLDER_AGE
    if older or (bmi is not None and bmi >= HIGH_BMI):
        why = f"age {age} >= {OLDER_AGE}" if older else f"BMI {bmi} >= {HIGH_BMI:g}"
        # Floor: getting down and up again is hard for older or heavier patients.
        for what, left_out in (("high impact", lambda ex: ex.impact == "high"),
                               ("on the floor", lambda ex: ex.position == "floor")):
            dropped = [e["display_name"] for e in approved if left_out(by_type[e["activity_type"]])]
            approved = [e for e in approved if not left_out(by_type[e["activity_type"]])]
            if dropped:
                rules.append(f"{', '.join(dropped)} left out ({what}): {why} (provisional rule)")
                groups.append({"line": rules[-1], "names": dropped})
    thin = bmi is not None and bmi < UNDERWEIGHT_BMI
    if thin:
        dropped = [e["display_name"] for e in approved if by_type[e["activity_type"]].intensity == "vigorous"]
        approved = [e for e in approved if by_type[e["activity_type"]].intensity != "vigorous"]
        if dropped:
            rules.append(f"{', '.join(dropped)} left out (vigorous): BMI {bmi} < {UNDERWEIGHT_BMI:g}, "
                         "underweight (provisional rule)")
            groups.append({"line": rules[-1], "names": dropped})
        if any(by_type[e["activity_type"]].exercise_type in ("strength", "balance") for e in approved):
            rules.append(f"Strength and balance exercises first: BMI {bmi} < {UNDERWEIGHT_BMI:g}, "
                         "underweight (provisional rule)")
    # Underweight: strength and balance first (light strength work is what's advised).
    first = lambda e: not (thin and by_type[e["activity_type"]].exercise_type in ("strength", "balance"))
    # "safe" before "modify": a starter plan stays moderate.
    approved.sort(key=lambda e: (e["verdict"] == "modify", first(e), ranks.get(e["activity_type"], 99),
                                 by_type[e["activity_type"]].priority_order))
    out = []
    for e in approved:
        amount, step = e["default_amount"], by_type[e["activity_type"]].progression_step
        if older and amount - step >= step - 1e-9:
            amount = round(amount - step, 2)
        ex = by_type[e["activity_type"]]
        out.append({"activity_type": e["activity_type"], "name": e["display_name"], "unit": e["unit"],
                    "sets": e["default_sets"], "amount": amount, "notes": " ".join(e["notes"]),
                    # research lines, per condition; one about older people only at OLDER_AGE+ (fix 09)
                    "verdict": e["verdict"], "days_per_week": by_type[e["activity_type"]].days_per_week,
                    "effort": by_type[e["activity_type"]].effort, "benefits": [b for b in e["benefits"] if older or "older people" not in b],
                    "benefit_by_code": {c: b for c, b in e["benefit_by_code"].items() if older or "older people" not in b},
                    # for plan_slots(): the exercise's type, body part and usefulness for these conditions
                    "exercise_type": ex.exercise_type, "body_part": ex.body_part or "",
                    "rank": (ranks.get(e["activity_type"]) or 99, ex.priority_order)})
    if older and out:
        rules.append(f"Doses one step below the defaults: age {age} >= {OLDER_AGE} (provisional rule)")
    return out, rules, groups


def plan_entry(e: dict) -> dict:
    """An exercise as it is stored in a plan (with days a week since fix 14)."""
    return {k: e[k] for k in ("activity_type", "name", "unit", "sets", "amount", "notes", "days_per_week")}


# ── The weekly plan (fix 14, 2026-11-20) ────────────────────────────────────

REVIEW_DAYS = 28  # data/time_windows.csv, row review/plan, overrides it


def review_days(db: Session) -> int:
    row = db.scalars(select(TimeWindow).where(TimeWindow.what == "review", TimeWindow.counts_from == "plan")).first()
    return (row.days if row and row.days else None) or REVIEW_DAYS


def minutes_per_week(exercises: list[dict]) -> int:
    """The walking-type minutes a week: minutes x sets x days (the exercises
    dosed in minutes). The research benefits come from about 150 a week."""
    return int(sum(x["amount"] * x["sets"] * (x.get("days_per_week") or 0)
                   for x in exercises if x.get("unit") == "min" and x.get("activity_type") in CORE_AEROBIC + ("running",)))


def days_text(days: int | None) -> str:
    return "" if not days else "every day" if days >= 7 else f"{days} days a week"


def starter_exercises(db: Session, codes: list[str], age: int | None, bmi: float | None,
                      readings: dict | None = None, card_codes: list[str] | None = None,
                      shape: dict | None = None) -> tuple[list[dict], list[str]]:
    """The rule-built plan (no AI): the balanced plan of plan_slots(), each
    slot's best fit; and a line per provisional profile rule that changed it."""
    allowed, rules = candidates(db, codes, age, bmi, readings, card_codes)
    return [plan_entry(e) for e in balanced_plan(allowed, shape=shape)], rules


# ── A balanced plan (2026-11-16; EXERCISE_FIT_TRACKER.md step 5) ────────────
# Every draft: walking-type first (CORE_AEROBIC), then one exercise per slot,
# breathing last as the cool-down. Holding exercises (isometric) are never a
# slot: they raise BP; the doctor can still add them.
SLOTS = (
    ("leg strength", lambda e: e["exercise_type"] == "strength" and e["body_part"] in ("lower", "core")),
    ("upper-body strength", lambda e: e["exercise_type"] == "strength" and e["body_part"] == "upper"),
    ("balance", lambda e: e["exercise_type"] == "balance"),
    ("breathing", lambda e: e["exercise_type"] == "breathing"),
)
# When the balance slot has nothing allowed, a gentle movement takes its place.
SLOT_STANDINS = {"balance": lambda e: e["exercise_type"] in ("mobility", "stretch") and e["body_part"] != "hand"}
OPTIONS_PER_SLOT = 3  # the AI may choose among the best few of a slot
# A hand patient's plan (HAND_CODES): the hand slot takes the upper-body
# slot's place (Wall Push-up puts weight on the hands).
HAND_SLOT = ("hand", lambda e: e["body_part"] == "hand")

# Fix 20 (2026-12-03): the balance slot follows the patient. Our research
# backs balance at 60+ (ADA for diabetes; WHO from 65) and when under-weight
# (frailty), and a plan with no main condition keeps the general shape.
# Otherwise that place goes to an exercise our research links to the main
# condition (fix 19): strength, mobility or stretch (walking and breathing
# have their own places), never a hold or a hand exercise. None allowed: balance stays.
MAIN_SLOT = "main condition"
MAIN_SLOT_TYPES = ("strength", "mobility", "stretch")
# Fix 22 B (2026-12-03): for these main conditions the strongest condition-specific
# evidence is breathing exercises (asthma: Cochrane, Santino 2020), strength only
# general guidance (EAACI 2025). The main-condition place then takes a second
# breathing exercise with a research line, never the breathing slot's own best.
MAIN_SLOT_BREATHING_FIRST = frozenset({"asthma_controlled"})


def plan_shape(main: list[str], age: int | None, bmi: float | None) -> dict:
    """{"balance": keep the balance slot, "main": the main condition codes}.
    An unknown age keeps balance (it may be 60+)."""
    keep = (not main or age is None or age >= OLDER_AGE or (bmi is not None and bmi < UNDERWEIGHT_BMI))
    return {"balance": keep, "main": list(main)}


def _slot_list(shape: dict | None) -> tuple:
    if not shape or shape.get("balance", True):
        return SLOTS
    main = set(shape.get("main") or [])
    types = MAIN_SLOT_TYPES + (("breathing",) if main & MAIN_SLOT_BREATHING_FIRST else ())
    fits = lambda e: (bool(main & set(e.get("benefit_by_code") or {})) and e["exercise_type"] in types
                      and e["body_part"] != "hand")
    return tuple((MAIN_SLOT, fits) if n == "balance" else (n, f) for n, f in SLOTS)


def main_slot_used(allowed: list[dict], shape: dict | None) -> bool:
    """Whether the balance slot was given to the main condition (fix 20)."""
    return any(name == MAIN_SLOT for name, _ in plan_slots(allowed, shape))


def plan_slots(allowed: list[dict], shape: dict | None = None) -> list[tuple[str, list[dict]]]:
    """The plan's slots after the core exercise: (slot name, options), best
    fit first. Within a slot the usefulness rank decides, "safe" or "modify"
    alike (a "modify" keeps its caution note). An empty slot is left out;
    the plan is then filled up to MAX_EXERCISES with the best-ranked other
    allowed exercises ("other"), never a holding one, another walking one or
    a hand one. When hand exercises are allowed (a hand patient, see
    candidates()), the hand slot replaces the upper-body strength slot.
    `shape` (plan_shape(), fix 20): without balance, the balance slot is the
    main condition's; with no option there, it is balance again. None: as before."""
    pool = [e for e in allowed if e["activity_type"] not in CORE_AEROBIC and e["exercise_type"] != "isometric"]
    by_rank = lambda options: sorted(options, key=lambda e: e["rank"])
    hand = any(HAND_SLOT[1](e) for e in pool)
    slots, used = [], set()
    for name, fits in (HAND_SLOT if hand and n == "upper-body strength" else (n, f) for n, f in _slot_list(shape)):
        options = by_rank(e for e in pool if fits(e))
        if name == MAIN_SLOT:
            options = [e for e in options if e["activity_type"] not in used]
            breathing = by_rank(e for e in pool if e["exercise_type"] == "breathing")
            keep = breathing[0]["activity_type"] if breathing else None  # the breathing slot's own best (fix 22 B)
            second = [e for e in options if e["exercise_type"] == "breathing" and e["activity_type"] != keep]
            options = second or [e for e in options if e["exercise_type"] != "breathing"]
        if not options and name == MAIN_SLOT:  # nothing for the main condition: balance after all
            name, fits = next((n, f) for n, f in SLOTS if n == "balance")
            options = by_rank(e for e in pool if fits(e))
        if not options and name in SLOT_STANDINS:
            options = by_rank(e for e in pool if SLOT_STANDINS[name](e))
        options = [e for e in options if e["activity_type"] not in used][:OPTIONS_PER_SLOT]
        if options:
            slots.append((name, options))
            used.update(e["activity_type"] for e in options)  # offered once only: no repeats across slots
    room = MAX_EXERCISES - bool(core_exercise(allowed)) - len(slots)
    for e in by_rank(e for e in pool if e["activity_type"] not in used and e["body_part"] != "hand")[:max(room, 0)]:
        slots.insert(len(slots) - (slots[-1][0] == "breathing" if slots else 0), ("other", [e]))  # breathing stays last
        used.add(e["activity_type"])
    return slots


def balanced_plan(allowed: list[dict], picks: dict[str, str] | None = None, shape: dict | None = None) -> list[dict]:
    """The core exercise, then one exercise per slot: `picks` (slot name ->
    activity_type, one of that slot's options) or the slot's best fit."""
    core = core_exercise(allowed)
    chosen = [core] if core else []
    for name, options in plan_slots(allowed, shape):
        pick = (picks or {}).get(name)
        chosen.append(next((e for e in options if e["activity_type"] == pick), options[0]))
    return chosen[:MAX_EXERCISES]


def core_exercise(allowed: list[dict]) -> dict | None:
    """The walking-type exercise every draft starts with: the first of
    CORE_AEROBIC the patient is allowed, or None."""
    return next((e for kind in CORE_AEROBIC for e in allowed if e["activity_type"] == kind), None)



def violations(db: Session, exercises: list[dict], codes: list[str],
               readings: dict | None = None, card_codes: list[str] | None = None) -> list[str]:
    """Why a draft breaks the safety rules; empty when it doesn't. Fails
    closed: an unknown exercise or condition, a missing rule, "avoid" for any
    condition, a "refer" condition, a dose outside 1..max, or an exercise
    the patient's readings rule out is a violation."""
    problems = []
    blocked, _ = reading_limits(db, codes, readings, card_codes)
    conditions = {c.code: c for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}
    if not codes or set(codes) - set(conditions):
        problems.append(f"unknown condition codes: {sorted(set(codes) - set(conditions)) or 'none given'}")
    refer = [c.display_name for c in conditions.values() if c.bucket == "refer"]
    if refer and exercises:
        problems.append(f"exercises drafted for a condition that needs a doctor: {', '.join(refer)}")
    if len(exercises) > MAX_EXERCISES:
        problems.append(f"{len(exercises)} exercises: at most {MAX_EXERCISES}")
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    verdicts: dict[str, dict[str, str]] = defaultdict(dict)
    for r in db.scalars(select(SafetyRule).where(SafetyRule.condition_code.in_(codes))):
        verdicts[r.activity_type][r.condition_code] = r.verdict
    seen = set()
    for x in exercises:
        kind = x.get("activity_type")
        ex = by_type.get(kind)
        if ex is None:
            problems.append(f"{kind}: not one of our exercises")
            continue
        if kind in seen:
            problems.append(f"{ex.display_name}: listed twice")
        seen.add(kind)
        if kind in blocked:
            problems.append(f"{ex.display_name}: {blocked[kind]}")
        for code in codes:
            verdict = verdicts[kind].get(code)
            if verdict in (None, "avoid"):
                problems.append(f"{ex.display_name}: {verdict or 'no safety rule'} for {code}")
        sets, amount = x.get("sets"), x.get("amount")
        if isinstance(sets, bool) or not isinstance(sets, int) or not 1 <= sets <= ex.max_sets:
            problems.append(f"{ex.display_name}: {sets} sets (allowed 1 to {ex.max_sets})")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount <= ex.max_amount:
            problems.append(f"{ex.display_name}: {amount} {ex.amount_unit} (allowed up to {ex.max_amount:g})")
        days = x.get("days_per_week")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 7):
            problems.append(f"{ex.display_name}: {days} days a week (allowed 1 to 7)")
    return problems


def condition_names(db: Session, codes: list[str]) -> dict[str, str]:
    return {c.code: c.display_name for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}


def pending_superseded(db: Session, patient_id: str) -> None:
    """A new draft replaces the one waiting for review."""
    pending = pending_proposal(db, patient_id)
    if pending is not None:
        pending.status = "superseded"


# ── Rules by reading (BP, sugar, Hb, SpO2, resting pulse) ────────────────────

# Readings outside these ranges are typing errors, not readings, and are skipped.
_PLAUSIBLE = {"sugar": (20, 800), "hba1c": (3, 20), "hb": (2, 25), "spo2": (50, 100), "pulse": (25, 250),
              "tsh": (0.001, 200)}
_VITAL_KEYS = {"sugar": ("sugar_mg_dl", "fasting_sugar_mg_dl", "nonfasting_sugar_mg_dl"), "hba1c": ("hba1c",), "hb": ("hb",),
               "spo2": ("spo2",), "pulse": ("pulse",), "tsh": ("tsh",)}
_UNITS = {"sugar": " mg/dL", "hba1c": "%", "hb": " g/dL", "spo2": "%", "pulse": "/min", "tsh": " mIU/L"}
_OPS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}


def _reading(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _age(v: dict, today: date) -> int:
    return (today - date.fromisoformat(str(v["date"])[:10])).days


def _dated(reading: dict, v: dict, today: date, window: int) -> dict:
    """The reading with its date, marked "older" when past its own window
    (an older reading the doctor included)."""
    out = {**reading, "date": str(v["date"])[:10]}
    if _age(v, today) > window:
        out["older"] = True
    return out


def _window(metric: str, days: int, windows: dict | None) -> tuple[int, int]:
    """(the metric's own window, how far back to look): the doctor's choice
    above READING_DAYS can only lengthen it."""
    own = (windows or {}).get(metric) or READING_WINDOWS[metric]
    return own, max(own, days) if days > READING_DAYS else own


BP_AVERAGE_OF = 3  # BP is the average of the latest readings on this many dates (fix 03, 2026-11-20)


def bp_of(v: dict) -> tuple[float, float] | None:
    sys_, dia = _reading(v.get("bp_sys")), _reading(v.get("bp_dia"))
    if sys_ is None or dia is None:
        m = re.match(r"\s*(\d{2,3})\s*/\s*(\d{2,3})", str(v.get("bp") or ""))
        sys_, dia = (float(m[1]), float(m[2])) if m else (None, None)
    return (sys_, dia) if sys_ and dia else None


def _whole(x: float) -> float:
    return float(int(x + 0.5))


def latest_bp(vitals: list[dict], today: date, days: int = READING_DAYS, windows: dict | None = None) -> dict | None:
    """The patient's BP for the rules: the average of the latest readings on
    up to BP_AVERAGE_OF dates within BP's window (one reading per date: the
    clinic often has two records a day). {"sys", "dia", "date"} (date: the
    newest), plus "count", "from" (the oldest date) and "readings" when it
    averages several. Guidelines judge BP from the average of readings on
    two or more visits, not one (ESC 2024; decided 2026-11-20, fix 03).
    No reading within the window: with older readings included (days >
    READING_DAYS), the newest older one counts only if high."""
    own, look_back = _window("bp", days, windows)
    found: dict[str, tuple[dict, float, float]] = {}
    for v in vitals:
        bp = bp_of(v)
        if bp and v.get("date"):
            day = str(v["date"])[:10]
            if day not in found:
                found[day] = (v, *bp)
    dated = sorted(found.items(), reverse=True)
    recent = [(day, v, s, d) for day, (v, s, d) in dated if _age(v, today) <= own][:BP_AVERAGE_OF]
    if not recent:
        if dated:
            v, sys_, dia = dated[0][1]
            if _age(v, today) <= look_back and (sys_ >= BP_TARGET[0] or dia >= BP_TARGET[1]):
                return _dated({"sys": sys_, "dia": dia}, v, today, own)
        return None
    newest = recent[0][1]
    if len(recent) == 1:
        return _dated({"sys": recent[0][2], "dia": recent[0][3]}, newest, today, own)
    return {**_dated({"sys": _whole(sum(r[2] for r in recent) / len(recent)),
                      "dia": _whole(sum(r[3] for r in recent) / len(recent))}, newest, today, own),
            "count": len(recent), "from": recent[-1][0],
            "readings": [f"{s:g}/{d:g} on {day}" for day, _, s, d in recent]}


def _latest_value(vitals: list[dict], today: date, metric: str, days: int = READING_DAYS,
                  windows: dict | None = None) -> dict | None:
    """The newest plausible reading of one metric, if within its window (a
    vital or a lab result alike): {"value", "date"}; for sugar {"high",
    "low", "date"} (a visit can have a fasting and a random sugar: the rules
    test the highest and the lowest)."""
    own, look_back = _window(metric, days, windows)
    lo, hi = _PLAUSIBLE[metric]
    for v in vitals:
        keys = [k for k in _VITAL_KEYS[metric] if (x := _reading(v.get(k))) is not None and lo <= x <= hi]
        if keys and v.get("date"):
            if _age(v, today) > look_back:
                return None
            values = [_reading(v[k]) for k in keys]
            if metric == "sugar":
                return _dated({"high": max(values), "low": min(values)}, v, today, own)
            return _dated({"value": values[0]}, v, today, own)
    return None


def latest_readings(vitals: list[dict], today: date, days: int = READING_DAYS, windows: dict | None = None) -> dict:
    """The readings the rules test, from the visits' vitals (newest first):
    {"bp", "sugar", "hb", "spo2", "pulse"}, each None without one in its
    window (`windows`, else READING_WINDOWS). `days` above READING_DAYS: the
    doctor included older readings."""
    return {"bp": latest_bp(vitals, today, days, windows),
            **{m: _latest_value(vitals, today, m, days, windows) for m in _VITAL_KEYS}}


def bmi_reading(context: dict) -> dict | None:
    """The BMI the rules use (latest weight and height, any date) as a reading
    for the condition cards (fix 16, obesity): {"value", "date"}, or None."""
    body = context.get("body") or {}
    return {"value": body["bmi"], "date": str(body.get("measured_on") or "")[:10] or None} if body.get("bmi") else None


def reading_text(metric: str, r: dict) -> str:
    """A reading as the rules' notes show it, e.g. "150/95 on 2026-10-12"."""
    if metric == "bp":
        value = f"{r['sys']:g}/{r['dia']:g}"
    elif metric == "sugar":
        value = f"{r['high']:g}" if r["high"] == r["low"] else f"{r['low']:g}-{r['high']:g}"
    else:
        value = f"{r['value']:g}"
    if r.get("count", 1) > 1:
        return f"{value}{_UNITS.get(metric, '')} (average of {r['count']} readings, {r['from']} to {r['date']})"
    return f"{value}{_UNITS.get(metric, '')} on {r['date']}"


def reading_limits(db: Session, codes: list[str], readings: dict | None,
                   card_codes: list[str] | None = None) -> tuple[dict[str, str], list[str]]:
    """What the patient's readings rule out: ({activity_type: why}, a line per
    rule that applies). Rules add up (a higher band also gets the lower
    bands'). No recent reading: no reading rule; a condition card's
    leave-out applies while its reading is not known (fix 16: diabetes with
    no sugar or HbA1c: no vigorous; BP with no BP: no holding, no vigorous).
    `card_codes`: the conditions whose cards apply, when they differ from
    `codes` (fix 17 F: a crossed-out condition stops counting for the grid,
    but its missing-reading card still applies)."""
    readings = dict(readings or {})
    exercises = list(db.scalars(select(Exercise)))
    blocked: dict[str, str] = {}
    lines = []
    # Fix 16: a condition's reading is missing → not known (no number is assumed);
    # its card says what to leave out until a reading arrives.
    for card in condition_cards.missing(condition_cards.load(db), codes if card_codes is None else card_codes,
                                        readings):
        if rules := condition_cards.leave_out(card):
            lines.append(card.missing_note)
            for e in exercises:
                if any(getattr(e, prop) in values for prop, values in rules):
                    blocked.setdefault(e.activity_type, card.missing_note)
    for r in db.scalars(select(ReadingRule).order_by(ReadingRule.id)):
        reading = readings.get(r.metric)
        if not reading or not any(_OPS[op](reading[field], limit) for field, op, limit in r.terms):
            continue
        why = r.note.format(reading=reading_text(r.metric, reading))
        lines.append(why)
        for e in exercises:
            if (getattr(e, r.field) in r.values) == (r.action == "block"):
                blocked.setdefault(e.activity_type, why)
    return blocked, lines


# ── Doctor edits: the doctor has the final say ──────────────────────────────

def _verdicts(db: Session, codes: list[str]) -> dict[str, dict[str, SafetyRule]]:
    rules: dict[str, dict[str, SafetyRule]] = defaultdict(dict)
    for r in db.scalars(select(SafetyRule).where(SafetyRule.condition_code.in_(codes))):
        rules[r.activity_type][r.condition_code] = r
    return rules


def exercise_catalog(db: Session, codes: list[str], readings: dict | None = None,
                     card_codes: list[str] | None = None) -> list[dict]:
    """Every exercise, for the doctor's picker, with what the grid says for
    this patient: the strictest across the conditions ("avoid", "unreviewed"
    when a condition has no rule for it, "modify", "safe"), or "not advised"
    when the patient's readings rule it out."""
    rules = _verdicts(db, codes)
    blocked, _ = reading_limits(db, codes, readings, card_codes)
    out = []
    for ex in db.scalars(select(Exercise).order_by(Exercise.priority_order)):
        by_condition = rules.get(ex.activity_type, {})
        verdicts = {r.verdict for r in by_condition.values()}
        verdict = ("avoid" if "avoid" in verdicts else "unreviewed" if not codes or set(codes) - set(by_condition)
                   else "modify" if "modify" in verdicts else "safe")
        notes = dict.fromkeys(r.note for r in by_condition.values() if r.verdict != "safe" and r.note)
        if ex.activity_type in blocked and verdict != "avoid":
            verdict, notes = "not advised", {blocked[ex.activity_type]: None, **notes}
        out.append({"activity_type": ex.activity_type, "name": ex.display_name, "unit": ex.amount_unit,
                    "default_sets": ex.default_sets, "default_amount": ex.default_amount, "max_sets": ex.max_sets,
                    "days_per_week": ex.days_per_week, "effort": ex.effort,
                    "max_amount": ex.max_amount, "per_side": ex.per_side, "verdict": verdict,
                    "notes": " ".join(notes)})
    return out


def doctor_exercises(db: Session, items: list[dict]) -> list[dict]:
    """The doctor's exercises as stored in a plan. Only input errors are
    refused (ValueError): an unknown exercise, one listed twice, or a dose
    that isn't a positive number. The grid never blocks a doctor."""
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    out, seen = [], set()
    for x in items:
        ex = by_type.get(x.get("activity_type"))
        if ex is None:
            raise ValueError(f"Unknown exercise: {x.get('activity_type')}")
        if ex.activity_type in seen:
            raise ValueError(f"{ex.display_name} is listed twice")
        seen.add(ex.activity_type)
        sets, amount = x.get("sets"), x.get("amount")
        if isinstance(sets, bool) or not isinstance(sets, int) or sets < 1:
            raise ValueError(f"{ex.display_name}: sets must be a whole number, at least 1")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
            raise ValueError(f"{ex.display_name}: the amount must be more than 0")
        days = x.get("days_per_week")
        days = ex.days_per_week if days is None else days  # not given (or None from the API): the default
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 7:
            raise ValueError(f"{ex.display_name}: days a week must be a whole number from 1 to 7")
        out.append({"activity_type": ex.activity_type, "name": ex.display_name, "unit": ex.amount_unit,
                    "sets": sets, "amount": float(amount), "notes": (x.get("notes") or "").strip(),
                    "days_per_week": days})
    return out


def doctor_warnings(db: Session, exercises: list[dict], codes: list[str],
                    readings: dict | None = None, card_codes: list[str] | None = None) -> dict[str, list[str]]:
    """Small warnings for the doctor, per exercise: marked avoid or not
    reviewed for one of the patient's conditions, ruled out by the patient's
    readings, or a dose above the usual maximum. Never blocks."""
    names = condition_names(db, codes)
    blocked, _ = reading_limits(db, codes, readings, card_codes)
    rules = _verdicts(db, codes)
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    out = {}
    for x in exercises:
        ex = by_type.get(x.get("activity_type"))
        if ex is None:
            continue
        warn = []
        for code in codes:
            rule = rules.get(ex.activity_type, {}).get(code)
            if rule is None:
                warn.append(f"Not reviewed for {names.get(code, code)}")
            elif rule.verdict == "avoid":
                warn.append(f"Marked avoid for {names.get(code, code)}" + (f": {rule.note}" if rule.note else ""))
        if ex.activity_type in blocked:
            warn.append(f"Not advised: {blocked[ex.activity_type]}")
        sets, amount = x.get("sets"), x.get("amount")
        if isinstance(sets, (int, float)) and sets > ex.max_sets:
            warn.append(f"{sets} sets is above the usual maximum of {ex.max_sets}")
        if isinstance(amount, (int, float)) and amount > ex.max_amount:
            warn.append(f"{amount:g} {ex.amount_unit} is above the usual maximum of {ex.max_amount:g}")
        if warn:
            out[ex.activity_type] = warn
    return out


def review_queue(db: Session, doctor_id: str) -> list[dict]:
    """Drafts waiting for review that this doctor generated, oldest first."""
    rows = db.execute(select(PlanProposal, Assessment)
                      .join(Assessment, PlanProposal.assessment_id == Assessment.id)
                      .where(PlanProposal.status == "pending", Assessment.doctor_id == doctor_id)
                      .order_by(PlanProposal.created_at)).all()
    return [{"proposal_id": p.id, "patient_id": p.patient_id, "kind": p.kind, "source": p.source,
             "severity": a.severity, "problem": a.problem, "requested_at": p.created_at.isoformat(timespec="minutes")}
            for p, a in rows]


def exercise_changes(old: list[dict], new: list[dict]) -> list[dict]:
    """What changed between two exercise lists: an update to the current
    plan, or the doctor's edit of a draft."""
    before = {e["activity_type"]: e for e in old}
    after = {e["activity_type"]: e for e in new}
    out = []
    for kind, e in before.items():
        if kind not in after:
            out.append({"activity_type": kind, "name": e["name"], "from": {"sets": e["sets"], "amount": e["amount"]},
                        "to": None, "note": "Removed"})
    for kind, e in after.items():
        was = before.get(kind)
        dose = {"sets": e["sets"], "amount": e["amount"]}
        if was is None:
            out.append({"activity_type": kind, "name": e["name"], "from": None, "to": dose, "note": "Added"})
        elif (was["sets"], was["amount"], was.get("days_per_week")) != (e["sets"], e["amount"], e.get("days_per_week")):
            out.append({"activity_type": kind, "name": e["name"], "from": {"sets": was["sets"], "amount": was["amount"]},
                        "to": dose, "note": "Dose changed"})
    return out


def review_summary(db: Session, doctor_id: str | None = None) -> dict:
    """How doctors handled the drafts (phase 8): approved as drafted, approved
    with edits, or rejected, and what they changed. Drafts a doctor had to
    write (source "doctor") are counted on their own: there was nothing to edit."""
    q = select(PlanProposal, Plan).outerjoin(Plan, PlanProposal.approved_plan_id == Plan.id).where(
        PlanProposal.status.in_(("approved", "rejected")))
    if doctor_id:
        q = q.where(PlanProposal.reviewed_by == doctor_id)
    by_source: dict[str, dict] = defaultdict(lambda: {"reviewed": 0, "approved_as_drafted": 0,
                                                       "approved_with_edits": 0, "rejected": 0})
    edits = {"Added": defaultdict(int), "Removed": defaultdict(int), "Dose changed": defaultdict(int)}
    dose_up = dose_down = instructions_changed = 0
    rejections, written = [], 0
    for p, plan in db.execute(q.order_by(PlanProposal.reviewed_at)).all():
        if p.source == "doctor":
            written += p.status == "approved"
            if p.status == "rejected":
                rejections.append({"source": p.source, "note": p.review_note or ""})
            continue
        s = by_source[p.source]
        s["reviewed"] += 1
        if p.status == "rejected":
            s["rejected"] += 1
            rejections.append({"source": p.source, "note": p.review_note or ""})
            continue
        changes = exercise_changes(p.exercises, plan.exercises)
        new_text = (plan.instructions or "").strip() != (p.instructions or "").strip()
        s["approved_with_edits" if changes or new_text else "approved_as_drafted"] += 1
        instructions_changed += new_text
        for c in changes:
            edits[c["note"]][c["name"]] += 1
            if c["note"] == "Dose changed":
                bigger = c["to"]["sets"] * c["to"]["amount"] > c["from"]["sets"] * c["from"]["amount"]
                dose_up += bigger
                dose_down += not bigger
    top = lambda counts: sorted(({"name": k, "times": v} for k, v in counts.items()), key=lambda x: -x["times"])
    return {"by_source": dict(by_source), "doctor_written_approved": written,
            "added": top(edits["Added"]), "removed": top(edits["Removed"]), "dose_changed": top(edits["Dose changed"]),
            "dose_raised": dose_up, "dose_lowered": dose_down, "instructions_changed": instructions_changed,
            "rejections": rejections}


# ── Condition buttons (fix 17 F, 2026-12-01) ────────────────────────────────

def condition_buttons(db: Session, codes: list[str], names: dict[str, str], crossed: dict[str, dict],
                      back: dict[str, str], readings: dict | None = None, main: list[str] = ()) -> dict:
    """What the doctor's condition buttons show: per condition, what the
    safety grid leaves out for it ("avoid"), whether it can be crossed out
    (never a "refer" condition) and its state; and, apart, what the readings
    and missing-reading cards leave out, which can't be crossed out (a new
    reading changes them)."""
    conditions = {c.code: c for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}
    exercise_names = {e.activity_type: e.display_name for e in db.scalars(select(Exercise))}
    avoided: dict[str, list[str]] = defaultdict(list)
    for r in db.scalars(select(SafetyRule).where(SafetyRule.condition_code.in_(codes), SafetyRule.verdict == "avoid")
                        .order_by(SafetyRule.activity_type)):
        avoided[r.condition_code].append(exercise_names.get(r.activity_type, r.activity_type))
    out = []
    for code in codes:
        c = conditions.get(code)
        if c is None or code == "none":
            continue
        out.append({"code": code, "name": names.get(code) or c.display_name,
                    "crossable": c.bucket == "supported", "left_out": avoided.get(code, []),
                    "crossed": crossed.get(code), "back": back.get(code),
                    # Fix 19: the main condition(s), and which others the doctor can make main
                    "main": code in main, "can_be_main": c.bucket == "supported" and not crossed.get(code)})
    blocked, lines = reading_limits(db, codes, readings)
    fixed = [{"line": line, "left_out": [exercise_names[k] for k, why in blocked.items() if why == line]}
             for line in lines]
    return {"conditions": out, "fixed": [f for f in fixed if f["left_out"]]}


# ── Doctor review ───────────────────────────────────────────────────────────

def approve(db: Session, proposal: PlanProposal, doctor_id: str, instructions: str | None,
            exercises: list[dict] | None, note: str | None, crossed_out: list[dict] | None = None) -> Plan:
    """`crossed_out`: the conditions crossed out when it was approved (fix 17 F), kept with the plan."""
    plan = Plan(patient_id=proposal.patient_id, doctor_id=doctor_id,
                instructions=instructions or proposal.instructions,
                exercises=proposal.exercises if exercises is None else exercises,
                conditions=proposal.conditions, crossed_out=crossed_out or [], proposal_id=proposal.id)
    db.add(plan)
    db.flush()
    proposal.status, proposal.approved_plan_id = "approved", plan.id
    _reviewed(proposal, doctor_id, note)
    return plan


def reject(proposal: PlanProposal, doctor_id: str, note: str) -> None:
    proposal.status = "rejected"
    _reviewed(proposal, doctor_id, note)


def _reviewed(proposal: PlanProposal, doctor_id: str, note: str | None) -> None:
    proposal.reviewed_by, proposal.review_note = doctor_id, note
    proposal.reviewed_at = datetime.now(timezone.utc)
