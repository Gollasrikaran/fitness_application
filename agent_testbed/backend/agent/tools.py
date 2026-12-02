"""The doctor chat's tools (fix 18, phase 1).

Read-only look-ups about the one patient the doctor opened, built on code we
already have (no new rules). Plain functions, so tests call them directly;
step 4 wraps them as LangChain tools. The patient never comes from the AI:
every tool gets the record (`context`) from the server. Bad input returns
{"error": "..."}, never an exception, so the AI can correct itself.
"""

from __future__ import annotations

import re

from agent.profile import build_profile,series

from store import plans as plan_store

import difflib

from sqlalchemy import select
from sqlalchemy.orm import Session

from store import crossed as crossed_store
from store.models import Condition, Exercise

from store.models import Condition, Exercise, SafetyRule

from typing import Annotated

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from store.db import session


RECORD_VISITS = 10  # the record holds the last 10 visit dates (app/clinic.py, app/clinic_api.py)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
METRICS = {"bp": "BP", "sugar": "Sugar", "hba1c": "HbA1c", "hb": "Hb", "spo2": "SpO2",
           "pulse": "Pulse", "tsh": "TSH", "weight": "Weight", "height": "Height"}


EXERCISE_TYPES = ("aerobic", "strength", "balance", "breathing", "mobility", "stretch", "isometric")


DRAFT_FIELDS = ("source", "kind", "requested_on", "exercises", "reason", "reason_details", "ask_first",
                "instructions", "crossed_out", "changes")
PLAN_FIELDS = ("given_on", "exercises", "instructions", "minutes_per_week")


def _day(value)->str:
    return str(value or "")[:10]

def get_visits(context: dict, from_date: str | None = None, to_date: str | None = None, last_n: int | None = None) -> dict:
    """The patient's visits, newest first: all of them, those between two
    dates (YYYY-MM-DD, both included), or the last n."""

    for d in (from_date, to_date):
        if d and not _DATE.match(d):
            return {"error": f"Dates must be YYYY-MM-DD, not {d!r}."}

    visits = [v for v in context.get("visits") or []
              if (not from_date or _day(v.get("date")) >= from_date)
              and (not to_date or _day(v.get("date")) <= to_date)]

    if last_n is not None:
        visits = visits[:max(1, min(last_n, RECORD_VISITS))]
    note = f"The record holds the patient's last {RECORD_VISITS} visits only."
    return {"visits": visits, "note": note if visits else f"No visit found. {note}"}



def _vitals(context: dict) -> list[dict]:
    """Every visit's readings with its date, newest first (as nodes.programme())."""
    return context.get("vitals_recent") or [{**v.get("vitals", {}), "date": v["date"]}
                                            for v in context.get("visits") or []]


def get_readings(context: dict, metric: str)-> dict:
    """Every reading of one metric in the record, newest first, one per date,
    and its status as the rules see it (measured, one reading, too old,
    missing, conflicting). A missing reading is never given a value."""
    metric = metric.strip().lower()
    if metric not in METRICS:
        return {"error": f"Unknown reading {metric!r}. One of: {', '.join(METRICS)}."}
    vitals = _vitals(context)
    if metric == "bp":  # both numbers (series() keeps only the systolic)
        rows, seen = [], set()
        for v in vitals:
            day, bp = _day(v.get("date")), plan_store.bp_of(v)
            if day and bp and day not in seen:
                seen.add(day)
                rows.append({"date": day, "value": f"{bp[0]:g}/{bp[1]:g}"})
    else:
        rows = [{"date": day, "value": value} for day, value in series(vitals, metric)]
    status = build_profile({**context, "vitals_recent": vitals}).get(metric, {}).get("text")
    return {"reading": METRICS[metric], "readings": rows, "status": status,
            "note": None if rows else "No reading in the record: not known. Never assume a value."}



def _key(text: str) -> str:
    """"Glute Bridge", "glute_bridge", "glute-bridge" -> "glutebridge"."""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _find_exercise(db: Session, name: str) -> Exercise | dict:
    """The exercise by its name or id, any case; else an error with the closest names."""
    exercises = list(db.scalars(select(Exercise)))
    by_key = {_key(e.display_name): e for e in exercises} | {_key(e.activity_type): e for e in exercises}
    if _key(name) in by_key:
        return by_key[_key(name)]
    close = difflib.get_close_matches(name, [e.display_name for e in exercises], n=3, cutoff=0.5)
    return {"error": f"No exercise called {name!r} in our programme."
                     + (f" Did you mean: {', '.join(close)}?" if close else " Use list_programme to see them.")}


