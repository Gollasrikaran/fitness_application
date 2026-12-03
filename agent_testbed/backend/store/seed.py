"""Create the agent_tmp schema and tables, and rebuild the reference data on
every start: our data/*.csv merged with the reference DB (store.reference).

Merge rules (BUILD_PLAN.md, "How the reference data merges"):
- A condition, exercise or rule found in either source is kept.
- Where both have a rule or a condition bucket, the stricter one wins
  (avoid > modify > safe, refer > supported). Every disagreement is logged.
- Doses come from our CSV; instructions and images from the reference DB,
  or our CSV's instructions for exercises the reference DB has no steps for.
"""
from __future__ import annotations

import csv
import logging
import re
from pathlib import Path

from sqlalchemy import text

from store.cards import parse_leave_out
from store import reference
from store.db import SCHEMA, Base, engine, session
from store.models import (AskQuestion, Condition, ConditionCard, ConditionAlias, Exercise, ReadingRule, SafetyRule, TimeWindow,
                          WarningComplaint)

log = logging.getLogger("store.seed")

DATA = Path(__file__).resolve().parent.parent / "data"
VERDICT_RANK = {"safe": 0, "modify": 1, "avoid": 2}
BUCKET_RANK = {"supported": 0, "refer": 1}
_DOSE_FIELDS = ("amount_unit", "default_sets", "default_amount", "max_sets", "max_amount")


def _rows(name: str) -> list[dict]:
    with (DATA / name).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _int(value, default=None):
    return int(value) if value not in (None, "") else default


def _float(value, default=None):
    return float(value) if value not in (None, "") else default


# Columns added to tables we keep, for databases created before them. Safe to
# run on every start.
ADDED_COLUMNS = (
    f'ALTER TABLE "{SCHEMA}".plan_proposals ADD COLUMN IF NOT EXISTS assessment_id VARCHAR(36) '
    f'REFERENCES "{SCHEMA}".assessments (id)',
    f'ALTER TABLE "{SCHEMA}".assessments ADD COLUMN IF NOT EXISTS readings JSON',
    f'ALTER TABLE "{SCHEMA}".plan_proposals ADD COLUMN IF NOT EXISTS ask_first JSON',
    f'ALTER TABLE "{SCHEMA}".plan_proposals ADD COLUMN IF NOT EXISTS reason_details TEXT',
    f'ALTER TABLE "{SCHEMA}".plan_proposals ADD COLUMN IF NOT EXISTS crossed_out JSON',
    f'ALTER TABLE "{SCHEMA}".plans ADD COLUMN IF NOT EXISTS crossed_out JSON',
    f'ALTER TABLE "{SCHEMA}".plan_proposals ADD COLUMN IF NOT EXISTS main_condition JSON',  # fix 19
)


