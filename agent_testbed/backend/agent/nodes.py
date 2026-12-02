"""One function per graph node. Each returns only the state fields it changes."""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent import tools as chat_tools
from agent.conditions import Reference, RuleResult, load_reference, rule_findings
from agent.draft import with_doctor_names
from agent.llm import ask, ask_with_tools
from agent.prompts import DOCTOR_CHAT, core_block, record_block, status_block
from agent.routing import finalize
from app.source import clinic
from store import assessments as assessment_store
from store import cases as case_store
from store import crossed as crossed_store
from store import plans as plan_store
from store.db import session
from store.models import Exercise

log = logging.getLogger("agent")

HISTORY_FOR_CHAT = 20  # messages the chat model sees

MAX_TOOL_CALLS = 5  # tool calls per doctor message (fix 18); then the AI must answer with what it has
NO_ANSWER = "I couldn't put an answer together from the record. Please ask again, more narrowly."


class AgentUnavailable(Exception):
    pass


# ── load_context (no AI) ─────────────────────────────────────────

def load_context(state: dict) -> dict:
    context = clinic.patient_context(state["patient_id"])
    if context is None:
        raise ValueError("Patient not found")
    pid = state["patient_id"]
    today = date.today()
    with session() as db:
        ref = load_reference(db)
        context["assessment"] = assessment_store.assessment_dict(assessment_store.latest(db, pid))
        context["doctor_plan"] = plan_store.plan_dict(plan_store.latest_plan(db, pid))
        # The whole draft (exercises, "Why this draft", the ask list), so the chat can explain it
        # (2026-12-02); before, only its id and status.
        context["pending_plan"] = plan_store.proposal_dict(plan_store.pending_proposal(db, pid), full=True)
        context["open_case"] = case_store.case_dict(case_store.open_case(db, pid))
        # Conditions a doctor crossed out (fix 17 F): the chat's exercises leave them out, like the
        # draft screen (2026-12-02). Read only: no auto-uncross row is written from the chat.
        crossed = crossed_store.state(db, pid, context["assessment"])
        codes, context["chat_conditions"], context["chat_exercises"], facts = programme(
            db, context, ref, rule_findings(context, ref, today), context["assessment"], today,
            with_doctor_names(crossed) if crossed else {})
    # tool_calls: a new turn starts with none used (the checkpointer keeps the last turn's count).
    return {"context": context, "conditions": codes, "facts": facts, "tool_calls": 0}


# The exercise types as the chat shows them, in this order.
_TYPE_NAMES = {"aerobic": "Walking-type", "strength": "Strength", "balance": "Balance", "breathing": "Breathing",
               "mobility": "Mobility", "stretch": "Stretch", "isometric": "Holding (isometric)"}


