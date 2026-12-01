"""The assessment: what is the patient's problem, and must a doctor write the
plan? Run when a doctor clicks "Generate plan" (BUILD_PLAN.md, phase 4).

  1. rules     agent.conditions: aliases and warning complaints (data, no AI)
  2. AI        reads the same record, picks codes from the reference list,
               quoting the record for each
  3. checks    an AI code outside the list, or a quote not in the record, is
               dropped (and kept in `dropped` for audit)
  4. safety    agent.routing.finalize: the rules decide severity; the AI can
               only add conditions and raise it
  5. saved     store.models.Assessment

If the AI fails, the rules' result is used alone; with nothing found, a
doctor decides.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from agent.profile import build_profile, profile_text
from agent.conditions import Finding, RuleResult, has_phrase, is_recent, load_reference, rule_findings, words
from agent.llm import MODEL, ask_structured
from agent.prompts import ASSESS
from agent.routing import finalize
from app.source import clinic
from store import assessments as assessment_store
from store import plans as plan_store
from store.db import session
from store.models import Assessment

log = logging.getLogger("agent.assess")


class AIFinding(BaseModel):
    code: str
    quote: str = Field(description="Words copied exactly from PATIENT_RECORD")
    where: str = Field(description='Visit date and field, e.g. "visit 2026-10-10, diagnosis"')


class SevereReason(BaseModel):
    quote: str = Field(description="Words copied exactly from PATIENT_RECORD that make the case severe")
    where: str = Field(description='Visit date and field, e.g. "visit 2026-10-10, complaint"')


class AIAssessment(BaseModel):
    conditions: list[AIFinding]
    problem: str
    body_area: str
    severity: Literal["mild", "moderate", "severe"]
    severe_because: SevereReason | None = Field(default=None, description="Required when severity is severe; "
                                                "null otherwise")
    concerns: list[str] = Field(default_factory=list)
    medicine_notes: list[str] = Field(default_factory=list, description="One item per medicine on latest_prescription "
                                      "that changes exercise: '<medicine>: <effect>'; empty if none does")
    missing: list[str] = Field(default_factory=list)


def _visits_for_ai(visits: list[dict], today: date | None, medicine_days: int | None) -> list[dict]:
    """The visits, with medicines only from visits in the last `medicine_days`
    days (data/time_windows.csv, row "medicine"): older prescriptions have
    usually ended. None: every visit keeps its medicines."""
    if today is None or medicine_days is None:
        return visits
    return [v if is_recent(v["date"], today, medicine_days) else {k: x for k, x in v.items() if k != "medicines"}
            for v in visits]


# "5 days", "2 weeks", "1 month", "x 10 day": a course's length (fix 04, 2026-11-20).
_COURSE = re.compile(r"\b(\d{1,3})\s*(days?|weeks?|wks?|months?)\b", re.I)
_UNIT_DAYS = {"d": 1, "w": 7, "m": 30}


def course_days(item: dict) -> int | None:
    """How many days a medicine is prescribed for: its duration field, else
    the duration written in its text (the API often puts everything in the
    name: "Azee — 1-0-0 · After food · 5 days"). None when not written."""
    for text in (item.get("duration"), item.get("name")):
        matches = _COURSE.findall(str(text or ""))
        if matches:
            n, unit = matches[-1]
            return int(n) * _UNIT_DAYS[unit[0].lower()]
    return None


def _taking(item: dict, prescribed: str, today: date, medicine_days: int | None) -> bool:
    """Still being taken on `today`: the course hasn't ended (prescription
    date + duration). With no duration written, the medicine window counts."""
    days = course_days(item)
    if days is not None:
        return date.fromisoformat(str(prescribed)[:10]) + timedelta(days=days) >= today
    return medicine_days is None or is_recent(prescribed, today, medicine_days)


ENDED = "every course on this prescription has ended: the patient takes no medicine from it now"


def _latest_prescription(context: dict, today: date | None, medicine_days: int | None) -> dict | None:
    """The latest prescription, for the AI's medicine_notes: only the
    medicines still being taken (fix 04: 30ca6dbf got drowsiness warnings for
    a 5-day course that ended 7 weeks before). None when none are."""
    meds = context.get("medicines") or {}
    if not meds.get("items") or not meds.get("from"):
        return None
    if today is None:
        return {"date": meds["from"], "medicines": meds["items"]}
    taking = [m for m in meds["items"] if _taking(m, meds["from"], today, medicine_days)]
    if taking:
        return {"date": meds["from"], "medicines": taking}
    # Every course has ended (2026-11-20, after the test run): said in so many
    # words, or the AI lists "current medicines" as missing.
    return {"date": meds["from"], "medicines": [], "note": ENDED}


def older_complaints(context: dict, today: date | None, days: int | None) -> list[dict]:
    """Complaints from visits older than the ones the AI reads in full, within
    the complaint window (fix 10, 2026-11-20): 6959e408's "Muscles pain in
    legs" (14 Jul) was the 11th visit, so nobody saw it. Date and words only,
    newest first, each once."""
    shown = {str(v["date"])[:10] for v in context["visits"]}
    out, seen = [], set()
    for v in context.get("visits_all") or []:
        day, text = str(v["date"])[:10], (v.get("complaint") or "").strip()
        if not text or day in shown or (day, text.lower()) in seen:
            continue
        if today is not None and days is not None and not is_recent(day, today, days):
            continue
        seen.add((day, text.lower()))
        out.append({"date": day, "complaint": text})
    return out


def _record(context: dict, today: date | None = None, medicine_days: int | None = None,
            complaint_days: int | None = None, windows: dict | None = None) -> dict:
    """What the AI reads: the clinical facts only. `readings`: every reading
    with its status in words (fix 16a), so a missing one is never guessed."""
    return {"patient": {k: context["patient"][k] for k in ("age", "sex")}, "body": context["body"],
            "readings": profile_text(build_profile(context, today, windows)),
            "latest_prescription": _latest_prescription(context, today, medicine_days),
            "recorded_conditions": context["conditions"]["doctor_recorded"],
            "condition_list": context["conditions"]["long_term_conditions"],
            "health_history": context["conditions"]["health_history"], "history_other": context["history_other"],
            "visits": _visits_for_ai(context["visits"], today, medicine_days),
            "older_complaints": older_complaints(context, today, complaint_days),
            "vital_flags": context["vital_flags"], "alerts": context["alerts"]}


def _strings(value) -> list[str]:
    """Every field name and value, so a quote like "bp: 144/82" is found."""
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (str(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [str(value)] if value is not None else []


def clinic_flags(context: dict, today: date, days: int) -> list[str]:
    """The colleague's high and medium clinical flags (API source only), one
    line each, for the AI's concerns. Information only: they are sent apart
    from PATIENT_RECORD, so a quote from them never counts as evidence.
    Left out: medicine flags (we build nothing on medicines), and flags marked
    "past" whose latest evidence is older than `days` (data/time_windows.csv,
    row clinic_flag). Current and undated flags are kept."""
    return [f"{f.get('level')}: {f['title']} ({f.get('evidence')}) [{_flag_when(f)}]"
            for f in _recent_flags(context, today, days)]


def _recent_flags(context: dict, today: date, days: int) -> list[dict]:
    out = []
    for f in (context.get("clinical_summary") or {}).get("flags") or []:
        if not f.get("title") or f.get("kind") == "medication":
            continue
        as_of = f.get("as_of") or None
        if f.get("time") == "past" and as_of and not is_recent(as_of, today, days):
            continue
        out.append(f)
    return out


def _flag_when(f: dict) -> str:
    as_of = f.get("as_of") or None
    if f.get("undated") or not as_of:
        return "undated"
    return f"{'past' if f.get('time') == 'past' else 'current'}, last seen {as_of}"


def flag_concerns(context: dict, today: date, days: int) -> list[str]:
    """The same flags as concerns for the doctor, written here, not by the AI,
    so each keeps its date (2026-11-16: the AI dropped "last seen" dates).
    Only the evidence's first part: the rest names medicines or repeats."""
    lines = []
    for f in _recent_flags(context, today, days):
        evidence, when = str(f.get("evidence") or "").split(" · ")[0], _flag_when(f)
        said = when == "undated" and "undated" in evidence.lower()  # "(undated report)" already says it
        lines.append(f"Clinic flag: {f['title']}: {evidence}" + ("" if said else f" ({when})"))
    return lines


