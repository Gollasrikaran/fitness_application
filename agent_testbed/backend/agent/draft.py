"""Plan drafting: turn an assessment into a draft for the doctor (BUILD_PLAN.md,
phase 5). Run when a doctor clicks "Generate plan".

  severe      a "doctor must write the plan" item: no exercises, no AI
  not severe  a balanced plan (store.plans.plan_slots, 2026-11-16): walking
              first, then leg strength, upper-body strength, balance and
              breathing, each from the exercises the safety grid allows for
              every condition. The AI picks one of each slot's best few and
              writes the reasons. Code sets the doses and the order, never
              the AI, and store.plans.violations() checks the draft.
  fallback    if the AI fails or breaks a rule, the rule-built
              store.plans.starter_exercises() draft is used instead.

A new draft replaces the patient's pending one. For a patient who already
has an approved plan it is an "update", listing what changes; once approved
it becomes the plan the patient sees. Nothing reaches the patient until a
doctor approves it.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import date

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent.assess import run_assessment
from agent.conditions import load_reference
from agent.routing import AI_SEVERE, _record_span, height_question
from agent.llm import ask_structured
from agent.prompts import DRAFT
from app.source import clinic
from store import cards as condition_cards
from store import crossed as crossed_store
from store import main_condition as main_store
from store import plans as plan_store
from store.db import session
from store.models import AskQuestion, Condition, Exercise, PlanProposal

log = logging.getLogger("agent.draft")


class AIWhyPart(BaseModel):
    condition: str = Field(description="The condition's code, from PATIENT's conditions")
    text: str = Field(description="One short sentence: what this exercise does for that condition")


class AIPick(BaseModel):
    activity_type: str
    # Fix 17 C (2026-12-01): the why in parts, one per condition the exercise helps, most important first
    parts: list[AIWhyPart] = Field(default_factory=list)
    why: str = ""  # the one-line why before fix 17 C, still read when there are no parts


class AIAsk(BaseModel):
    question: str = Field(description="One short question for the doctor")
    sources: list[int] = Field(default_factory=list,
                               description="The QUESTIONS numbers it replaces; empty for a question of your own")


class AIPoint(BaseModel):
    condition: str = Field(description="The condition's code, from PATIENT's conditions")
    text: str = Field(description="One short sentence for the doctor")


class AIDraft(BaseModel):
    exercises: list[AIPick]
    instructions: str
    # "Why this draft" (fix 17 B): one point per condition, and the concerns in a few words
    points: list[AIPoint] = Field(default_factory=list)
    noted: str = ""
    ask: list[AIAsk] = Field(default_factory=list)


def _option(e: dict) -> str:
    return (f"{e['activity_type']}: {e['name']}, {e['sets']} x {e['amount']:g} {e['unit']}"
            + (f" (CAUTION: {e['notes']})" if e["notes"] else "")
            + _evidence(e))


def _evidence(e: dict) -> str:
    """The option's research lines, per condition code (fix 17 C: each why part is checked against its own)."""
    by_code = e.get("benefit_by_code") or {}
    return "".join(f" (EVIDENCE {code}: {text})" for code, text in by_code.items())


def _ask_ai(assessment: dict, patient: dict, allowed: list[dict], facts: dict | None = None) -> AIDraft:
    """`facts`: {keep, tidy} (questions_for_ai) and left_out (the rules'
    leave-out lines)."""
    slots = plan_store.plan_slots(allowed, (facts or {}).get("shape"))  # fix 20
    lines = "\n".join(f"{i}. {name} (return one activity_type from this list, not the part's name):\n"
                      + "\n".join(f"   - {_option(e)}" + ("  [best fit]" if j == 0 else "")
                                  for j, e in enumerate(options))
                      for i, (name, options) in enumerate(slots, 1))
    core = plan_store.core_exercise(allowed)
    core_line = (f"CORE: {core['activity_type']} ({core['name']}) is the main exercise of the plan; the rules put it "
                 f"first themselves. Return it once, with its parts"
                 + _evidence(core)
                 + f"; return no other of {', '.join(plan_store.CORE_AEROBIC)}.\n" if core else "")
    facts = facts or {}
    asked = "\n".join(f"- {q}" for q in facts.get("keep", [])) or "(none)"
    tidy = "\n".join(f"{i}. {q}" for i, q in enumerate(facts.get("tidy", []), 1)) or "(none)"
    left_out = "\n".join(f"- {line}" for line in facts.get("left_out", [])) or "(nothing)"
    prompt = DRAFT.format(slots=lines, core=core_line, count=len(slots), asked=asked, questions=tidy,
                          left_out=left_out)
    about = patient_for_ai(assessment, patient)
    return ask_structured(prompt, "PATIENT\n" + json.dumps(about, ensure_ascii=False, default=str), AIDraft)


