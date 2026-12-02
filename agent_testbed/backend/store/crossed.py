"""Crossed-out conditions (fix 17 F, 2026-12-01).

A doctor crosses out a patient's condition when it is no longer active (e.g.
tinea cured). It then stops counting when exercises are decided: the
doctor's exercise list and warnings, and the next draft's exercises. It is
still shown everywhere else (the assessment, "Ask before approving"), and a
reading or a missing-reading card still applies. Only "supported"
conditions can be crossed out; a "refer" condition (a doctor must write the
plan) never.

One row per action in agent_tmp.crossed_conditions; the latest row per
condition is its state. A crossed-out condition becomes active again when a
doctor uncrosses it, or automatically when a visit after the cross-out date
records it again (the record can say a condition is back, never that it is
cured, so crossing out is always a doctor's click).
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from store.models import Condition, CrossedCondition

AUTO = "auto"
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _latest_rows(db: Session, patient_id: str) -> dict[str, CrossedCondition]:
    rows = db.scalars(select(CrossedCondition).where(CrossedCondition.patient_id == patient_id)
                      .order_by(CrossedCondition.created_at))
    return {r.code: r for r in rows}  # the last row per code wins


def last_recorded(assessment: dict | None) -> dict[str, str]:
    """{code: the latest date in its evidence} ("visit 2026-12-15, diagnosis: …")."""
    out = {}
    for c in (assessment or {}).get("conditions") or []:
        days = [d for line in c.get("evidence") or [] for d in _DATE.findall(str(line))]
        if days:
            out[c["code"]] = max(days)
    return out


def state(db: Session, patient_id: str, assessment: dict | None = None) -> dict[str, dict]:
    """The crossed-out conditions now: {code: {by, at, note}}. A condition the
    record shows again after its cross-out date is not crossed out (its auto
    row is written by auto_uncross())."""
    recorded = last_recorded(assessment)
    out = {}
    for code, row in _latest_rows(db, patient_id).items():
        if row.action != "crossed":
            continue
        at = row.created_at.date().isoformat()
        if recorded.get(code, "") > at:  # recorded again after it was crossed out
            continue
        out[code] = {"by": row.by_doctor, "at": at, "note": row.note}
    return out


def recently_back(db: Session, patient_id: str, assessment: dict | None = None) -> dict[str, str]:
    """{code: note} for conditions that came back on their own: the latest row
    is an automatic uncross, or a pending one (state() no longer counts it)."""
    recorded = last_recorded(assessment)
    out = {}
    for code, row in _latest_rows(db, patient_id).items():
        if row.action == "uncrossed" and row.by_doctor == AUTO:
            out[code] = row.note or "recorded again"
        elif row.action == "crossed" and recorded.get(code, "") > row.created_at.date().isoformat():
            out[code] = f"recorded again on {recorded[code]}"
    return out


def auto_uncross(db: Session, patient_id: str, assessment: dict | None) -> list[str]:
    """Write an 'uncrossed' row (by 'auto') for each crossed-out condition the
    record shows again after its cross-out date. Returns the codes."""
    recorded = last_recorded(assessment)
    back = []
    for code, row in _latest_rows(db, patient_id).items():
        if row.action == "crossed" and recorded.get(code, "") > row.created_at.date().isoformat():
            db.add(CrossedCondition(patient_id=patient_id, code=code, action="uncrossed", by_doctor=AUTO,
                                    note=f"recorded again on {recorded[code]}"))
            back.append(code)
    if back:
        db.flush()
    return back


def crossable(db: Session, code: str) -> bool:
    """Only conditions the AI may draft for: never a "refer" one (that would
    bypass "a doctor must write this plan")."""
    c = db.get(Condition, code)
    return c is not None and c.bucket == "supported" and code != "none"


def set_crossed(db: Session, patient_id: str, code: str, doctor_id: str, crossed: bool) -> None:
    """Cross out or uncross one condition (a new row; nothing is overwritten)."""
    if crossed and not crossable(db, code):
        raise ValueError(f"{code} can't be crossed out: a doctor must decide its plan")
    current = _latest_rows(db, patient_id).get(code)
    if (current is not None and current.action == "crossed") == crossed:
        return  # already in that state
    db.add(CrossedCondition(patient_id=patient_id, code=code, action="crossed" if crossed else "uncrossed",
                            by_doctor=doctor_id))
    db.flush()


def active(codes: list[str], crossed: dict[str, dict]) -> list[str]:
    """The codes that count for deciding exercises; ["none"] if every one is crossed out."""
    left = [c for c in codes if c not in crossed]
    return left or ["none"]


def snapshot(crossed: dict[str, dict]) -> list[dict]:
    """What is saved with a draft or a plan: [{code, by, at}]."""
    return [{"code": code, "by": x["by"], "at": x["at"]} for code, x in sorted(crossed.items())]