def _ask_ai(record: dict, ref, rules: RuleResult, today: date, flags: list[str] | None = None) -> AIAssessment:
    conditions = "\n".join(f"- {code}: {c['name']}" + (f" ({c['notes']})" if c["notes"] else "")
                           for code, c in ref.conditions.items() if code != "none")
    # bp_any / diabetes_any are the rules' "controlled or not, to be decided" markers.
    shown = {"bp_any": "blood pressure (controlled or not: decided from vital flags)",
             "diabetes_any": "diabetes (controlled or not: decided from vital flags)",
             "asthma_any": "asthma (controlled or not: decided by the rules)",
             "thyroid_any": "thyroid, type not recorded (underactive or overactive: decided by the rules)"}
    found = "\n".join(sorted({f"- {shown.get(f.code, f.code)}: {f.where}: \"{f.quote}\""
                              for f in rules.findings})) or "- nothing"
    windows = ", ".join(f"{code} {days}" for (code, src), days in sorted(ref.windows.items())
                        if src == "diagnosis" and days) or "none"
    prompt = ASSESS.format(today=today.isoformat(), conditions=conditions, found=found, windows=windows,
                           complaint_days=ref.complaint_days())
    message = "PATIENT_RECORD\n" + json.dumps(record, ensure_ascii=False, default=str)
    message += "\n\nCLINIC_FLAGS\n" + ("\n".join(f"- {f}" for f in flags) if flags else "- none")
    return ask_structured(prompt, message, AIAssessment)


