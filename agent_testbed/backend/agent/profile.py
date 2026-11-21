"""The patient profile (fix 16a, 2026-11-21): every reading and body
measure with its status, built in memory from the clinic record. Plain
code, no AI, read-only: nothing is written anywhere.

The one rule: never invent a value. A missing reading stays missing and
says so; what it means for the plan is decided per condition (the
condition cards, fix 16), not here. Statuses:

  measured     two or more readings within the window (BP: their average)
  one_reading  one reading within the window
  too_old      readings exist, all older than the window
  conflicting  readings disagree (height; a weight that jumps and comes back)
  missing      never recorded

The values come from the same functions the rules use (store.plans), so
the profile and the rules never disagree.
"""
from __future__ import annotations

from datetime import date
from statistics import median

from store import plans as plan_store

# Readings outside these ranges are typing errors (store.plans._PLAUSIBLE, plus body measures).
_HEIGHT = (100, 220)
_WEIGHT = (20, 250)
_NAMES = {"bp": "BP", "sugar": "Sugar", "hba1c": "HbA1c", "hb": "Hb", "spo2": "SpO2", "pulse": "Pulse", "tsh": "TSH"}

WEIGHT_JUMP = 0.05  # a weight this far (5%) from both its neighbours, which agree with each other: a recording slip
PULSE_FAST = 90     # resting pulse at or above (research/THYROID.md: "above 90"; agent.routing.THYROID_FAST_PULSE)
PULSE_FAST_VISITS = 2  # at this many visit dates within the complaint window: a concern for the doctor


def _day(v: dict) -> str | None:
    return str(v["date"])[:10] if v.get("date") else None


def _number(value, lo: float, hi: float) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def series(vitals: list[dict], metric: str) -> list[tuple[str, float]]:
    """(date, value) of one reading, one per date (the newest record of the
    date), newest first. BP's value is the systolic; sugar's the highest."""
    out: dict[str, float] = {}
    for v in vitals:
        day = _day(v)
        if day is None or day in out:
            continue
        if metric == "bp":
            bp = plan_store.bp_of(v)
            value = bp[0] if bp else None
        elif metric == "height":
            value = _number(v.get("height_cm"), *_HEIGHT)
        elif metric == "weight":
            value = _number(v.get("weight_kg"), *_WEIGHT)
        else:
            lo, hi = plan_store._PLAUSIBLE[metric]
            found = [x for k in plan_store._VITAL_KEYS[metric] if (x := _number(v.get(k), lo, hi)) is not None]
            value = max(found) if found else None
        if value is not None:
            out[day] = value
    return sorted(out.items(), reverse=True)


def _age(day: str, today: date) -> int:
    return (today - date.fromisoformat(day)).days


def _reading_field(vitals: list[dict], metric: str, today: date, window: int) -> dict:
    found = series(vitals, metric)
    recent = [d for d, _ in found if _age(d, today) <= window]
    name = _NAMES[metric]
    if not found:
        return {"status": "missing", "value": None, "date": None, "window": window,
                "text": f"{name}: missing (never recorded)"}
    if not recent:
        day, value = found[0]
        old = plan_store.reading_text(metric, _value(vitals, metric, day, today))
        return {"status": "too_old", "value": None, "date": day, "window": window,
                "text": f"{name}: too old (latest {old}; counts for {window} days)"}
    reading = (plan_store.latest_bp(vitals, today, windows={"bp": window}) if metric == "bp"
               else plan_store._latest_value(vitals, today, metric, windows={metric: window}))
    status = "measured" if len(recent) > 1 else "one_reading"
    shown = plan_store.reading_text(metric, reading)
    what = "one reading, " if status == "one_reading" else ""
    return {"status": status, "value": reading, "date": recent[0], "count": len(recent), "window": window,
            "text": f"{name}: {what}{shown}"}


def _value(vitals: list[dict], metric: str, day: str, today: date) -> dict:
    """The reading of one date, in store.plans' shape (for reading_text)."""
    on_day = [v for v in vitals if _day(v) == day]
    if metric == "bp":
        return plan_store.latest_bp(on_day, today, windows={"bp": 100_000})
    return plan_store._latest_value(on_day, today, metric, windows={metric: 100_000})


def _heights(vitals: list[dict]) -> dict:
    found = series(vitals, "height")
    if not found:
        return {"status": "missing", "value": None, "text": "Height: missing (never recorded)"}
    values = {h for _, h in found}
    latest = found[0][1]
    if max(values) - min(values) > _HEIGHT_DIFFERS:
        others = ", ".join(f"{h:g} cm on {d}" for d, h in found[1:] if h != latest)
        return {"status": "conflicting", "value": latest, "date": found[0][0],
                "text": f"Height: conflicting ({latest:g} cm latest; also {others})"}
    return {"status": "measured" if len(found) > 1 else "one_reading", "value": latest, "date": found[0][0],
            "text": f"Height: {latest:g} cm ({found[0][0]})"}


