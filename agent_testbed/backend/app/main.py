"""Agent testbed API. No login: a doctor picks a patient and asks the agent
about them; a patient only sees the plan a doctor approved.

    uvicorn app.main:app --port 8001 --reload --reload-dir app --reload-dir agent --reload-dir store
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agent.draft import generate_plan
from agent.main import AgentUnavailable, close_memory, open_memory, run_turn, thread_id
from app import patient_api
from app.config import settings
from app.db import fetch_one, pool
from app.source import USING_API, clinic
from store import assessments as assessment_store
from store import cases as case_store
from store import crossed as crossed_store
from store import main_condition as main_store
from store import messages as message_store
from store import plans as plan_store
from store.db import session
from store.models import Assessment, Case, PlanProposal
from store.seed import init_store

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not USING_API:  # patient records from the clinic database (production)
        pool.open()
    init_store()  # the agent's own tables in the temporary database
    open_memory()  # the agent's conversation memory, also in the temporary database
    yield
    close_memory()
    if not USING_API:
        pool.close(timeout=1)  # don't let a slow pooler hold up --reload


app = FastAPI(title="Agent testbed", version="0.1.0", lifespan=lifespan)
# Any localhost port is allowed: Vite moves to 5176, 5177... when 5175 is busy.
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                   allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+", allow_credentials=False,
                   allow_methods=["*"], allow_headers=["*"])


# The patient API didn't answer. An unhandled error would be a bare 500
# without CORS headers, which the browser shows only as "Failed to fetch";
# this answer keeps them, so the page can say what happened.
@app.exception_handler(patient_api.PatientApiError)
def patient_api_down(_: Request, exc: patient_api.PatientApiError):
    logging.getLogger("patient_api").warning("Answered 503: %s", exc)
    return JSONResponse(status_code=503, content={
        "detail": "The patient service didn't answer. Please refresh the page."})


@app.get("/health")
def health():
    if USING_API:
        return {"status": "ok", "source": "api", "patient_api": "up" if patient_api.health() else "down"}
    return {"status": "ok", "source": "db",
            "clinic_db": fetch_one("SELECT current_setting('transaction_read_only') AS ro")}


@app.get("/doctors")
def list_doctors():
    return clinic.doctors()


@app.get("/patients")
def list_patients(doctor_id: str | None = None, search: str = "",
                  limit: int = Query(100, ge=1, le=500), min_visits: int = Query(2, ge=1, le=50)):
    return clinic.patients(doctor_id, search, limit, min_visits)


@app.get("/patients/{patient_id}/doctors")
def patient_doctors(patient_id: str):
    """The doctors who saw this patient, so a doctor can be picked after the patient."""
    return clinic.patient_doctors(patient_id)


@app.get("/patients/{patient_id}/visits")
def visit_history(patient_id: str):
    """Every visit, newest first, for the doctor's visit-history picker.
    Screen only: the AI reads the latest visits from the context."""
    visits = clinic.visit_history(patient_id)
    if visits is None:
        raise HTTPException(404, "Patient not found")
    return visits


@app.get("/patients/{patient_id}/context")
def patient_context(patient_id: str):
    context = clinic.patient_context(patient_id)
    if context is None:
        raise HTTPException(404, "Patient not found")
    return context


class ChatIn(BaseModel):
    patient_id: str
    doctor_id: str = Field(min_length=1)
    message: str = Field(min_length=1, max_length=2000)


@app.post("/chat")
def chat(body: ChatIn):
    """A doctor asks the agent about one of their patients."""
    try:
        return run_turn(body.patient_id, body.doctor_id, body.message.strip())
    except AgentUnavailable as exc:
        raise HTTPException(503, str(exc))
    except ValueError as exc:  # unknown patient
        raise HTTPException(404, str(exc))


@app.get("/chat/history")
def chat_history(patient_id: str, doctor_id: str):
    """The saved conversation, oldest first, so a reload shows it again."""
    with session() as db:
        return message_store.history(db, thread_id(patient_id, doctor_id))


# ── The agent's own data: plans, drafts, cases (temporary database) ──────────

class AssessIn(BaseModel):
    doctor_id: str = Field(min_length=1)
    # How far back readings count: the default, or older ones the doctor includes.
    reading_days: Literal[plan_store.READING_DAY_CHOICES] = plan_store.READING_DAYS


@app.post("/patients/{patient_id}/assess")
def assess(patient_id: str, body: AssessIn):
    """The doctor's "Generate plan": assess the patient (conditions, severity),
    then draft a plan for the doctor to review. Severe: a "doctor must write
    the plan" item with no exercises. Returns {assessment, draft}."""
    try:
        return generate_plan(patient_id, body.doctor_id, body.reading_days)
    except ValueError as exc:  # unknown patient
        raise HTTPException(404, str(exc))