def programme(db: Session, context: dict, ref: Reference, rules: RuleResult, assessment: dict | None,
              today: date, crossed: dict[str, dict] | None = None) ->  tuple[list[str], str, str, dict]:
    """What the chat knows about the patient's exercise safety (no AI):
    (condition codes, CONDITIONS text, EXERCISES text). The conditions as
    decided (e.g. "BP under control", not the raw bp_any) by the latest
    assessment, else by the rules alone; and the exercises of our programme
    the safety rules allow for them, as a draft would get them. `crossed`:
    conditions a doctor crossed out (store.crossed.state): still listed,
    marked as no longer active, and not used to choose the exercises (their
    missing-reading cards still apply), as in build_draft().
    missing-reading cards still apply), as in build_draft(). Also returns the
    facts the chat's tools need (fix 18): {codes, crossed, readings, age, bmi,
    doctor_writes}.
    
    """
    crossed = crossed or {}
    if assessment:
        decided, readings = assessment, assessment.get("readings") or {}
        source = f"the latest assessment ({assessment['assessed_on'][:10]}, rules and AI)"
    else:  # no plan generated yet: the rules alone, as Generate plan's first step
        decided = finalize(context, ref, rules, None, [], today)
        # Only about the missing AI step, which the chat doesn't run.
        decided["severe_reasons"] = [r for r in decided["severe_reasons"] if not r.startswith("Assessment incomplete")]
        vitals = context.get("vitals_recent") or [{**v.get("vitals", {}), "date": v["date"]}
                                                  for v in context["visits"]]
        windows = {m: ref.windows.get((m, "reading")) or d for m, d in plan_store.READING_WINDOWS.items()}
        readings = plan_store.latest_readings(vitals, today, plan_store.READING_DAYS, windows)
        readings["bmi"] = plan_store.bmi_reading(context)
        source = "our rules alone (no plan generated yet)"
    codes, reasons = decided["codes"], decided["severe_reasons"]

    lines = [f"Decided by {source}:"]
    lines += [f"- {c['name']} ({c['code']}): " + "; ".join(c["evidence"][:3]) + _crossed_note(crossed.get(c["code"]))
              for c in decided["conditions"]] or ["- none of our conditions found"]
    if reasons:
        lines.append("A doctor must write this patient's plan: " + "; ".join(reasons))
    if decided.get("concerns"):
        lines.append("Concerns: " + "; ".join(decided["concerns"]))

    patient = context.get("patient") or {}
    allowed, left_out = ([], []) if reasons else plan_store.candidates(
        db, crossed_store.active(codes, crossed), patient.get("age"), (context.get("body") or {}).get("bmi"),
        readings, card_codes=codes)
    if reasons:
        exercises = ["None: a doctor writes this patient's plan (see CONDITIONS)."]
    elif not allowed:
        exercises = ["None: no exercise in our programme is allowed for these conditions.", *left_out]
    else:
        position = {e.activity_type: e.position for e in db.scalars(select(Exercise))}
        groups = defaultdict(list)
        for e in allowed:
            groups[e["exercise_type"]].append(f"{e['name']} ({position.get(e['activity_type'])})"
                                              + (f" [caution: {e['notes']}]" if e["notes"] else ""))
        exercises = [f"- {name}: " + "; ".join(groups[kind]) for kind, name in _TYPE_NAMES.items() if groups[kind]]
        exercises += [f"Left out by the rules: {line}" for line in left_out]
    facts = {"codes": codes, "crossed": crossed, "readings": readings, "age": patient.get("age"),
             "bmi": (context.get("body") or {}).get("bmi"), "doctor_writes": reasons}
    return codes, "\n".join(lines), "\n".join(exercises), facts


def _crossed_note(x: dict | None) -> str:
    """" [CROSSED OUT by Dr X on 2026-12-02: no longer active, not used to choose exercises]", or ""."""
    if not x:
        return ""
    return (f" [CROSSED OUT by {x.get('by_name') or 'a doctor'} on {x['at']}: no longer active, "
            "not used to choose exercises]")


# ── chat (AI): a doctor asking about one of their patients ───────

def _history(messages: list) -> list[dict]:
    """The conversation in the API's shape, starting with the doctor's message."""
    turns = [{"role": "user" if isinstance(m, HumanMessage) else "assistant", "content": str(m.content)}
             for m in messages if isinstance(m, (HumanMessage, AIMessage)) and str(m.content).strip()]
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    return turns


_BOLD = re.compile(r"\*\*|__")
_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+", re.M)
_STAR_BULLET = re.compile(r"^([ \t]*)[*•][ \t]+", re.M)


def plain(text: str) -> str:
    """The reply as plain text: the chat window shows Markdown as raw
    characters ("**Correction:**"), and the model sometimes writes it
    despite the prompt."""
    return _STAR_BULLET.sub(r"\1- ", _HEADING.sub("", _BOLD.sub("", text)))

def _system(state: dict) -> str:
    """The tool-using chat's system prompt (fix 18): instructions, CONDITIONS,
    STATUS and the short PATIENT core. The rest comes from the tools."""
    ctx = state["context"]
    return (f"{DOCTOR_CHAT}\n\nCONDITIONS\n{ctx.get('chat_conditions') or 'none'}"
            f"\n\nSTATUS\n{status_block(ctx)}\n\nPATIENT\n{core_block(state)}")


