"""Fix 17 A (2026-12-01): "Ask before approving": the rules pick, the AI
merges and words. Must-keep questions always shown first in their own
wording; a question with only_if only when the draft has that exercise; the
AI's list checked (a question it leaves out comes back, a line with a number
not in its sources is replaced by them, at most 2 questions of its own)."""
from agent.draft import AIAsk, AIDraft, AIPick, build_draft, questions_for_ai, rules_asks, tidy_asks
from store.seed import ask_flags
from tests.test_draft import ai_down, assessment

CHEST = "Chest pain, breathlessness or dizziness when active?"
PREGNANT = "Pregnant, or planning a pregnancy?"
TABLETS = "On sugar tablets or insulin? (Low sugar during exercise)"
LEGS = "Pain in the legs when walking?"
WALK_NOW = "How much do they walk or move in a day now?"
WALK_10 = "Can they walk 10 minutes without stopping?"
FLOOR = "Can they get down to the floor and up again on their own?"
HANDS = "Are the hands sore or cracked? Wall Push-up puts weight on them: if so, leave it out."
PULSE = ("Pulse 90/min or above at 5 visits in the last 183 days (97 on 2026-10-27, 95 on 2026-10-10). "
         "Not a stop on its own: please ask about it before approving (cause of the fast pulse?).")
HEIGHT = ("Height recorded differently between visits: 158 cm (latest, 2026-10-27), 165 cm (2026-06-01). "
          "With 78 kg that is BMI 31.2 or 28.7. The BMI 30 rules depend on which is right (the latest height "
          "is used). Please check the height.")

WOMAN = {"age": 45, "sex": "F", "bmi": 24.0}
MAN_BMI_31 = {"age": 57, "sex": "MALE", "bmi": 31.2}


def ai_tidying(tidy_fn, seen=None, picks=("walk",)):
    """An AI that picks `picks` and returns tidy_fn(numbered questions) as its ask list."""
    def ask(_a, _p, _allowed, questions=None):
        if seen is not None:
            seen.update(questions or {})
        tidy = (questions or {}).get("tidy", [])
        number = lambda text: tidy.index(text) + 1
        return AIDraft(exercises=[AIPick(activity_type=k, why="helps") for k in picks], instructions="Go slowly.",
                       reason="Gentle start.", ask=[AIAsk(question=q, sources=s) for q, s in tidy_fn(number)])
    return ask


def draft(db, codes, patient, ai, concerns=()):
    a = {**assessment(codes), "concerns": list(concerns)}
    return build_draft(db, "p1", a, patient, ask_ai=ai)


# ── Must-keep questions ─────────────────────────────────────────────────────

def test_must_keep_questions_come_first_and_the_ai_never_sees_them_to_tidy(db):
    seen = {}
    p = draft(db, ["diabetes_controlled"], WOMAN, ai_tidying(lambda n: [], seen))
    card = "No sugar or HbA1c reading in the last 90 days: order a fasting sugar or HbA1c, then Generate again."
    assert p.ask_first[:4] == [card, CHEST, PREGNANT, TABLETS]
    assert set(seen["keep"]) == {card, CHEST, PREGNANT, TABLETS}
    assert not {CHEST, PREGNANT, TABLETS} & set(seen["tidy"])


def test_an_ai_copy_of_a_must_keep_question_is_not_shown_twice(db):
    p = draft(db, ["none"], WOMAN, ai_tidying(lambda n: [(CHEST, [])]))
    assert p.ask_first.count(CHEST) == 1


def test_two_diabetes_women_get_pregnancy_and_sugar_tablets_whatever_the_ai_says(db):
    """Before fix 11 two diabetes patients got different questions; pregnancy was sometimes missed."""
    drops_all = ai_tidying(lambda n: [("Anything else?", [n(LEGS), n(WALK_NOW)])])
    for age, ai in ((33, drops_all), (45, ai_tidying(lambda n: []))):
        q = draft(db, ["diabetes_controlled"], {"age": age, "sex": "F", "bmi": 24.0}, ai).ask_first
        assert PREGNANT in q and TABLETS in q and CHEST in q


def test_a_repeat_bp_is_must_keep(db):
    a = {**assessment(["bp_controlled"]), "concerns": [],
         "readings": {"bp": {"sys": 150, "dia": 95, "count": 1, "date": "2026-11-01"}}}
    p = build_draft(db, "p1", a, WOMAN, ask_ai=ai_tidying(lambda n: []))
    repeat = [x for x in p.ask_first if x.startswith("Repeat BP")]
    assert repeat and p.ask_first.index(repeat[0]) < p.ask_first.index(LEGS)