def _allowed(db: Session, facts: dict) -> tuple[list[dict], list[dict], list[str]]:
    """What a draft would get (store.plans.candidates_detail), crossed-out conditions
    not counted (as build_draft()): (allowed, left-out groups, crossed-out lines)."""
    codes, crossed = facts["codes"], facts.get("crossed") or {}
    names = {c.code: c.display_name for c in db.scalars(select(Condition).where(Condition.code.in_(codes)))}
    gone = [f"{names.get(c, c)} (crossed out on {x['at']}: not counted)" for c, x in crossed.items() if c in codes]
    allowed, _, groups = plan_store.candidates_detail(db, crossed_store.active(codes, crossed), facts.get("age"),
                                                      facts.get("bmi"), facts.get("readings") or {},
                                                      card_codes=codes)
    return allowed, groups, gone


def _entry(e: dict, ex: Exercise) -> dict:
    """An allowed exercise as the AI sees it: type, position, verdict, caution, starting dose."""
    return {"type": ex.exercise_type, "position": ex.position, "verdict": e["verdict"],
            "caution": e["notes"] or None, "days_per_week": ex.days_per_week,
            "starting_dose": plan_store.dose_text(e["sets"], e["amount"], e["unit"], ex.prescription_type,
                                                  ex.per_side)}


def check_exercise(db: Session, facts: dict, name: str) -> dict:
    """Can this patient do the exercise? Allowed, with its starting dose and any
    caution; or left out, with the rule lines that left it out. Also answers
    "why isn't X in the draft?"."""
    ex = _find_exercise(db, name)
    if isinstance(ex, dict):
        return ex
    if facts.get("doctor_writes"):
        return {"exercise": ex.display_name, "allowed": False,
                "why": ["A doctor writes this patient's plan: no exercise is chosen by the rules.",
                        *facts["doctor_writes"]]}
    allowed, groups, gone = _allowed(db, facts)
    found = next((e for e in allowed if e["activity_type"] == ex.activity_type), None)
    if found:
        out = {"exercise": ex.display_name, "allowed": True, **_entry(found, ex)}
    else:
        why = [g["line"] for g in groups if ex.display_name in g["names"]]
        if not why and ex.body_part == "hand":
            why = ["Hand exercises are offered only for hand or wrist pain (a doctor can still add them)."]
        if not why:  # e.g. not reviewed for one of the conditions: the grid's verdict
            c = next(c for c in plan_store.exercise_catalog(db, crossed_store.active(facts["codes"], facts.get("crossed") or {}),
                                                            facts.get("readings") or {}, card_codes=facts["codes"])
                     if c["activity_type"] == ex.activity_type)
            why = [f"Safety grid: {c['verdict']}" + (f" ({c['notes']})" if c["notes"] else "")
                   + " for this patient's conditions."]
        out = {"exercise": ex.display_name, "allowed": False, "why": why}
    if gone:
        out["crossed_out"] = gone
    return out


def list_programme(db: Session, facts: dict, exercise_type: str | None = None) -> dict:
    """The exercises the rules allow for this patient, best fit first, of one type or
    all; and what the rules left out."""
    kind = (exercise_type or "").strip().lower() or None
    if kind and kind not in EXERCISE_TYPES:
        return {"error": f"Unknown type {exercise_type!r}. One of: {', '.join(EXERCISE_TYPES)}."}
    if facts.get("doctor_writes"):
        return {"exercises": [], "why": ["A doctor writes this patient's plan.", *facts["doctor_writes"]]}
    allowed, groups, gone = _allowed(db, facts)
    by_type = {e.activity_type: e for e in db.scalars(select(Exercise))}
    out = {"exercises": [{"name": e["name"], **_entry(e, by_type[e["activity_type"]])} for e in allowed
                         if not kind or by_type[e["activity_type"]].exercise_type == kind],
           "left_out": [g["line"] for g in groups]}
    if gone:
        out["crossed_out"] = gone
    return out



def get_draft(context: dict) -> dict:
    """The draft waiting for review, as the doctor sees it: exercises (dose and
    why), "Why this draft" (reason), its rule lines (reason_details), "Ask before
    approving" (ask_first), the patient instructions and what was crossed out."""
    p = context.get("pending_plan")
    if not p:
        return {"draft": None, "note": "No draft is waiting for review."}
    out = {k: p[k] for k in DRAFT_FIELDS if p.get(k) not in (None, "", [])}
    if p.get("source") == "doctor":
        out["note"] = "No AI or rules draft: a doctor must write this plan (see reason)."
    return {"draft": out}


def get_plan(context: dict) -> dict:
    """The plan a doctor approved: what the patient sees now."""
    p = context.get("doctor_plan")
    if not p:
        return {"plan": None, "note": "No plan has been approved for this patient yet."}
    return {"plan": {k: p[k] for k in PLAN_FIELDS if p.get(k) not in (None, "", [])}}


