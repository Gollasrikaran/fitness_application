"""The patient's main condition(s) (fix 19, 2026-12-03): what the plan is
mostly for. From the record's Conditions section: the conditions a doctor
recorded, else those in the health history, else none. A doctor can change
it. Every exercise's "why" starts with it (agent.draft.why_parts).

Not the colleague's patient_type: it counts words in visit diagnoses and
complaints, and never reads the recorded conditions or the health history
(P2, P5: "Skin" although a doctor recorded asthma, diabetes).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from store.models import Condition, MainChoice

DOCTOR_RECORDED = "doctor recorded"
HEALTH_HISTORY = "health history"
NONE = "none"
# How an evidence line starts for each (the rules' wording, and the AI's "recorded conditions")
_STARTS = {DOCTOR_RECORDED: ("doctor recorded", "recorded conditions"),
           HEALTH_HISTORY: ("health history", "patient's condition list")}


def source(condition: dict) -> str | None:
    """Where the record's Conditions section has it: doctor recorded, health history, or None."""
    lines = [str(x).strip().lower() for x in condition.get("evidence") or []]
    for kind in (DOCTOR_RECORDED, HEALTH_HISTORY):
        if any(line.startswith(_STARTS[kind]) for line in lines):
            return kind
    return None


def from_record(assessment: dict, active: list[str]) -> tuple[list[str], str | None]:
    """(codes, kind): the doctor-recorded conditions, else the health history ones, else ([], None)."""
    by_code = {c["code"]: c for c in assessment.get("conditions") or []}
    found = {code: source(by_code.get(code, {})) for code in active}
    for kind in (DOCTOR_RECORDED, HEALTH_HISTORY):
        codes = [c for c in active if found[c] == kind]
        if codes:
            return codes, kind
    return [], None


def _latest(db: Session, patient_id: str) -> MainChoice | None:
    return db.scalars(select(MainChoice).where(MainChoice.patient_id == patient_id)
                      .order_by(MainChoice.created_at.desc())).first()


def choose(db: Session, patient_id: str, assessment: dict | None, active: list[str]) -> dict:
    """{codes, by, at, note}. by: a doctor's id, "doctor recorded", "health
    history" or "none". The doctor's choice while one of its conditions is
    still active (`active`: not crossed out), else the record's."""
    active = [c for c in active if c != "none"]
    row = _latest(db, patient_id)
    note = None
    if row and row.codes:
        kept = [c for c in row.codes if c in active]
        if kept:
            return {"codes": kept, "by": row.by_doctor, "at": row.created_at.date().isoformat(), "note": None}
        note = "the doctor's choice is no longer active"
    codes, kind = from_record(assessment or {}, active)
    return {"codes": codes, "by": kind or NONE, "at": None, "note": note}


def set_main(db: Session, patient_id: str, codes: list[str], doctor_id: str) -> None:
    """A doctor chooses the main condition(s); [] goes back to the record's.
    Only "supported" conditions (a "refer" one gets no draft anyway)."""
    for code in codes:
        c = db.get(Condition, code)
        if c is None or c.bucket != "supported" or code == "none":
            raise ValueError(f"{code} can't be a main condition")
    db.add(MainChoice(patient_id=patient_id, codes=list(dict.fromkeys(codes)), by_doctor=doctor_id))
    db.flush()


def by_doctor(main: dict) -> bool:
    return main["by"] not in (DOCTOR_RECORDED, HEALTH_HISTORY, NONE)