_HEIGHT_DIFFERS = 2  # cm (agent.routing.HEIGHT_DIFFERS_CM, fix 08)


def weight_jumps(vitals: list[dict]) -> list[tuple[str, float, tuple[str, float], tuple[str, float]]]:
    """Weights that differ by more than WEIGHT_JUMP from both the reading
    before and after, while those two agree: a likely slip (6959e408: 71 kg
    on 2026-07-10 between 77 and 78). A steady loss or gain is not a jump.
    [(date, kg, (date before, kg), (date after, kg))]."""
    found = sorted(series(vitals, "weight"))  # oldest first
    out = []
    for (d0, w0), (d, w), (d1, w1) in zip(found, found[1:], found[2:]):
        if abs(w0 - w1) / median((w0, w1)) <= WEIGHT_JUMP and min(abs(w - w0) / w0, abs(w - w1) / w1) > WEIGHT_JUMP:
            out.append((d, w, (d0, w0), (d1, w1)))
    return out


def _weight(vitals: list[dict]) -> dict:
    found = series(vitals, "weight")
    if not found:
        return {"status": "missing", "value": None, "text": "Weight: missing (never recorded)"}
    latest_day, latest = found[0]
    jumps = weight_jumps(vitals)
    if jumps:
        slips = ", ".join(f"{w:g} kg on {d}" for d, w, _, _ in jumps)
        return {"status": "conflicting", "value": latest, "date": latest_day,
                "text": f"Weight: {latest:g} kg ({latest_day}); readings that don't fit: {slips}"}
    return {"status": "measured" if len(found) > 1 else "one_reading", "value": latest, "date": latest_day,
            "text": f"Weight: {latest:g} kg ({latest_day})"}


def build_profile(context: dict, today: date | None = None, windows: dict | None = None) -> dict:
    """{field: {"status", "value", "date", "text", ...}} for age, sex,
    height, weight, BMI and every reading (BP, sugar, HbA1c, Hb, SpO2,
    pulse), each within its window (`windows`, else store.plans.READING_WINDOWS)."""
    today = today or context.get("as_of") or date.today()
    vitals = context.get("vitals_recent") or []
    patient, body = context.get("patient") or {}, context.get("body") or {}
    out = {
        "age": {"status": "measured" if patient.get("age") is not None else "missing", "value": patient.get("age")},
        "sex": {"status": "measured" if patient.get("sex") else "missing", "value": patient.get("sex")},
        "height": _heights(vitals),
        "weight": _weight(vitals),
    }
    bmi = body.get("bmi")
    # The BMI uses the latest height and weight. A weight slip always sits between two
    # readings, so never the latest: only a conflicting height makes the BMI uncertain.
    shaky = ["height"] if out["height"]["status"] == "conflicting" else []
    out["bmi"] = ({"status": "missing", "value": None, "text": "BMI: missing (no height or weight)"} if bmi is None
                  else {"status": "conflicting" if shaky else "measured", "value": bmi,
                        "text": f"BMI: {bmi:g}" + (f" (check the {' and '.join(shaky)})" if shaky else "")})
    for metric in _NAMES:
        window = (windows or {}).get(metric) or plan_store.READING_WINDOWS[metric]
        out[metric] = _reading_field(vitals, metric, today, window)
    return out


def profile_text(profile: dict) -> list[str]:
    """The profile in words, for the AI and the doctor: one line per field."""
    return [profile[k]["text"] for k in ("height", "weight", "bmi", *_NAMES) if profile.get(k, {}).get("text")]


# ── New checks on the record (fix 16a) ──────────────────────────────────────

def weight_concerns(context: dict) -> list[str]:
    return [f"Weight recorded as {w:g} kg on {d}, between {w0:g} kg ({d0}) and {w1:g} kg ({d1}). "
            "Please check the weight (a recording slip, or a real change)."
            for d, w, (d0, w0), (d1, w1) in weight_jumps(context.get("vitals_recent") or [])]


def pulse_concerns(context: dict, today: date | None, days: int) -> list[str]:
    """A pulse of PULSE_FAST or more at PULSE_FAST_VISITS or more visit dates
    within `days` (the complaint window): 6959e408 (80 in May-June, 90-96
    since August), 069d26fe (98-101 at 3 visits). Older than the 30-day
    reading window, so the reading rules never saw them. A concern only."""
    fast = [(d, p) for d, p in series(context.get("vitals_recent") or [], "pulse")
            if p >= PULSE_FAST and (today is None or _age(d, today) <= days)]
    if len(fast) < PULSE_FAST_VISITS:
        return []
    shown = ", ".join(f"{p:g} on {d}" for d, p in fast)
    return [f"Pulse {PULSE_FAST}/min or above at {len(fast)} visits in the last {days} days ({shown}). "
            "Not a stop on its own: please ask about it before approving (cause of the fast pulse?)."]