@app.get("/patients/{patient_id}/assessment")
def latest_assessment(patient_id: str):
    with session() as db:
        return {"assessment": assessment_store.assessment_dict(assessment_store.latest(db, patient_id), full=True)}


@app.get("/patients/{patient_id}/plan")
def approved_plan(patient_id: str):
    """What the patient sees: the latest plan a doctor approved, nothing else
    (never a draft, the conditions or the assessment)."""
    with session() as db:
        plan = plan_store.latest_plan(db, patient_id)
        doctor = clinic.doctor_name(plan.doctor_id) if plan else None
        return {"plan": plan_store.patient_plan(db, plan, doctor)}


@app.get("/patients/{patient_id}/agent")
def agent_data(patient_id: str):
    """The patient's approved plan, the draft waiting for a doctor (with the
    assessment behind it), and any open case."""
    with session() as db:
        pending = plan_store.pending_proposal(db, patient_id)
        assessment = db.get(Assessment, pending.assessment_id) if pending and pending.assessment_id else None
        return {"plan": plan_store.plan_dict(plan_store.latest_plan(db, patient_id)),
                "pending": plan_store.proposal_dict(pending, full=True),
                "assessment": assessment_store.assessment_dict(assessment),
                "open_case": case_store.case_dict(case_store.open_case(db, patient_id))}


@app.get("/review-queue")
def review_queue(doctor_id: str):
    """Drafts this doctor generated that are waiting for review, oldest first."""
    with session() as db:
        items = plan_store.review_queue(db, doctor_id)
    briefs = clinic.patient_briefs([i["patient_id"] for i in items])
    return [{**i, "age": briefs.get(i["patient_id"], {}).get("age"), "sex": briefs.get(i["patient_id"], {}).get("sex")}
            for i in items]


@app.get("/review-summary")
def review_summary(doctor_id: str | None = None):
    """How doctors handled the drafts: approved as drafted, edited, rejected,
    and what they changed. With doctor_id, only that doctor's reviews."""
    with session() as db:
        return plan_store.review_summary(db, doctor_id)


def _assessment_of(db, patient_id: str | None) -> Assessment | None:
    """The assessment behind the patient's waiting draft, else their latest."""
    if not patient_id:
        return None
    pending = plan_store.pending_proposal(db, patient_id)
    a = db.get(Assessment, pending.assessment_id) if pending and pending.assessment_id else None
    return a or assessment_store.latest(db, patient_id)


def _readings_for(db, patient_id: str | None) -> dict:
    """The readings behind the patient's waiting draft (else their latest
    assessment), for the doctor's warnings."""
    a = _assessment_of(db, patient_id)
    return (a.readings or {}) if a else {}


def _crossed_for(db, patient_id: str | None) -> dict[str, dict]:
    """The patient's crossed-out conditions now (fix 17 F)."""
    if not patient_id:
        return {}
    return crossed_store.state(db, patient_id, assessment_store.assessment_dict(_assessment_of(db, patient_id)))


@app.get("/exercises")
def exercises(conditions: str = "", patient_id: str | None = None):
    """All exercises for the doctor's picker, with what the safety grid says
    for these conditions (comma-separated codes), and what the patient's
    readings rule out. A crossed-out condition doesn't count (fix 17 F);
    its missing-reading card still does."""
    codes = [c for c in conditions.split(",") if c.strip()]
    with session() as db:
        active = crossed_store.active(codes, _crossed_for(db, patient_id)) if codes else codes
        return plan_store.exercise_catalog(db, active, _readings_for(db, patient_id), card_codes=codes)


@app.get("/patients/{patient_id}/conditions")
def condition_buttons(patient_id: str, conditions: str = ""):
    """The doctor's condition buttons (fix 17 F): per condition, what the grid
    leaves out, whether it can be crossed out and its state; and what the
    readings leave out (can't be crossed out)."""
    codes = [c for c in conditions.split(",") if c.strip()]
    with session() as db:
        a = assessment_store.assessment_dict(_assessment_of(db, patient_id))
        names = {c["code"]: c["name"] for c in (a or {}).get("conditions") or [] if c.get("name")}
        crossed = crossed_store.state(db, patient_id, a)
        main = main_store.choose(db, patient_id, a, [c for c in codes if c not in crossed])  # fix 19
        out = plan_store.condition_buttons(db, codes, names, crossed, crossed_store.recently_back(db, patient_id, a),
                                           _readings_for(db, patient_id), main=main["codes"])
        return {**out, "main": main}