# Whether BP or sugar is under control is the clinic's vital flags' call, not
# the AI's: an AI "not controlled" stands only when the record itself says so.
_FLAGS_DECIDE = {"high_bp": "bp_any", "diabetes": "diabetes_any", "asthma_uncontrolled": "asthma_any"}
_SAYS_UNCONTROLLED = re.compile(r"uncontrol|not (under )?control|poor(ly)? control|urgency|crisis|exacerbation",
                                re.I)


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _too_old(f: AIFinding, ref, today: date | None) -> int | None:
    """The time window (days) an AI finding is older than, by the visit date
    in its `where`; None when it counts (no window, no date, or recent)."""
    if today is None or not (m := _DATE.search(f.where)):
        return None
    days = ref.complaint_days(f.code) if "complaint" in f.where.lower() else ref.diagnosis_days(f.code)
    return days if days is not None and not is_recent(m[0], today, days) else None


def _quotable(record: dict) -> dict:
    """The record an AI quote must come from: without `readings`, our own
    summary of the readings (fix 16a), which isn't the clinic's words
    (2026-11-21: the AI quoted "BMI: 31.2" from it as evidence for obesity)."""
    return {k: v for k, v in record.items() if k != "readings"}


def _check(ai: AIAssessment, ref, record: dict, today: date | None = None) -> tuple[list[Finding], list[dict], list[str]]:
    """Keep AI findings with a known code and a quote that is really in the
    record, within the code's time window (data/time_windows.csv). Returns
    (kept, dropped, concerns): an AI "not listed" finding becomes a concern
    for the doctor, not a reason on its own to stop the plan."""
    record_words = words(" | ".join(_strings(_quotable(record))))
    kept, dropped, concerns = [], [], []
    for f in ai.conditions:
        if (f.code not in ref.conditions and f.code not in ("bp_any", "diabetes_any", "asthma_any")) \
                or f.code == "none":
            dropped.append({**f.model_dump(), "why": "not a code in the reference list"})
        elif not has_phrase(record_words, words(f.quote)):
            dropped.append({**f.model_dump(), "why": "quote not found in the record"})
        elif (days := _too_old(f, ref, today)) is not None:
            dropped.append({**f.model_dump(), "why": f"older than its {days}-day time window"})
        elif f.code == "other_unlisted":
            concerns.append(f"Not in our exercise list: \"{f.quote}\" ({f.where})")
        else:
            code = f.code if _SAYS_UNCONTROLLED.search(f.quote) else _FLAGS_DECIDE.get(f.code, f.code)
            kept.append(Finding(code, "ai", f.where, f.quote, "complaint" in f.where.lower()))
    return kept, dropped, concerns