def chat(state: dict) -> dict:
    system = _system(state)
    try:
        reply = ask(system, _history(state["messages"][-HISTORY_FOR_CHAT:]))
    except Exception as exc:
        log.error("Chat call failed: %s", exc)
        raise AgentUnavailable("The assistant is unavailable right now. Please try again in a minute.")
    return {"messages": [AIMessage(content=plain(reply))]}


# ── agent (AI with tools, fix 18): looks things up, then answers ─────────────

HISTORY_TURNS = 6  # earlier questions the agent sees, each with everything it looked up (fix 18)


def _turn_messages(messages: list) -> list:
    """What the agent model sees (fix 18): the last HISTORY_TURNS earlier turns
    exactly as they happened (the question, the tool calls, their full results,
    the answer), then this turn in full. Only the earlier tool-call messages'
    thinking blocks are dropped. (2026-12-02: when old tool calls were left
    out, or their results shrunk to a stub, the model saw answers its visible
    results didn't support, and told the doctor they were "not verified".)"""
    starts = [i for i, m in enumerate(messages) if isinstance(m, HumanMessage)]
    if not starts:
        return list(messages)
    first, current = starts[max(0, len(starts) - 1 - HISTORY_TURNS)], starts[-1]
    earlier = []
    for m in messages[first:current]:
        if isinstance(m, AIMessage) and m.tool_calls:  # the calls only: no text, no thinking blocks
            earlier.append(AIMessage(content="", tool_calls=m.tool_calls))
        elif isinstance(m, AIMessage):
            if str(m.text).strip():
                earlier.append(AIMessage(content=str(m.text)))
        else:  # the doctor's questions and the full tool results
            earlier.append(m)
    return earlier + list(messages[current:])


def agent(state: dict) -> dict:
    """One step of the tool-using chat: ask for tools, or answer. After
    MAX_TOOL_CALLS tool calls in this turn the model may only answer."""
    used = state.get("tool_calls", 0)
    try:
        reply = ask_with_tools(_system(state), _turn_messages(state["messages"]), chat_tools.TOOLS,
                               answer_now=used >= MAX_TOOL_CALLS)
    except Exception as exc:
        log.error("Chat agent call failed: %s", exc)
        raise AgentUnavailable("The assistant is unavailable right now. Please try again in a minute.")
    if reply.tool_calls and used < MAX_TOOL_CALLS:
        return {"messages": [reply], "tool_calls": used + len(reply.tool_calls)}
    return {"messages": [AIMessage(content=plain(str(reply.text)) or NO_ANSWER)]}



def after_agent(state: dict) -> str:
    """The graph's choice after the agent: run the tools it asked for, or finish."""
    return "tools" if getattr(state["messages"][-1], "tool_calls", None) else END


def _label(call: dict) -> str:
    """One tool call in plain words, for the "Looked up" line."""
    name, args = call["name"], call.get("args") or {}
    if name == "get_visits":
        if args.get("from_date") or args.get("to_date"):
            return f"visits {args.get('from_date') or '…'} to {args.get('to_date') or '…'}"
        n = args.get("last_n")
        return "the last visit" if n == 1 else f"the last {n} visits" if n else "all visits"
    if name == "get_readings":
        metric = str(args.get("metric", ""))
        return f"{chat_tools.METRICS.get(metric.strip().lower(), metric)} readings"
    if name == "check_exercise":
        return f"{args.get('name')} check"
    if name == "list_programme":
        return f"allowed {args['exercise_type']} exercises" if args.get("exercise_type") else "allowed exercises"
    if name == "get_research":
        return f"research on {args['exercise']}" if args.get("exercise") else "research"
    return {"get_draft": "the draft", "get_plan": "the approved plan"}.get(name, name)


def looked_up(messages: list) -> list[str]:
    """This turn's tool calls in plain words, each once, e.g. ["BP readings", "Glute Bridge check"]."""
    start = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=0)
    labels = [_label(c) for m in messages[start:] for c in (getattr(m, "tool_calls", None) or [])]
    return list(dict.fromkeys(labels))