def get_research(db: Session, facts: dict, exercise: str | None = None) -> dict:
    """Our research lines (data/exercise_benefits.csv) for the patient's conditions:
    what an exercise does for each, for one exercise or all."""
    codes = [c for c in facts["codes"] if c != "none"]
    query = select(SafetyRule).where(SafetyRule.condition_code.in_(codes), SafetyRule.benefit != "")
    if exercise:
        ex = _find_exercise(db, exercise)
        if isinstance(ex, dict):
            return ex
        query = query.where(SafetyRule.activity_type == ex.activity_type)
    labels = plan_store.condition_labels(db, codes)  # "BP", "Tinea": not "BP under control"
    names = {e.activity_type: e.display_name for e in db.scalars(select(Exercise))}
    lines = [{"condition": labels.get(r.condition_code, r.condition_code), "exercise": names[r.activity_type],
              "evidence": r.benefit}
             for r in db.scalars(query.order_by(SafetyRule.condition_code, SafetyRule.activity_type))]
    note = "Our research lines (research/*.md), not clinically reviewed yet."
    return {"research": lines, "note": note if lines else f"No research line for this. {note}"}



# ── The tools as the AI sees them (step 4) ──────────────────────────────────
# The docstrings are what the AI reads to choose a tool. `state` is filled by
# LangGraph from the graph state (context, facts) and is never shown to the
# AI, so it can only see the patient the doctor opened.

_session = session # tests swap in the in-memory database

def _with_db(fn, state: dict, *args) -> dict:
    """Run a tool that reads the reference data; a failure becomes a short error for the AI."""
    try:
        with _session() as db:
            return fn(db, state["facts"], *args)
    except Exception as exc:
        return {"error": f"The tool failed ({type(exc).__name__}). Answer without it and say so."}


@tool("get_visits", parse_docstring=True)
def get_visits_tool(state: Annotated[dict, InjectedState], from_date: str | None = None,
                    to_date: str | None = None, last_n: int | None = None) -> dict:
    """The patient's visits, newest first: complaint, diagnosis, vitals, medicines, instructions, follow-up.

    Use it for what happened at a visit or over a period. Give from_date and
    to_date, or last_n, or nothing for every visit in the record (its last 10).

    Args:
        from_date: First date to include, YYYY-MM-DD.
        to_date: Last date to include, YYYY-MM-DD.
        last_n: Only the latest n visits.
    """
    return get_visits(state["context"], from_date, to_date, last_n)



@tool("get_readings", parse_docstring=True)
def get_readings_tool(metric: str, state: Annotated[dict, InjectedState]) -> dict:
    """Every reading of one measurement, newest first, with its status as our rules see it.

    Use it before quoting a reading or a trend. The status says whether it is
    measured, one reading only, too old, missing or conflicting. Never judge
    whether BP, sugar or asthma is under control from it.

    Args:
        metric: One of bp, sugar, hba1c, hb, spo2, pulse, tsh, weight, height.
    """
    return get_readings(state["context"], metric)


@tool("check_exercise", parse_docstring=True)
def check_exercise_tool(name: str, state: Annotated[dict, InjectedState]) -> dict:
    """Check one exercise against our safety rules for this patient.

    Use it before saying an exercise is allowed or not, and for "why isn't X
    in the draft?". Returns allowed with the starting dose and any caution, or
    the rule lines that left it out.

    Args:
        name: The exercise's name, e.g. "Glute Bridge".
    """
    return _with_db(check_exercise, state, name)


@tool("list_programme", parse_docstring=True)
def list_programme_tool(state: Annotated[dict, InjectedState], exercise_type: str | None = None) -> dict:
    """The exercises our safety rules allow for this patient, best fit first, and what they left out.

    Use it for "which exercises can she do?". Each comes with its position
    (standing, chair, floor), any caution and the starting dose.

    Args:
        exercise_type: Only one type: aerobic, strength, balance, breathing, mobility, stretch or isometric.
    """
    return _with_db(list_programme, state, exercise_type)


@tool("get_draft")
def get_draft_tool(state: Annotated[dict, InjectedState]) -> dict:
    """The draft plan waiting for the doctor's review: exercises (dose and why), "Why this draft",
    its rule lines, "Ask before approving", the patient instructions. Use it for questions about
    the draft; explain it only from what it says."""
    return get_draft(state["context"])


@tool("get_plan")
def get_plan_tool(state: Annotated[dict, InjectedState]) -> dict:
    """The plan a doctor approved: what the patient is doing now."""
    return get_plan(state["context"])


@tool("get_research", parse_docstring=True)
def get_research_tool(state: Annotated[dict, InjectedState], exercise: str | None = None) -> dict:
    """Our research lines on what an exercise does for this patient's conditions.

    Use it for "why this exercise?" or evidence questions. Quote only these
    lines; never add evidence or numbers of your own.

    Args:
        exercise: One exercise's name, or leave out for all of them.
    """
    return _with_db(get_research, state, exercise)


TOOLS = [get_visits_tool, get_readings_tool, check_exercise_tool, list_programme_tool,
         get_draft_tool, get_plan_tool, get_research_tool]