def checked_severe(ai: AIAssessment, record: dict) -> dict | None:
    """The AI's reason for "severe", kept only if its quote is really in the
    record (fix 15, 2026-11-21: 03cf014c was rated severe once with no
    reason). None: no reason, or one not found; routing.finalize() then
    shows the rating as a concern instead of a stop."""
    because = ai.severe_because
    if ai.severity != "severe" or because is None or not because.quote.strip():
        return None
    if not has_phrase(words(" | ".join(_strings(_quotable(record)))), words(because.quote)):
        return None
    # 2026-12-01 (middle way): only a reason from a doctor's diagnosis stops the
    # draft (routing.finalize). Checked in the diagnosis texts themselves, not
    # taken from the AI's own "where".
    return {**because.model_dump(), "from_diagnosis": has_phrase(words(" | ".join(diagnosis_texts(record))),
                                                                 words(because.quote))}


DIAGNOSIS_FIELDS = ("diagnosis_provisional", "diagnosis_confirmed")


def diagnosis_texts(record: dict) -> list[str]:
    """Every visit diagnosis the AI read (provisional or confirmed)."""
    return [str(v[k]) for v in record.get("visits") or [] for k in DIAGNOSIS_FIELDS if v.get(k)]

# The AI's free text must not say whether BP, sugar or asthma is under control:
# the rules decide that, and the conditions list shows it. The prompt says so,
# but the AI still wrote "controlled diabetes" for bd8b445c (2026-11-16), whose
# sugar control the rules could not know. So the words are removed here.
_CONTROL_CLAIM = re.compile(r"\s*\b(?:(?:well|poorly|adequately|not)[\s-]+)?(?:un)?controlled\b"
                            r"|\s*\b(?:(?:is|are)\s+)?(?:not\s+|well\s+)?under\s+control\b", re.I)


def _unlabelled(note: str, label: str) -> str:
    """"Clinic flag: x" -> "x", so the label isn't written twice."""
    return re.sub(rf"^\s*{label}\s*:\s*", "", note, flags=re.I)


def no_control_claims(text: str) -> str:
    """"obesity and controlled diabetes" -> "obesity and diabetes"."""
    return re.sub(r"\s+([.,;])", r"\1", _CONTROL_CLAIM.sub("", text or "")).strip()


# "Glimperide: low sugar...; Telmisartan: dizziness..." -> one note per medicine
_NEXT_MEDICINE = re.compile(r";\s*(?=[A-Za-z][\w .+\-/()]{0,40}:)")


def shown_text(answer: AIAssessment) -> dict:
    """The AI's problem and concerns as the doctor sees them: no control
    claims, and the medicine notes joined to the concerns, one per medicine,
    labelled "Medicine: ..." (the clinic flags are added by flag_concerns)."""
    medicines = [m.strip() for n in answer.medicine_notes for m in _NEXT_MEDICINE.split(_unlabelled(n, "medicine"))]
    notes = [*answer.concerns, *(f"Medicine: {m.rstrip('.')}" for m in medicines if m)]
    return {"problem": no_control_claims(answer.problem),
            "concerns": [c for c in map(no_control_claims, notes) if c and not about_provisional(c)]}


