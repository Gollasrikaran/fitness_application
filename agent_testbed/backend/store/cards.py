"""Condition cards (fix 16, 2026-11-21): for each condition, the reading it
needs and what to do while that reading is missing. The cards are data
(data/condition_cards.csv → table condition_cards); this module only reads
them. A missing reading is never filled in: it stays "not known", and the
card says what to leave out until a reading arrives (e.g. no vigorous
exercise), which can only make a plan stricter.

Used by the reading limits (store.plans.reading_limits), "Ask before
approving" and the patient's instructions (agent.draft), and the stop signs
(agent.routing.finalize).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from store.models import ConditionCard


def load(db: Session) -> list[ConditionCard]:
    return list(db.scalars(select(ConditionCard).order_by(ConditionCard.id)))


def _split(text: str | None) -> list[str]:
    return [x.strip() for x in (text or "").split("|") if x.strip()]


def needed(card: ConditionCard) -> list[str]:
    """The readings that satisfy the card: its own, then the ones that count
    instead. Empty for a card with no reading (joints, back): it always applies."""
    return [m for m in [(card.needs or "").strip(), *_split(card.counts_also)] if m]


def _have(reading: dict | None) -> bool:
    """A reading the rules use (an older one the doctor included counts too)."""
    return bool(reading)


def missing(cards: list[ConditionCard], codes: list[str], readings: dict | None) -> list[ConditionCard]:
    """The cards of these conditions whose readings are all missing, and every
    card with no reading (it always applies: its red-flag question and stop signs)."""
    readings = readings or {}
    return [c for c in cards if set(_split(c.codes)) & set(codes)
            and not any(_have(readings.get(m)) for m in needed(c))]


def leave_out(card: ConditionCard) -> list[tuple[str, set[str]]]:
    """[(exercise property, values)] to leave out while the card's reading is
    missing, from "intensity=vigorous" or "exercise_type=isometric;intensity=vigorous";
    empty when the card leaves out nothing."""
    return parse_leave_out(card.if_missing)


def parse_leave_out(text: str | None) -> list[tuple[str, set[str]]]:
    out = []
    for part in (text or "").split(";"):
        prop, _, values = part.partition("=")
        if prop.strip():
            out.append((prop.strip(), {v.strip() for v in values.split("|") if v.strip()}))
    return out


def stop_signs(card: ConditionCard) -> list[str]:
    return _split(card.stop_signs)