def init_store() -> None:
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
    # Reference tables are rebuilt from their sources, so their columns follow the models.
    for model in (SafetyRule, ReadingRule, ConditionAlias, WarningComplaint, TimeWindow, AskQuestion, ConditionCard,
                  Exercise, Condition):
        model.__table__.drop(engine, checkfirst=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        # create_all doesn't add columns to tables that already exist.
        for statement in ADDED_COLUMNS:
            conn.execute(text(statement))
        # Keep the tables out of Supabase's public Data API.
        for table in Base.metadata.sorted_tables:
            conn.execute(text(f'ALTER TABLE "{SCHEMA}"."{table.name}" ENABLE ROW LEVEL SECURITY'))
    conditions, exercises, rules = _merged()
    aliases = _aliases(conditions)
    with session() as db:
        db.add_all(Condition(**c) for c in conditions.values())
        db.add_all(Exercise(**e) for e in exercises.values())
        db.flush()
        db.add_all(SafetyRule(**r) for r in rules.values())
        db.add_all(ConditionAlias(**a) for a in aliases)
        db.add_all(WarningComplaint(phrase=r["phrase"].strip().lower(), label=r["label"],
                                    stops=(r.get("stops") or "yes").strip().lower() != "no")
                   for r in _rows("warning_complaints.csv"))
        db.add_all(ReadingRule(**r) for r in reading_rules())
        db.add_all(TimeWindow(**w) for w in time_windows(conditions))
        db.add_all(AskQuestion(who=r["who"].strip(), question=r["question"].strip(), **ask_flags(r, exercises))
                   for r in _rows("ask_before_approving.csv") if r.get("question"))
        db.add_all(ConditionCard(**c) for c in condition_cards(conditions, exercises))


def ask_flags(r: dict, exercises: dict) -> dict:
    """A question's keep and only_if columns (fix 17 A). An only_if that names
    an unknown property or exercise is ignored with a warning: the question is
    then always shown, never silently lost."""
    only_if = (r.get("only_if") or "").strip()
    known = {**EXERCISE_PROPERTIES, "activity_type": set(exercises)}
    if any(prop not in known or not values or not values <= known[prop] for prop, values in parse_leave_out(only_if)):
        log.warning("Question %r: only_if %r ignored (unknown property or exercise)",
                    (r.get("question") or r.get("ask") or "")[:40], only_if)
        only_if = ""
    return {"keep": (r.get("keep") or "").strip().lower() == "yes", "only_if": only_if}


def condition_cards(conditions: dict, exercises: dict | None = None) -> list[dict]:
    """data/condition_cards.csv (fix 16), minus a card with an unknown
    condition or reading."""
    out = []
    for r in _rows("condition_cards.csv"):
        codes = [c.strip() for c in r["condition"].split("|") if c.strip()]
        readings = [m for m in [(r.get("needs") or "").strip(),
                                *[m.strip() for m in (r.get("counts_also") or "").split("|")]] if m]
        if not (r.get("needs") or "").strip() and readings:  # "counts_also" with no "needs"
            readings = ["?"]
        bad_rule = any(prop not in EXERCISE_PROPERTIES or not values or not values <= EXERCISE_PROPERTIES[prop]
                       for prop, values in parse_leave_out(r.get("if_missing")))
        # bp_any, diabetes_any...: "present, control not decided yet" (the rules' markers)
        if not codes or any(c not in conditions and c not in ALIAS_MARKERS for c in codes) \
                or any(m not in READING_FIELDS for m in readings) or bad_rule:
            log.warning("Condition card %r dropped: unknown condition, reading or exercise property", r["condition"])
            continue
        out.append({"codes": "|".join(codes), "needs": readings[0] if readings else "",
                    "counts_also": "|".join(readings[1:]),
                    **{k: (r.get(k) or "").strip()
                       for k in ("if_missing", "missing_note", "ask", "advice", "stop_signs", "stop_reason")},
                    **ask_flags(r, exercises or {})})
    log.info("Condition cards loaded: %d", len(out))
    return out


# Allowed values of the exercise properties the reading rules select on.
EXERCISE_PROPERTIES = {
    "exercise_type": {"aerobic", "strength", "isometric", "mobility", "stretch", "breathing", "balance"},
    "intensity": {"light", "moderate", "vigorous"},
    "position": {"standing", "chair", "floor"},
    "impact": {"low", "high"},
}


# The readings the rules can test, and the fields of each (store.plans.latest_readings).
READING_FIELDS = {"bp": {"sys", "dia"}, "sugar": {"high", "low"}, "hba1c": {"value"}, "hb": {"value"}, "spo2": {"value"},
                  "pulse": {"value"}, "tsh": {"value"}, "bmi": {"value"}}
_TERM = re.compile(r"^\s*([a-z]+)\s*(>=|<=|>|<)\s*(\d+(?:\.\d+)?)\s*$")


def parse_when(when: str, metric: str) -> list[list]:
    """"sys>=140 or dia>=90" -> [["sys", ">=", 140.0], ["dia", ">=", 90.0]]
    (any one term applies). ValueError for anything else."""
    terms = []
    for part in when.split(" or "):
        m = _TERM.match(part)
        if not m or m[1] not in READING_FIELDS.get(metric, ()):
            raise ValueError(f"bad term {part!r} for {metric}")
        terms.append([m[1], m[2], float(m[3])])
    return terms


def reading_rules() -> list[dict]:
    """data/reading_rules.csv, minus rows with an unknown reading, property
    or action, or a condition that can't be read."""
    out = []
    for r in _rows("reading_rules.csv"):
        try:
            if r["metric"] not in READING_FIELDS or r["field"] not in EXERCISE_PROPERTIES \
                    or r["action"] not in ("block", "allow_only"):
                raise ValueError("unknown metric, field or action")
            terms = parse_when(r["when"], r["metric"])
        except ValueError as exc:
            log.warning("Reading rule %r dropped: %s", r, exc)
            continue
        out.append({"metric": r["metric"], "band": r["band"], "when": r["when"], "terms": terms,
                    "action": r["action"], "field": r["field"],
                    "values": [v.strip() for v in r["values"].split("|") if v.strip()], "note": r["note"]})
    log.info("Reading rules loaded: %d", len(out))
    return out


# Not condition codes: the safety rules decide controlled or not (agent/conditions.py).
ALIAS_MARKERS = {"bp_any", "diabetes_any", "asthma_any", "thyroid_any"}  # thyroid_any: type not recorded (research/THYROID.md)


def time_windows(conditions: dict) -> list[dict]:
    """data/time_windows.csv, minus rows with an unknown condition, reading or
    source, or days that aren't a whole number. Empty days: no limit (for a
    reading: the default in store.plans.READING_WINDOWS)."""
    out = []
    for r in _rows("time_windows.csv"):
        what, counts_from, days = r["what"].strip(), r["counts_from"].strip(), (r["days"] or "").strip()
        known = what in READING_FIELDS if counts_from == "reading" else (
            (counts_from, what) == ("flag", "clinic_flag")  # the API's clinical flags (agent.assess.clinic_flags)
            or (counts_from, what) == ("prescription", "medicine")  # medicines the assessment AI sees (agent.assess._record)
            or (counts_from, what) == ("record", "latest_visit")  # a draft from an older record is provisional (fix 12)
            or (counts_from, what) == ("plan", "review")  # an approved plan's review date (fix 14)
            or counts_from in ("diagnosis", "complaint") and (what in conditions or what in ("any", "warning")))
        if not known or (days and not days.isdigit()):
            log.warning("Time window %r dropped: unknown condition, source or days", r)
            continue
        out.append({"what": what, "counts_from": counts_from, "days": int(days) if days else None,
                    "note": r.get("note") or ""})
    log.info("Time windows loaded: %d", len(out))
    return out


def _aliases(conditions: dict) -> list[dict]:
    """data/condition_aliases.csv, minus rows pointing at an unknown code. A
    row may name several codes separated by "|" ("djd knee spine": knee and
    spine); it becomes one alias per code."""
    out = []
    for r in _rows("condition_aliases.csv"):
        for code in (c.strip() for c in r["code"].split("|") if c.strip()):
            if code not in conditions and code not in ALIAS_MARKERS:
                log.warning("Alias %r -> %r dropped: unknown condition code", r["phrase"], code)
                continue
            out.append({"source": r["source"], "phrase": r["phrase"].strip(), "code": code, "note": r["note"] or ""})
    log.info("Condition aliases loaded: %d", len(out))
    return out


def _from_csv() -> tuple[dict, dict, dict]:
    conditions = {r["condition_code"]: {
        "code": r["condition_code"], "display_name": r["display_name"], "bucket": r["bucket"],
        "display_order": _int(r["display_order"], 0), "notes": r.get("notes") or "",
        "patient_advice": (r.get("patient_advice") or "").strip()}
        for r in _rows("conditions.csv")}
    exercises = {r["activity_type"]: {
        "activity_type": r["activity_type"], "display_name": r["display_name"],
        "prescription_type": r["prescription_type"], "amount_unit": r["amount_unit"],
        "default_sets": _int(r["default_sets"], 1), "default_amount": _float(r["default_amount"], 1),
        "max_sets": _int(r["max_sets"], 1), "max_amount": _float(r["max_amount"], 1),
        "per_side": r["per_side"].strip().lower() == "true", "rest_seconds": _int(r["rest_seconds"]),
        "progression_step": _float(r["progression_step"], 1), "priority_order": _int(r["priority_order"], 0),
        "days_per_week": min(max(_int(r.get("days_per_week"), 3), 1), 7), "effort": (r.get("effort") or "").strip(),
        # Steps and picture links, each separated by "|" (copied from the
        # reference DB on 2026-11-04 for the exercises it had them for).
        "instructions": [s.strip() for s in (r.get("instructions") or "").split("|") if s.strip()],
        "images": [u.strip() for u in (r.get("images") or "").split("|") if u.strip()],
        **{k: (r.get(k) or "").strip() for k in EXERCISE_PROPERTIES},
        "body_part": (r.get("body_part") or "").strip(),  # strength exercises: upper | lower | core
        "breath_hold": (r.get("breath_hold") or "").strip().lower() == "true"}
        for r in _rows("activity_taxonomy.csv")}
    for e in exercises.values():
        for k, allowed in EXERCISE_PROPERTIES.items():
            if e[k] not in allowed:
                log.warning("Exercise %s: %s %r is not one of %s", e["activity_type"], k, e[k], sorted(allowed))
    rules = {(r["condition_code"], r["activity_type"]): {
        "condition_code": r["condition_code"], "activity_type": r["activity_type"], "verdict": r["verdict"],
        "note": r["note"], "usefulness_rank": _int(r["usefulness_rank"]), "benefit": ""}
        for r in _rows("safety_grid.csv")}
    # Why an exercise helps a condition, from our research (2026-11-17). A line
    # for a pair the grid doesn't rule on is dropped: it would never be used.
    for r in _rows("exercise_benefits.csv"):
        rule = rules.get((r["condition_code"], r["activity_type"]))
        if rule is None:
            log.warning("Benefit %s x %s dropped: no safety rule", r["condition_code"], r["activity_type"])
            continue
        rule["benefit"] = r["benefit"].strip()
    return conditions, exercises, rules


def _merged() -> tuple[dict, dict, dict]:
    conditions, exercises, rules = _from_csv()
    ref = reference.fetch()
    disagreements: list[str] = []
    if ref:
        for r in ref["conditions"]:
            c = conditions.get(r["condition_code"])
            if c is None:
                conditions[r["condition_code"]] = {
                    "code": r["condition_code"], "display_name": r["display_name"], "bucket": r["bucket"],
                    "display_order": r["display_order"] or 0, "notes": r["notes"]}
                continue
            if r["bucket"] != c["bucket"]:
                disagreements.append(f"condition {c['code']}: csv {c['bucket']}, reference {r['bucket']}")
                if BUCKET_RANK.get(r["bucket"], 1) > BUCKET_RANK.get(c["bucket"], 1):
                    c["bucket"] = r["bucket"]
            c["notes"] = c["notes"] or r["notes"]

        for r in ref["exercises"]:
            media = {"instructions": [s.strip() for s in r["instructions"] if s and s.strip()],
                     "images": [u for u in r["images"] if u]}
            e = exercises.get(r["activity_type"])
            if e is None:
                exercises[r["activity_type"]] = {
                    **{k: r[k] for k in ("activity_type", "display_name", "prescription_type", "amount_unit",
                                         "default_sets", "default_amount", "max_sets", "max_amount",
                                         "rest_seconds", "progression_step")},
                    "per_side": bool(r["per_side"]), "priority_order": r["priority_order"] or 0, **media}
                continue
            for field in _DOSE_FIELDS:
                if r[field] is not None and r[field] != e[field]:
                    disagreements.append(f"exercise {e['activity_type']} {field}: csv {e[field]} (kept), "
                                         f"reference {r[field]}")
            e.update({k: v for k, v in media.items() if v})  # the reference DB's steps and images win when it has them

        for r in ref["rules"]:
            key = (r["condition_code"], r["activity_type"])
            mine = rules.get(key)
            if mine is None:
                rules[key] = {**r, "usefulness_rank": None}
                continue
            if r["verdict"] != mine["verdict"]:
                disagreements.append(f"rule {key[0]} x {key[1]}: csv {mine['verdict']}, reference {r['verdict']}")
                if VERDICT_RANK.get(r["verdict"], 2) > VERDICT_RANK.get(mine["verdict"], 2):
                    mine["verdict"], mine["note"] = r["verdict"], r["note"]

    # A rule must point at a known condition and exercise.
    orphans = [k for k in rules if k[0] not in conditions or k[1] not in exercises]
    for key in orphans:
        disagreements.append(f"rule {key[0]} x {key[1]} dropped: unknown condition or exercise")
        del rules[key]

    log.info("Reference data: %d conditions, %d exercises (%d with instructions), %d rules; source: %s",
             len(conditions), len(exercises), sum(1 for e in exercises.values() if e["instructions"]), len(rules),
             "data/*.csv + reference DB" if ref else "data/*.csv only")
    for line in disagreements:
        log.warning("Reference data disagreement: %s", line)
    return conditions, exercises, rules