def patient_for_ai(assessment: dict, patient: dict) -> dict:
    """What the draft AI reads about the patient. The assessment's medicine
    notes ("Medicine: ...") are left out: they are for the doctor only, and
    the plan is never chosen or explained by medicines (6959e408, 2026-11-18:
    the AI justified a balance exercise with cetirizine's drowsiness). The
    exercise screening's note is left out too: it is shown to the doctor
    once, and the AI kept repeating it in its reason (fix 15, B3)."""
    shared = {k: v for k, v in patient.items() if k not in ("eligibility_note", "crossed", "main")}
    crossed = patient.get("crossed") or {}  # fix 17 F: no longer active, a doctor crossed them out
    main = patient.get("main") or []  # fix 19: what the plan is mostly for
    return {**shared, "problem": assessment["problem"], "body_area": assessment["body_area"],
            "conditions": [{"code": c["code"], "name": c["name"], **({"crossed_out": True} if c["code"] in crossed else {}),
                            **({"main": True} if c["code"] in main else {})}
                           for c in assessment["conditions"]],
            "concerns": [c for c in assessment["concerns"] if not c.lower().startswith("medicine:")]}


def _key(text: str) -> str:
    """"Sit to Stand", "sit_to_stand", "sit-to-stand" -> "sittostand"."""
    return "".join(ch for ch in text.lower() if ch.isalnum())


CORE_WHY = "The main exercise of the plan."
# What each part of the plan trains, for an exercise with no checked AI part
# and no research line (fix 09, 2026-11-20): says what it works, claims
# nothing about an illness. Fix 17 C: no internal note ("chosen by the safety
# rules") any more.
SLOT_WORKS = {"leg strength": "Leg strength: works the leg muscles used to stand up and walk.",
              "upper-body strength": "Upper-body strength: works the arm, shoulder and chest muscles.",
              "balance": "Balance: trains steadiness on the feet.",
              "breathing": "Breathing: slow, controlled breathing to end the session.",
              "hand": "Hand: keeps the fingers, thumb and wrist moving.",
              plan_store.MAIN_SLOT: "For the main condition: in place of balance (fix 20).",
              "other": "Completes a balanced plan."}