def test_a_missing_reading_card_question_is_must_keep(db):
    p = draft(db, ["diabetes_controlled"], WOMAN, ai_tidying(lambda n: []))
    assert p.ask_first[0].startswith("No sugar or HbA1c reading in the last 90 days")


# ── The AI merges and words ─────────────────────────────────────────────────

def test_the_ai_merges_two_questions_into_one(db):
    merged = "How much do they walk a day now: can they manage 10 minutes without stopping?"
    p = draft(db, ["obesity"], MAN_BMI_31, ai_tidying(lambda n: [(merged, [n(WALK_NOW), n(WALK_10)])]))
    q = p.ask_first
    assert merged in q and WALK_NOW not in q and WALK_10 not in q
    assert LEGS in q and FLOOR in q  # not covered: shown as they were


def test_the_floor_question_stays_for_bmi_30_with_no_floor_exercise(db):
    """Decided 2026-12-01: ability, not BMI, decides floor exercises (R1, R2), so the question stays."""
    assert FLOOR in draft(db, ["obesity"], MAN_BMI_31, ai_tidying(lambda n: [])).ask_first


def test_a_record_item_is_shortened(db):
    short = "Pulse 90 or above at 5 visits: any known cause?"
    p = draft(db, ["none"], MAN_BMI_31, ai_tidying(lambda n: [(short, [n(f"From the record: {PULSE}")])]),
              concerns=[PULSE])
    assert short in p.ask_first and not any(x.startswith("From the record") for x in p.ask_first)


def test_a_number_not_in_the_sources_brings_the_sources_back(db):
    invented = "Pulse 120 at 5 visits: any known cause?"
    p = draft(db, ["none"], MAN_BMI_31, ai_tidying(lambda n: [(invented, [n(f"From the record: {PULSE}")])]),
              concerns=[PULSE])
    assert invented not in p.ask_first and f"From the record: {PULSE}" in p.ask_first


def test_the_patients_age_and_bmi_may_be_quoted(db):
    line = "At BMI 31.2, how much do they walk a day now?"
    assert line in draft(db, ["obesity"], MAN_BMI_31, ai_tidying(lambda n: [(line, [n(WALK_NOW)])])).ask_first


def test_a_very_long_ai_line_is_replaced_by_its_sources(db):
    long = "How much do they walk? " * 12
    q = draft(db, ["none"], WOMAN, ai_tidying(lambda n: [(long, [n(WALK_NOW)])])).ask_first
    assert WALK_NOW in q and not any(x.startswith("How much do they walk? How much") for x in q)


def test_sources_that_are_not_questions_are_ignored(db):
    q = draft(db, ["none"], WOMAN, ai_tidying(lambda n: [("Made up?", [99])])).ask_first
    assert "Made up?" not in q and LEGS in q and WALK_NOW in q


def test_the_ai_may_add_two_questions_of_its_own(db):
    own = [("Do they have stairs at home?", []), ("Any help at home?", []), ("A third one?", [])]
    q = draft(db, ["none"], WOMAN, ai_tidying(lambda n: own)).ask_first
    assert "Do they have stairs at home?" in q and "Any help at home?" in q and "A third one?" not in q


def test_its_own_question_may_not_invent_a_number(db):
    q = draft(db, ["none"], WOMAN, ai_tidying(lambda n: [("Can they climb 3 floors?", [])])).ask_first
    assert "Can they climb 3 floors?" not in q


def test_its_own_questions_are_cut_first_over_the_limit(db, monkeypatch):
    monkeypatch.setattr("agent.draft.MAX_ASKS", 4)
    q = draft(db, ["none"], WOMAN, ai_tidying(lambda n: [("Any help at home?", [])])).ask_first
    assert "Any help at home?" not in q
    assert {CHEST, PREGNANT, LEGS, WALK_NOW} <= set(q)  # ours are never cut


# ── only_if: a question that fits the draft only with an exercise ───────────

def test_the_hands_question_only_with_wall_push_up(db):
    items = [{"text": HANDS, "keep": False, "only_if": "activity_type=wall_pushup"},
             {"text": LEGS, "keep": False, "only_if": ""}]
    assert HANDS in rules_asks(db, items, [{"activity_type": "walk"}, {"activity_type": "wall_pushup"}])
    assert rules_asks(db, items, [{"activity_type": "walk"}]) == [LEGS]
    assert HANDS not in tidy_asks(db, items, [{"activity_type": "walk"}], [])
    assert HANDS not in questions_for_ai(items)["tidy"]  # code decides it, not the AI