class CrossIn(BaseModel):
    doctor_id: str = Field(min_length=1)
    code: str = Field(min_length=1, max_length=64)
    crossed: bool  # true: cross out (no longer active); false: uncross


@app.post("/patients/{patient_id}/crossed")
def cross_condition(patient_id: str, body: CrossIn):
    """Cross out or uncross one of the patient's conditions (fix 17 F). Saved
    in the temp DB, one row per action; it lasts until uncrossed, by a
    doctor or when a later visit records the condition again."""
    with session() as db:
        try:
            crossed_store.set_crossed(db, patient_id, body.code, body.doctor_id, body.crossed)
        except ValueError as exc:  # a "refer" condition: a doctor must write the plan
            raise HTTPException(422, str(exc))
        return {"crossed": crossed_store.snapshot(_crossed_for(db, patient_id))}


class MainIn(BaseModel):
    doctor_id: str = Field(min_length=1)
    codes: list[str]  # [] = back to the record's main conditions


@app.post("/patients/{patient_id}/main")
def choose_main(patient_id: str, body: MainIn):
    """The doctor chooses the patient's main condition(s) (fix 19): first in
    every exercise's why, from the next draft. [] goes back to the record's
    (doctor recorded, else health history). Saved in main_conditions, one row
    per action."""
    with session() as db:
        try:
            main_store.set_main(db, patient_id, body.codes, body.doctor_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        return {"ok": True}


class ExerciseIn(BaseModel):
    activity_type: str
    sets: int = Field(ge=1, le=50)
    amount: float = Field(gt=0, le=1000)
    notes: str = Field(default="", max_length=500)
    days_per_week: int | None = Field(default=None, ge=1, le=7)  # the weekly plan (fix 14); None: the exercise's default


class CheckIn(BaseModel):
    conditions: list[str]
    exercises: list[ExerciseIn]
    patient_id: str | None = None  # for the readings behind the draft


@app.post("/plans/check")
def check_plan(body: CheckIn):
    """Small warnings for a doctor's edit, per exercise. They never block."""
    with session() as db:
        active = crossed_store.active(body.conditions, _crossed_for(db, body.patient_id)) if body.conditions else []
        return {"warnings": plan_store.doctor_warnings(db, [e.model_dump() for e in body.exercises], active,
                                                       _readings_for(db, body.patient_id), card_codes=body.conditions)}


class ReviewIn(BaseModel):
    doctor_id: str
    instructions: str | None = Field(default=None, max_length=4000)
    exercises: list[ExerciseIn] | None = None  # the doctor's edit; None keeps the draft's
    note: str | None = Field(default=None, max_length=1000)


def _pending(db, proposal_id: str) -> PlanProposal:
    p = db.get(PlanProposal, proposal_id)
    if p is None:
        raise HTTPException(404, "Draft not found")
    if p.status != "pending":
        raise HTTPException(409, f"Draft is already {p.status}")
    return p


@app.post("/proposals/{proposal_id}/approve", status_code=201)
def approve_proposal(proposal_id: str, body: ReviewIn):
    with session() as db:
        p = _pending(db, proposal_id)
        instructions = (body.instructions or "").strip() or p.instructions
        if not instructions:
            raise HTTPException(422, "This draft has no plan in it: write the instructions")
        exercises = None
        if body.exercises is not None:  # the doctor has the final say: only input errors are refused
            try:
                exercises = plan_store.doctor_exercises(db, [e.model_dump() for e in body.exercises])
            except ValueError as exc:
                raise HTTPException(422, str(exc))
        plan = plan_store.approve(db, p, body.doctor_id, instructions, exercises, body.note,
                                  crossed_store.snapshot(_crossed_for(db, p.patient_id)))
        return {"plan": plan_store.plan_dict(plan)}


@app.post("/proposals/{proposal_id}/reject")
def reject_proposal(proposal_id: str, body: ReviewIn):
    if not (body.note or "").strip():
        raise HTTPException(422, "Give a reason for rejecting")
    with session() as db:
        p = _pending(db, proposal_id)
        plan_store.reject(p, body.doctor_id, body.note.strip())
        return {"status": p.status}


@app.post("/cases/{case_id}/close")
def close_case(case_id: str, body: ReviewIn):
    with session() as db:
        case = db.get(Case, case_id)
        if case is None:
            raise HTTPException(404, "Case not found")
        case_store.close_case(case, body.doctor_id, (body.note or "").strip() or None)
        return {"status": case.status}