WHY_PART_CHARS = 70  # a few words; a longer AI part is dropped (shortened 2026-12-01: too much to read)
# Claims an exercise can't make (fix 17 C): a part with one is dropped.
_CLAIMS = re.compile(r"\b(?:cure[sd]?|curing|prevent(?:s|ed|ing|ion)?|treat(?:s|ed|ing|ment)?|"
                     r"revers(?:e|es|ed|ing)|heal(?:s|ed|ing)?)\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    """"4-7 mmHg", "0.5%" -> {"4", "7", "0.5"}; "4.0" and "4" are the same."""
    return {f"{float(n):g}" for n in _NUMBER.findall(text or "")}


NOT_AIMED = "{label}: safe for it, but not aimed at it"  # fix 19: no research line for the main condition
# Fix 22 C (2026-12-03): a balance exercise kept for age (fix 20) says so (WHO 2020:
# balance for older adults; ADA: 60+ in diabetes) instead of NOT_AIMED.
AGE_BALANCE = "Age {age}: balance work is advised for older adults, to lower the risk of falls"


def why_parts(e: dict, parts: list[AIWhyPart] | None, codes: list[str], labels: dict[str, str],
              known: set[str] = frozenset(), main: list[str] = (), age: int | None = None) -> list[str]:
    """The AI's checked parts, "For BP: …" (fix 17 C, 2026-12-01): one per
    condition of the patient (never a concern), in the AI's order; every
    number from that condition's research line for this exercise
    (data/exercise_benefits.csv) or the patient's age / BMI; no claim words
    (cure, prevent, treat…); at most WHY_PART_CHARS. A part that fails is dropped.

    Fix 21 (2026-12-03): a part is kept only when our research has a line for
    that condition and this exercise; without one the AI made it up
    (882c28d0: "Knee: calm breathing between knee exercises"). An exercise
    left with no part gets its slot's plain line (_why).

    Fix 19 (2026-12-03): the main condition(s) come first, always: the AI's
    checked part, else our research line, else NOT_AIMED when no research
    line links this exercise to it.

    Fix 22 C (2026-12-03): a balance exercise at OLDER_AGE or over with no
    main-condition research line gets the age reason (AGE_BALANCE) first,
    in place of NOT_AIMED."""
    evidence, real, seen = e.get("benefit_by_code") or {}, set(codes) - {"none"}, {}
    for p in parts or []:
        code, text = p.condition.strip(), " ".join(p.text.split()).rstrip(".")
        if (code in real and code not in seen and text and len(text) <= WHY_PART_CHARS
                and not _CLAIMS.search(text) and _numbers(text) <= _numbers(evidence.get(code, "")) | set(known)
                and code in evidence):  # fix 21: only where our research has a line for it
            text = text if text[:2].isupper() else text[0].lower() + text[1:]  # "BMI …" stays, "Builds …" -> "builds …"
            seen[code] = f"{labels.get(code, code)}: {text}"
        elif text:
            log.warning("Why part dropped for %s (%s): %r", e.get("activity_type"), code, text)
    first = [seen.get(m) or (f"{labels.get(m, m)}: {evidence[m]}" if m in evidence
                             else NOT_AIMED.format(label=labels.get(m, m)))
             for m in main]
    if (e.get("exercise_type") == "balance" and age is not None and age >= plan_store.OLDER_AGE
            and not any(m in evidence for m in main)):
        first = [AGE_BALANCE.format(age=age)]
    return first + [text for code, text in seen.items() if code not in main]


def _why(e: dict, slot: str | None, ai_line: str | None, known: set[str] = frozenset(),
         parts: list[AIWhyPart] | None = None, codes: list[str] = (), labels: dict[str, str] | None = None,
         main: list[str] = (), age: int | None = None) -> str:
    """The exercise's "why" for the doctor. Fix 17 C (2026-12-01): the AI's
    checked parts per condition (why_parts), a few words each, e.g. "BP:
    lowers resting BP about 4-5 mmHg · Weight: burns energy". With none, the
    short line of its part of the plan. `ai_line` (the one-line why before
    fix 17 C) is no longer shown: kept so old callers still work."""
    checked = why_parts(e, parts, list(codes), labels or {}, known, main, age)  # fix 19: main condition(s) first
    if checked:
        return " · ".join(checked)
    # No checked part (rules draft, or every part dropped): a short plain line, not
    # our long research sentence (2026-12-01: too much to read; it stays in exercise_benefits.csv).
    return CORE_WHY if slot is None else SLOT_WORKS.get(slot, SLOT_WORKS["other"])


def _from_ai(answer: AIDraft, allowed: list[dict], known: set[str] = frozenset(), codes: list[str] = (),
             labels: dict[str, str] | None = None, main: list[str] = (),
             shape: dict | None = None, age: int | None = None) -> tuple[list[dict], list[str]]:
    """The balanced plan with the AI's choice in each slot, at the rules'
    doses (store.plans.balanced_plan). Returns (exercises, problems); each
    exercise carries its own "why" for the doctor (shown under the exercise
    since 2026-11-17, no longer in the draft's reason; see _why). A pick that
    is no option of any slot, or a second pick for one slot, is a problem,
    never fixed up; a slot the AI left out gets its best fit. The order is
    the plan's: walking first, breathing last."""
    slots = plan_store.plan_slots(allowed, shape)
    slot_of = {e["activity_type"]: name for name, options in slots for e in options}
    core = plan_store.core_exercise(allowed)
    # The AI sometimes writes the name instead of the id ("walking" for walk,
    # 6959e408 on 2026-11-16): an exercise's name means that exercise.
    by_name = {_key(e["name"]): e["activity_type"] for e in allowed}
    # The AI sometimes writes the part's name instead ("leg strength",
    # 6959e408 on 2026-11-17): that part's best fit, which the rules would
    # have chosen anyway.
    by_name |= {_key(name): options[0]["activity_type"] for name, options in slots}
    picks, whys, parts, problems = {}, {}, {}, []
    for pick in answer.exercises:
        kind = pick.activity_type.strip()
        kind = kind if kind in slot_of or kind in plan_store.CORE_AEROBIC else by_name.get(_key(kind), kind)
        if core and kind == core["activity_type"]:
            whys[kind], parts[kind] = pick.why.strip(), pick.parts
        elif kind in plan_store.CORE_AEROBIC:
            continue  # another walking-type exercise: the core already covers it
        elif kind not in slot_of:
            problems.append(f"{kind}: not one of the options for this patient")
        elif slot_of[kind] in picks:
            problems.append(f"{kind}: a second pick for the {slot_of[kind]} part of the plan")
        else:
            picks[slot_of[kind]] = kind
            whys[kind], parts[kind] = pick.why.strip(), pick.parts
    if not answer.exercises:
        problems.append("no exercises picked")
    if not answer.instructions.strip():
        problems.append("no instructions for the patient")
    chosen = plan_store.balanced_plan(allowed, picks, shape)
    return [{**plan_store.plan_entry(e),
             "why": _why(e, None if e is core else slot_of.get(e["activity_type"]), whys.get(e["activity_type"]),
                         known, parts.get(e["activity_type"]), codes, labels, main, age)}
            for e in chosen], problems


def _rules_whys(exercises: list[dict], allowed: list[dict], main: list[str] = (),
                labels: dict[str, str] | None = None, shape: dict | None = None,
                age: int | None = None) -> list[dict]:
    """A rules draft's exercises with their "why" too (2026-11-17): the main
    condition's research line or NOT_AIMED (fix 19), else the rules'
    standard line (there is no AI line)."""
    by_type = {e["activity_type"]: e for e in allowed}
    slot_of = {e["activity_type"]: name for name, options in plan_store.plan_slots(allowed, shape) for e in options}
    core = plan_store.core_exercise(allowed)
    return [{**x, "why": _why(by_type.get(x["activity_type"], {}),
                              None if core and x["activity_type"] == core["activity_type"]
                              else slot_of.get(x["activity_type"], "other"), None, labels=labels, main=main,
                              age=age)}
            for x in exercises]


# On every AI draft: the AI picks exercises, never doses. The doses are POC
# values, not yet signed off by a doctor (TEST_RUN_2026-11-30 item 1: it
# used to say "the reviewed starting doses").
DOSES_LINE = ("Doses are the starting doses from our exercise rules (not clinically reviewed yet); "
              "the AI does not set doses.")
BENEFIT_MINUTES = 150  # walking a week the BP and diabetes research benefits come from (fix 14)
PROVISIONAL_MIN_DATES = 2  # fewer visit dates than this: a provisional draft (fix 12)


def provisional_line(record: dict | None, today: date, days: int) -> str | None:
    """"Provisional draft: …" when the record is thin (fewer than 2 visit
    dates) or old (latest visit more than `days` ago), else None. `record`:
    {first, last, dates} (patient_profile). 30ca6dbf, 03cf014c and 1123000d
    had one visit each, 45 to 72 days before their drafts (fix 12, 2026-11-20)."""
    if not record or not record.get("last"):
        return None
    dates, last = record.get("dates") or 0, date.fromisoformat(str(record["last"])[:10])
    age = (today - last).days
    if dates >= PROVISIONAL_MIN_DATES and age <= days:
        return None
    # The reason that applies (TEST_RUN_2026-11-30 item 2): "based on 14 visits"
    # read as if the record were too small when only the latest visit was old.
    last_day = str(record["last"])[:10]
    old = age > days
    if dates < PROVISIONAL_MIN_DATES:
        why = f"only 1 visit ({last_day}), {age} days ago." if old else f"only 1 visit ({last_day})."
    else:
        why = f"the latest visit was {age} days ago ({last_day}), so the record may be out of date."
    return f"Provisional draft: {why} Please check the questions below before approving."


def build_draft(db: Session, patient_id: str, assessment: dict, patient: dict,
                ask_ai: Callable[[dict, dict, list[dict]], AIDraft] = _ask_ai,
                today: date | None = None, crossed: dict[str, dict] | None = None) -> PlanProposal:
    """Save and return the draft for one assessment. `patient` is
    {age, sex, bmi, record, ...}. `crossed`: conditions a doctor crossed out
    (store.crossed.state, fix 17 F): they don't count for choosing the
    exercises (their missing-reading cards still do); everything else (the
    ask list, the advice, "This draft is for") still has them."""
    codes = assessment["codes"]
    crossed = crossed or {}
    ex_codes = crossed_store.active(codes, crossed)  # the conditions that decide the exercises
    # Fix 19: the main condition(s), first in every exercise's why (doctor recorded, else health history)
    main = main_store.choose(db, patient_id, assessment, ex_codes)
    labels = plan_store.condition_labels(db, ex_codes)
    # Fix 20: balance only at 60+, under-weight or with no main condition; else that place is the main condition's
    shape = plan_store.plan_shape(main["codes"], patient.get("age"), patient.get("bmi"))
    # The names as the rules decided them ("Diabetes, control not known …", "BP above target …"),
    # not the conditions' plain names ("Sugar under control"): fix 16 follow-up 11, 2026-11-30.
    decided = {c["code"]: c["name"] for c in assessment.get("conditions") or [] if c.get("name")}
    names = {**plan_store.condition_names(db, codes), **decided}
    label = ", ".join(names.get(c, c) for c in codes)
    current = plan_store.latest_plan(db, patient_id)
    plan_store.pending_superseded(db, patient_id)
    provisional = provisional_line(patient.get("record"), today or date.today(),
                                   load_reference(db).latest_visit_days())
    items = ask_items(db, codes, patient, assessment)

    def save(source: str, exercises: list[dict], instructions: str, reason: str,
             asks: list[str] | None = None, details: str = "") -> PlanProposal:
        proposal = PlanProposal(
            patient_id=patient_id, assessment_id=assessment["id"], kind="update" if current else "starter",
            source=source, instructions=instructions, exercises=exercises, reason=reason, conditions=codes,
            reason_details=details, crossed_out=crossed_store.snapshot(crossed), main_condition=main,
            # The provisional line stays in the reason only (fix 17 A): it is not a question.
            ask_first=rules_asks(db, items, exercises) if asks is None else asks,
            changes=plan_store.exercise_changes(current.exercises, exercises) if current and exercises else [],
            based_on_plan_id=current.id if current else None)
        db.add(proposal)
        db.flush()
        return proposal

    def doctor(why: list[str]) -> PlanProposal:
        lines = ["A doctor must write this plan: no AI draft.", *(f"- {w}" for w in why)]
        if current:
            lines.append("The current plan stays until you approve a new one.")
        if provisional:  # the draft is still made: the doctor decides (fix 12)
            lines.insert(0, provisional)
        if patient.get("eligibility_note"):  # for the doctor only, once, last (fix 15, B3)
            lines.append(patient["eligibility_note"])
        return save("doctor", [], "", "\n".join(lines))

    if assessment["severity"] == "severe":
        return doctor(assessment["severe_reasons"])
    readings = assessment.get("readings") or {}
    allowed, profile_rules, left_out = plan_store.candidates_detail(db, ex_codes, patient.get("age"), patient.get("bmi"),
                                                                    readings, card_codes=codes)
    if not allowed:
        return doctor([f"No exercise is allowed for this patient: {label}", *profile_rules])
    known = _numbers(" ".join(str(patient.get(k) or "") for k in ("age", "bmi")))  # the AI may quote these
    concerns = [c for c in assessment.get("concerns") or [] if not c.lower().startswith("medicine:")]
    # The AI rated it severe (option B, 2026-12-01): a warning, first on the draft, not one of the concerns listed.
    warnings = [c for c in concerns if c.startswith(AI_SEVERE)]
    concerns = [c for c in concerns if not c.startswith(AI_SEVERE)]

    def why(exercises: list[dict], answer: AIDraft | None, first: list[str]) -> str:
        return why_this_draft(codes, names, left_out, profile_rules, concerns, answer, known, exercises,
                              plan_store.review_days(db),
                              [*warnings, *([provisional_short(provisional)] if provisional else []), *first],
                              patient.get("eligibility_note"), crossed,
                              [main_text(main, names) if any(c != "none" for c in ex_codes) else None,
                               balance_line(allowed, shape, exercises, names)], main["codes"])

    try:
        # No condition advice for the AI: the code adds it (patient_instructions()).
        answer = ask_ai(assessment, {**patient, "crossed": crossed, "main": main["codes"]}, allowed,
                        {**questions_for_ai(items), "left_out": [g["line"] for g in left_out], "shape": shape})
        exercises, problems = _from_ai(answer, allowed, known, ex_codes, labels, main["codes"], shape,
                                       patient.get("age"))
        problems += plan_store.violations(db, exercises, ex_codes, readings, codes) if not problems else []
    except Exception as exc:  # the rules draft the plan instead
        log.error("Draft AI call failed for patient %s: %s", patient_id, exc)
        answer, problems = None, [f"the AI was unavailable ({type(exc).__name__})"]
    if not problems:
        return save("ai", exercises, patient_instructions(db, codes, answer.instructions, exercises, readings),
                    why(exercises, answer, []), tidy_asks(db, items, exercises, answer.ask, known),
                    details="\n".join([*grid_lines(left_out, profile_rules), *profile_rules, DOSES_LINE]))

    log.warning("AI draft not used for patient %s: %s", patient_id, "; ".join(problems))
    exercises, profile_rules = plan_store.starter_exercises(db, ex_codes, patient.get("age"), patient.get("bmi"),
                                                            readings=readings, card_codes=codes, shape=shape)
    exercises = _rules_whys(exercises, allowed, main["codes"], labels, shape, patient.get("age"))
    broken = plan_store.violations(db, exercises, ex_codes, readings, codes)
    if broken or not exercises:  # can't happen with a consistent grid; never save a broken draft
        log.error("Rule draft broke the rules for patient %s: %s", patient_id, "; ".join(broken))
        return doctor([f"The rules could not build a safe draft: {'; '.join(broken) or 'no exercises'}"])
    return save("rules", exercises, patient_instructions(db, codes, RULES_OPENING, exercises, readings),
                why(exercises, None, [f"AI draft not used: {'; '.join(problems)}."]),
                details="\n".join([f"Exercises chosen by the safety grid for: {label}.",
                                   *grid_lines(left_out, profile_rules), *profile_rules]))


# "Why this draft" (fix 17 B, 2026-12-01): why the draft is what it is, at a
# glance. Code gives the facts (the conditions as the rules decided them, what
# each reading or the age / BMI left out, the concerns, the dose); the AI
# writes one point per condition and the concerns in a few words; code checks
# them. Concerns never shape the exercises, and the summary says so. The full
# rule lines go to reason_details (folded on screen).
POINT_CHARS = 300  # a longer AI point is dropped
NOTED_CHARS = 300
MAX_NOTED = 4  # concerns named in "Also noted"; the rest are counted
_ITEM_COMMA = re.compile(r",\s*(?![^()]*\))")  # a comma between items, not inside brackets


def grid_lines(left_out: list[dict], profile_rules: list[str]) -> list[str]:
    """The leave-out lines that aren't rules lines: the grid's "not advised" per condition (for the details)."""
    return [g["line"] for g in left_out if g["line"] not in profile_rules]


def short_name(name: str) -> str:
    """"BP above target (average 138/90 of 3 readings)" -> "BP above target"."""
    return re.sub(r"\s*\(.*?\)", "", name).strip() or name


def provisional_short(line: str) -> str:
    return line.replace(" Please check the questions below before approving.", "")


_MAIN_BY = {main_store.DOCTOR_RECORDED: "recorded by a doctor", main_store.HEALTH_HISTORY: "from the health history"}


def main_text(main: dict, names: dict[str, str]) -> str:
    """The "Why this draft" line on the main condition(s) (fix 19, 2026-12-03)."""
    if not main["codes"]:
        return ("No main condition: none of the active conditions was recorded by a doctor or in the health history"
                + (f" ({main['note']})" if main["note"] else "") + ". Choose one below, then Generate again.")
    what = ", ".join(short_name(names.get(c, c)) for c in main["codes"])
    by = _MAIN_BY.get(main["by"], "chosen by a doctor")
    return (f"Main condition{'s' if len(main['codes']) > 1 else ''}: {what} ({by}"
            + (f"; {main['note']}" if main["note"] else "") + "; you can change it below).")


def balance_line(allowed: list[dict], shape: dict, exercises: list[dict], names: dict[str, str]) -> str | None:
    """Fix 20: the "Why this draft" line when the balance place went to the main condition."""
    options = next((o for n, o in plan_store.plan_slots(allowed, shape) if n == plan_store.MAIN_SLOT), None)
    if not options:
        return None
    kinds = {o["activity_type"] for o in options}
    picked = next((x["name"] for x in exercises if x["activity_type"] in kinds), None)
    what = ", ".join(short_name(names.get(c, c)) for c in shape["main"])
    return (f"No balance exercise: under {plan_store.OLDER_AGE}, and {what} "
            f"{'are the main conditions' if len(shape['main']) > 1 else 'is the main condition'}"
            + (f"; {picked} added for it instead" if picked else "") + ". Add a balance exercise if you want one.")


def why_this_draft(codes: list[str], names: dict[str, str], left_out: list[dict], profile_rules: list[str],
                   concerns: list[str], answer: AIDraft | None, known: set[str], exercises: list[dict],
                   review_days: int, first: list[str], note: str | None,
                   crossed: dict[str, dict] | None = None, main_lines: list[str] = (),
                   main_codes: list[str] = ()) -> str:
    """The summary: `first` lines (provisional, AI not used), the conditions,
    the main condition (fix 19) and the balance swap (fix 20) (`main_lines`), a point per condition, what no point names of the leave-outs, the
    concerns, the dose, and the screening note last. The AI's points:
    only for the patient's conditions, one each, every number from the facts
    (names, leave-out lines, age, BMI); its concern line: every number from
    the concerns. A check that fails drops the AI's line; code's line stands.
    A crossed-out condition (fix 17 F) gets one line instead of a point."""
    crossed = crossed or {}
    real = [c for c in codes if c != "none"]
    lines = list(first)
    lines.append(f"This draft is for: {', '.join(names.get(c, c) for c in real)}." if real
                 else "This draft is for: no long-term condition in the record; a general starter plan.")
    lines += [m for m in main_lines if m]
    facts = known | _numbers(" ".join([*names.values(), *(g["line"] for g in left_out)]))
    points: dict[str, str] = {}
    for p in (answer.points if answer else []):
        code, text = p.condition.strip(), " ".join(p.text.split())
        if (code in real and code not in crossed and code not in points and text and len(text) <= POINT_CHARS
                and _numbers(text) <= facts):
            points[code] = text
        elif text:
            log.warning("Why-this-draft point dropped (%s): %r", code, text)
    in_order = [c for c in real if c in main_codes] + [c for c in real if c not in main_codes]  # fix 19: main first
    lines += [f"- {short_name(names.get(c, c))}: {points[c]}" for c in in_order if c in points]
    lines += [f"- {short_name(names.get(c, c))}: crossed out by {x.get('by_name') or 'a doctor'} on {x['at']}; "
              "not used to choose exercises." for c, x in crossed.items() if c in real]
    said = " ".join(points.values()).lower()
    if points:  # what no point names, in short: the full lines are in the details (6959e408: the BP reading again)
        unnamed = list(dict.fromkeys(n for g in left_out for n in g["names"] if n.lower() not in said))
        lines += [f"- Also left out: {', '.join(unnamed)} (see Details)."] if unnamed else []
    else:  # no AI points (rules draft): each leave-out with its reason
        lines += [f"- {g['line']}" for g in left_out]
    grouped = {g["line"] for g in left_out}
    lines += [f"- {line}" for line in profile_rules if line not in grouped]  # e.g. doses one step lower at 60+
    noted = " ".join((answer.noted if answer else "").split()).rstrip(".")
    items = [i.strip() for i in _ITEM_COMMA.split(noted) if i.strip()]
    if len(items) > MAX_NOTED:  # the AI listed every concern (6959e408: 12): the first few
        noted = ", ".join(items[:MAX_NOTED]) + ", and more under Concerns"
    if noted and len(noted) <= NOTED_CHARS and _numbers(noted) <= known | _numbers(" ".join(concerns)):
        lines.append(f"Also noted: {noted}. These don't change the exercises; check them before approving.")
    elif concerns:
        lines.append(f"Also noted: {len(concerns)} concern{'s' if len(concerns) > 1 else ''} for you under Concerns. "
                     "They don't change the exercises.")
    weekly = plan_store.minutes_per_week(exercises)
    if weekly:
        lines.append(f"Dose: walking starts at {weekly} minutes a week"
                     + (f", building to about {BENEFIT_MINUTES} (the amount the research is based on)"
                        if weekly < BENEFIT_MINUTES else "")
                     + f"; review {review_days} days after approval.")
    if note:  # for the doctor only, once, last (fix 15, B3): never changes the draft
        lines.append(note)
    return "\n".join(lines)


# The patient's instructions (fix 02, 2026-11-20): the AI writes only the
# opening sentences; the effort, every condition's advice and the warning
# signs are fixed lines added here, the same for every patient with that
# condition, and never shortened by the AI.
RULES_OPENING = "Start gently and go at your own pace. Do the exercises as your doctor has set them."
EFFORT = "Walk at a pace where you can talk but not sing."
WARNING = ("Some puffing and mild muscle ache are normal. Stop and phone your doctor if you get chest pain or "
           "tightness, feel faint or dizzy, or are breathless and it doesn't settle with rest.")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def patient_instructions(db: Session, codes: list[str], opening: str, exercises: list[dict],
                         readings: dict | None = None) -> str:
    """One line each: the opening, the effort (with a walking-type exercise),
    each condition's advice (data/conditions.csv, patient_advice), the advice
    for a condition whose reading is missing (data/condition_cards.csv, fix
    16) and the warning signs. A sentence two conditions share is written once."""
    lines = [opening.strip()]
    if any(x["activity_type"] in plan_store.CORE_AEROBIC for x in exercises):
        lines.append(EFFORT)
    seen = set()
    for c in db.scalars(select(Condition).where(Condition.code.in_(codes)).order_by(Condition.display_order)):
        new = [s for s in _SENTENCE_END.split(c.patient_advice or "") if s.strip() and s.strip().lower() not in seen]
        seen.update(s.strip().lower() for s in new)
        if new:
            lines.append(" ".join(new))
    lines += [c.advice for c in condition_cards.missing(condition_cards.load(db), codes, readings) if c.advice]
    lines.append(WARNING)
    return "\n".join(line for line in lines if line)


# "Ask before approving" (fix 11, 2026-11-20): the same questions for every
# patient of a kind (data/ask_before_approving.csv), not the AI's varying
# "missing" list, plus the rules' own items for this patient that ask the
# doctor to check something (leg pain, a height that changed, dizziness).
#
# Fix 17 A (2026-12-01): the rules pick, the AI merges and words. Code builds
# every question (ask_items); the must-keep ones (`keep` in the CSVs, a repeat
# BP) are always shown first in their own wording; a question with `only_if`
# is shown only when the draft has such an exercise. The AI, in the call that
# picks the exercises, merges and shortens the rest (tidy_asks), and code
# checks its list: a question it doesn't cover comes back as it was, a line
# with a number not in its sources is replaced by them. AI down: the code's
# list as it is (rules_asks).
# "please check the weight": the weight slip (fix 16a), asked since 2026-12-01 (6959e408's 71 kg on 10 Jul).
_ASKS = re.compile(r"please ask about it|please check the height|please check the weight|please check it has passed",
                   re.I)
MAX_ASKS = 10  # the AI's own questions are cut first to stay within this; ours never are
MAX_OWN_ASKS = 2  # questions the AI may add of its own
MAX_ASK_CHARS = 200  # a longer AI line is replaced by the questions it came from


def ask_items(db: Session, codes: list[str], patient: dict, assessment: dict) -> list[dict]:
    """Every question for this patient, in order: [{text, keep, only_if}]."""
    age, sex, bmi = patient.get("age"), str(patient.get("sex") or "").upper(), patient.get("bmi")
    groups = {"all", *codes}
    if age is not None and age >= plan_store.OLDER_AGE:
        groups.add("age60")
    if bmi is not None and bmi >= plan_store.HIGH_BMI:  # the ability questions (fix 15, R1/R2)
        groups.add("bmi30")
    if sex.startswith("F") and age is not None and 18 <= age <= 49:
        groups.add("women18_49")
    # as_is: written by code, never reworded by the AI (the height question)
    item = lambda text, keep=False, only_if="", as_is=False: {"text": text, "keep": bool(keep),
                                                              "only_if": only_if or "", "as_is": as_is}
    questions = [item(q.question, q.keep, q.only_if) for q in db.scalars(select(AskQuestion).order_by(AskQuestion.id))
                 if groups & {w.strip() for w in q.who.split("|")}]
    repeat = repeat_bp(db, codes, assessment)
    # Fix 16: a condition's missing reading comes first ("order a fasting sugar or HbA1c").
    missing = [item(c.ask, c.keep, c.only_if)
               for c in condition_cards.missing(condition_cards.load(db), codes, assessment.get("readings")) if c.ask]
    own = [item(height_question(c), as_is=True) if height_question(c) else item(f"From the record: {c}")
           for c in assessment.get("concerns") or [] if _ASKS.search(c)]
    out = {}
    for i in [*missing, *questions, *([item(repeat, keep=True)] if repeat else []), *own]:
        out.setdefault(i["text"], i)
    return list(out.values())


def _fits(db: Session, only_if: str, exercises: list[dict]) -> bool:
    """True when the draft has an exercise for each part of `only_if`
    ("activity_type=wall_pushup", "position=floor"); always for an empty one."""
    parts = condition_cards.parse_leave_out(only_if)
    if not parts:
        return True
    kinds = [x["activity_type"] for x in exercises]
    rows = {e.activity_type: e for e in db.scalars(select(Exercise).where(Exercise.activity_type.in_(kinds)))}
    value = lambda kind, prop: kind if prop == "activity_type" else getattr(rows.get(kind), prop, None)
    return all(any(value(k, prop) in values for k in kinds) for prop, values in parts)


def questions_for_ai(items: list[dict]) -> dict:
    """{keep: shown as they are, the AI must not repeat them; tidy: numbered
    for the AI to merge and shorten}. Not sent: a question with only_if (code
    decides it from the exercises) or as_is (code's own wording: the height)."""
    return {"keep": [i["text"] for i in items if i["keep"]],
            "tidy": [i["text"] for i in items if not i["keep"] and not i["only_if"] and not i.get("as_is")]}


def rules_asks(db: Session, items: list[dict], exercises: list[dict]) -> list[str]:
    """The code's list (rules draft, doctor draft): the must-keep questions
    first, then the rest in order, each only if it fits the draft."""
    fit = [i for i in items if _fits(db, i["only_if"], exercises)]
    return [i["text"] for i in fit if i["keep"]] + [i["text"] for i in fit if not i["keep"]]


def tidy_asks(db: Session, items: list[dict], exercises: list[dict], ai_asks: list[AIAsk] | None,
              known: set[str] = frozenset()) -> list[str]:
    """The AI draft's list: the must-keep questions, then the AI's merged
    questions, then every question it didn't cover, as it was. An AI line
    with a number not in its sources (or the patient's age or BMI), or too
    long, is replaced by its sources. Its own questions (no sources) are at
    most MAX_OWN_ASKS, and are the only ones cut to stay within MAX_ASKS."""
    keep = [i["text"] for i in items if i["keep"] and _fits(db, i["only_if"], exercises)]
    tidy = questions_for_ai(items)["tidy"]
    any_number = set(known).union(*(_numbers(t) for t in tidy))
    seen, covered, out = {_key(t) for t in keep}, set(), []  # out: (text, from the AI's own)

    def add(text: str, own: bool = False) -> None:
        if _key(text) not in seen:
            seen.add(_key(text))
            out.append((text, own))

    for a in ai_asks or []:
        text = " ".join((a.question or "").split())
        sources = [n for n in dict.fromkeys(a.sources) if 1 <= n <= len(tidy) and n not in covered]
        if not text or (a.sources and not sources):  # empty, or numbers that aren't questions / already used
            continue
        if not a.sources:  # a question of the AI's own
            if (sum(own for _, own in out) < MAX_OWN_ASKS and len(text) <= MAX_ASK_CHARS
                    and _numbers(text) <= any_number):
                add(text, own=True)
            continue
        covered.update(sources)
        allowed = set(known).union(*(_numbers(tidy[n - 1]) for n in sources))
        if len(text) <= MAX_ASK_CHARS and _numbers(text) <= allowed:
            add(text)
        else:
            log.warning("AI question replaced by its sources: %r", text)
            for n in sources:
                add(tidy[n - 1])
    number = {t: n for n, t in enumerate(tidy, 1)}
    for i in items:  # every question the AI didn't cover, and the only_if ones that fit, in our order
        if not i["keep"] and number.get(i["text"]) not in covered and _fits(db, i["only_if"], exercises):
            add(i["text"])
    while len(keep) + len(out) > MAX_ASKS and any(own for _, own in out):
        out.pop(max(n for n, (_, own) in enumerate(out) if own))
    return keep + [t for t, _ in out]


def repeat_bp(db: Session, codes: list[str], assessment: dict) -> str | None:
    """One BP reading alone sets limits on the plan: ask for a repeat (fix 15,
    R3; 03cf014c: one reading of 131/90 left out 3 exercises). Not when the
    BP is an average of several readings, or there is no reading."""
    bp = (assessment.get("readings") or {}).get("bp")
    if not bp or bp.get("count", 1) > 1:
        return None
    blocked, _ = plan_store.reading_limits(db, [], {"bp": bp})  # this reading's own limits only (no card)
    if not blocked:
        return None
    return f"Repeat BP before approving: the limits come from one reading ({plan_store.reading_text('bp', bp)})."


def assessment_age(patient: dict) -> int | None:
    return patient.get("age")


def eligibility_note(context: dict) -> str | None:
    """The "can exercise" screening (Patient Intelligence API), when it says
    no: a note for the doctor, with the screening's own reason. It is research
    on who benefits from exercise, not a safety check: it never withholds the
    draft (decided 2026-11-03). The clinic DB source has no such check."""
    summary = context.get("clinical_summary") or {}
    if summary.get("exercise_suitable") is not False:
        return None
    reason = (summary.get("exercise_reason") or "").strip()
    return (f"Note: the exercise screening (research, not a safety check) marks this patient not suitable "
            f"for exercise (main type: {summary.get('patient_type') or 'not given'})."
            + (f" Its reason: {reason}." if reason else "") + " Please check before approving.")


DOCTOR_NOTE_CHARS = 1500  # the doctor's note as the draft AI reads it (some are long advice sheets)


def patient_profile(context: dict) -> dict:
    """What the draft needs about the patient: {age, sex, bmi,
    eligibility_note, doctor_instructions}. doctor_instructions: the doctor's
    own advice on the latest prescription, so the AI never contradicts it
    (fix 02: 1123000d's plan said the opposite of her doctor's note)."""
    meds = context.get("medicines") or {}
    note = (meds.get("patient_instructions") or "").strip()
    first, last, dates = _record_span(context)
    return {"age": context["patient"]["age"], "sex": context["patient"]["sex"], "bmi": context["body"]["bmi"],
            "eligibility_note": eligibility_note(context), "record": {"first": first, "last": last, "dates": dates},
            "doctor_instructions": {"date": meds.get("from"), "text": note[:DOCTOR_NOTE_CHARS]} if note else None}


def generate_plan(patient_id: str, doctor_id: str, reading_days: int = plan_store.READING_DAYS) -> dict:
    """The doctor's "Generate plan": assess the patient, then draft. Returns
    {"assessment", "draft"}; the draft waits for the doctor's review.
    `reading_days`: how far back readings count (the doctor's choice)."""
    context = clinic.patient_context(patient_id)
    if context is None:
        raise ValueError("Patient not found")
    assessment = run_assessment(patient_id, doctor_id, context=context, reading_days=reading_days)
    with session() as db:
        crossed_store.auto_uncross(db, patient_id, assessment)  # recorded again after it was crossed out (fix 17 F)
        crossed = with_doctor_names(crossed_store.state(db, patient_id, assessment))
        draft = build_draft(db, patient_id, assessment, patient_profile(context), crossed=crossed)
        return {"assessment": assessment, "draft": plan_store.proposal_dict(draft, full=True)}


def with_doctor_names(crossed: dict[str, dict]) -> dict[str, dict]:
    """Each crossed-out condition with the name of the doctor who crossed it out ("Dr X"), for the draft."""
    out = {}
    for code, x in crossed.items():
        try:
            name = clinic.doctor_name(x["by"])
        except Exception:  # the patient service may be down: the line just says "a doctor"
            name = None
        out[code] = {**x, "by_name": f"Dr. {name}" if name else None}
    return out