# In this clinic every diagnosis is in the "provisional" field (fix 07,
# 2026-11-20): an item that only says so is noise, e.g. "Asthma diagnosis …
# is recorded as provisional", "confirmed diagnosis (current diagnosis is
# provisional)". The prompt says so; this catches what the AI still writes.
_PROVISIONAL = re.compile(r"\b(?:recorded|listed|marked|written|noted|only|still|remains?|is|are)\s+(?:as\s+)?"
                          r"provisional\b|\bconfirmed diagnosis\b|\bnot (?:yet )?confirmed\b|\bunconfirmed\b|"
                          r"\bdiagnosis is provisional\b|\bprovisional (?:diagnosis )?only\b", re.I)


def about_provisional(item: str) -> bool:
    return bool(_PROVISIONAL.search(item or ""))


_QUOTED = re.compile(r'"([^"]+)"')


def new_unlisted(unlisted: list[str], concerns: list[str]) -> list[str]:
    """The AI's "Not in our exercise list: "<quote>"" items, without those
    whose quote a rules concern already shows (6959e408, 2026-11-20: leg pain
    twice, once as the rules' leg-pain concern and once from the AI)."""
    shown = " ".join(concerns).lower()
    return [u for u in unlisted if not ((m := _QUOTED.search(u)) and m[1].strip().lower() in shown)]


_MISSING_READING = {"bp": re.compile(r"\b(blood pressure|bp)\b", re.I),
                    "sugar": re.compile(r"\b(sugar|glucose)\b", re.I)}

def _drop_known_missing(missing: list[str], readings: dict) -> list[str]:
    have = {k for k in _MISSING_READING if readings.get(k) and not readings[k].get("older")}
    return [m for m in missing if not any(_MISSING_READING[k].search(m) for k in have) and not about_provisional(m)]


def run_assessment(patient_id: str, doctor_id: str, today: date | None = None,
                   context: dict | None = None, reading_days: int = plan_store.READING_DAYS) -> dict:
    """`reading_days` above the default: the doctor included older readings."""
    today = today or date.today()
    context = context or clinic.patient_context(patient_id)
    if context is None:
        raise ValueError("Patient not found")
    with session() as db:
        ref = load_reference(db)
    rules = rule_findings(context, ref, today)
    windows = {m: ref.windows.get((m, "reading")) or d for m, d in plan_store.READING_WINDOWS.items()}
    record = _record(context, today, ref.medicine_days(), ref.complaint_days(), windows)
    readings = plan_store.latest_readings(context["vitals_recent"], today, reading_days, windows)
    readings["bmi"] = plan_store.bmi_reading(context)  # for the obesity card (fix 16)


    ai, checked, ai_findings, dropped, unlisted, shown = None, None, [], [], [], {}
    try:
        answer = _ask_ai(record, ref, rules, today, clinic_flags(context, today, ref.flag_days()))
        ai_findings, dropped, unlisted = _check(answer, ref, record, today)
        ai = answer.model_dump()  # kept as the AI wrote it, for audit (ai_output)
        checked = {**ai, "severe_because": checked_severe(answer, record)}  # what the rules may trust
        shown = shown_text(answer)
    except Exception as exc:  # the rules' result stands on its own
        log.error("Assessment AI call failed for patient %s: %s", patient_id, exc)

    result = finalize(context, ref, rules, checked, ai_findings, today)
    with session() as db:
        saved = Assessment(
            patient_id=patient_id, doctor_id=doctor_id, codes=result["codes"], conditions=result["conditions"],
            severity=result["severity"], severe_reasons=result["severe_reasons"],
            problem=shown.get("problem", ""), body_area=(ai or {}).get("body_area", ""),
            concerns=[*result["concerns"], *shown.get("concerns", []),
                      *flag_concerns(context, today, ref.flag_days()), *new_unlisted(unlisted, result["concerns"])], missing=_drop_known_missing((ai or {}).get("missing", []), readings),
            unmapped=rules.unmapped, warnings=rules.warnings, ai_status="ok" if ai else "failed",
            ai_output=ai, dropped=dropped, model=MODEL,
            readings={**readings, "days": reading_days, "windows": windows})
        db.add(saved)
        db.flush()
        return assessment_store.assessment_dict(saved, full=True)