def test_only_if_by_exercise_property(db):
    items = [{"text": "Floor?", "keep": False, "only_if": "position=floor"}]
    assert rules_asks(db, items, [{"activity_type": "glute_bridge"}]) == ["Floor?"]
    assert rules_asks(db, items, [{"activity_type": "walk"}]) == []


def test_an_unknown_only_if_is_ignored_so_the_question_is_shown():
    exercises = {"walk": {}, "wall_pushup": {}}
    assert ask_flags({"question": "Q?", "only_if": "activity_type=no_such"}, exercises)["only_if"] == ""
    assert ask_flags({"question": "Q?", "only_if": "colour=red"}, exercises)["only_if"] == ""
    assert ask_flags({"question": "Q?", "only_if": "activity_type=wall_pushup", "keep": "yes"}, exercises) == {
        "keep": True, "only_if": "activity_type=wall_pushup"}


# ── AI down, doctor drafts ──────────────────────────────────────────────────

def test_ai_down_shows_the_full_list(db):
    p = draft(db, ["obesity"], MAN_BMI_31, ai_down, concerns=[PULSE])
    assert p.source == "rules"
    assert p.ask_first[:2] == ["No height or weight recorded: measure height and weight before approving, "
                               "then Generate again.", CHEST]
    assert {LEGS, WALK_NOW, WALK_10, FLOOR, f"From the record: {PULSE}"} <= set(p.ask_first)


def test_a_doctor_draft_has_no_exercise_only_questions(db):
    a = {**assessment(["skin_dermatitis", "high_bp"], "severe", ["BP not under control"]), "concerns": []}
    p = build_draft(db, "p1", a, WOMAN, ask_ai=ai_down)
    assert p.source == "doctor" and CHEST in p.ask_first and HANDS not in p.ask_first


# ── The height question: code's wording, only when a BMI rule depends on it ──

def test_the_height_question_is_written_by_code_with_every_height(db):
    """6959e408: 158 or 165 cm, BMI 31.2 or 28.7 (the BMI 30 rules)."""
    seen = {}
    p = draft(db, ["none"], MAN_BMI_31, ai_tidying(lambda n: [], seen), concerns=[HEIGHT])
    q = "Which height is right: 158 cm or 165 cm? (BMI 31.2 or 28.7: the BMI 30 rules depend on it.)"
    assert q in p.ask_first and not any(x.startswith("From the record: Height") for x in p.ask_first)
    assert not any("Height" in t or "height" in t for t in seen["tidy"])  # never reworded by the AI


def test_three_heights_are_all_in_the_question():
    from agent.routing import _height_concerns, height_question
    from tests.test_low_bp_underweight import heights_ctx
    [line] = _height_concerns(heights_ctx(70, ("2026-10-03", 150.0), ("2026-08-10", 155.0), ("2026-07-31", 160.0)))
    assert height_question(line) == ("Which height is right: 150 cm, 155 cm or 160 cm? "
                                     "(BMI 27.3 to 31.1 (latest 31.1): the BMI 30 rules depend on it.)")


def test_heights_that_change_no_rule_are_not_asked(db):
    """069d26fe: 159, 160, 164, 162 cm at 53 kg, BMI 19.7 to 21: a concern only."""
    from agent.routing import _height_concerns
    from tests.test_low_bp_underweight import heights_ctx
    [line] = _height_concerns(heights_ctx(53, ("2026-10-19", 159.0), ("2026-09-08", 160.0), ("2026-08-10", 164.0),
                                          ("2026-07-31", 162.0)))
    p = draft(db, ["none"], WOMAN, ai_tidying(lambda n: []), concerns=[line])
    assert not any("height" in x.lower() for x in p.ask_first)


def test_a_weight_slip_is_asked(db):
    """6959e408 (1 Dec): "Please check the weight" was shown under Concerns only."""
    slip = ("Weight recorded as 71 kg on 2026-07-10, between 78 kg (2026-06-15) and 77 kg (2026-07-14). "
            "Please check the weight (a recording slip, or a real change).")
    short = "Was the 71 kg on 2026-07-10 a recording slip?"
    p = draft(db, ["none"], MAN_BMI_31, ai_tidying(lambda n: [(short, [n(f"From the record: {slip}")])]),
              concerns=[slip])
    assert short in p.ask_first
