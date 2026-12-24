from voice_service.result import build_result

REPORT = {"claude_usd": 0.0123, "tts_chars": 456, "seconds": 30, "error": None}
CALLER = [{"role": "caller", "text": "Hello, shop."}, {"role": "agent", "text": "Hi"}]
QUOTE = {"total_cents": 45000, "eta_minutes": 90, "subtotal_cents": 40000,
         "earliest_service": "tomorrow 8am"}
ALLOWED = {"outcome", "transcript", "breakdown", "total_cents", "eta_minutes",
           "eta_text", "note", "costs", "recording_path", "voice", "language"}


def _build(actions, **kw):
    kw.setdefault("answered", True)
    kw.setdefault("voicemail", False)
    return build_result(actions, CALLER, REPORT, **kw)


def test_quoted_includes_breakdown_total_eta_and_costs():
    older = {"total_cents": 1, "eta_minutes": 1}
    # record_quote nests the itemized quote under "breakdown" (SHOP_TOOLS input_schema).
    r = _build([
        {"name": "record_quote", "input": {"breakdown": older}},
        {"name": "record_quote", "input": {"breakdown": QUOTE}},
        {"name": "set_outcome", "input": {"outcome": "quoted"}},
        {"name": "end_call", "input": {"reason": "done"}},
    ])
    assert set(r) <= ALLOWED and "status" not in r
    assert r["eta_text"] == "tomorrow 8am"
    assert r["outcome"] == "quoted"
    assert r["breakdown"] == QUOTE
    assert r["total_cents"] == 45000
    assert r["eta_minutes"] == 90
    assert r["transcript"] == CALLER
    assert r["costs"] == {"llm_usd": 0.0123, "tts_chars": 456, "stt_usd": 0.0}


def test_voicemail_is_no_answer_without_breakdown():
    r = _build([{"name": "record_quote", "input": {"breakdown": QUOTE}},
                {"name": "set_outcome", "input": {"outcome": "quoted"}}],
               voicemail=True)
    assert "status" not in r
    assert r["outcome"] == "no_answer"
    assert "breakdown" not in r and "total_cents" not in r


def test_declined_has_no_breakdown():
    r = _build([{"name": "record_quote", "input": {"breakdown": QUOTE}},
                {"name": "set_outcome", "input": {"outcome": "declined"}}])
    assert "status" not in r
    assert r["outcome"] == "declined"
    assert "breakdown" not in r and "total_cents" not in r and "eta_minutes" not in r


def test_not_answered_is_no_answer():
    r = build_result([], [], REPORT, answered=False, voicemail=False)
    assert "status" not in r
    assert r["outcome"] == "no_answer"
    assert "breakdown" not in r


def test_busy_and_failed_outcomes_pass_through():
    for o in ("busy", "failed"):
        r = _build([{"name": "set_outcome", "input": {"outcome": o}}])
        assert r["outcome"] == o and "status" not in r


# record_quote is not a strict tool, so its values arrive as Claude wrote them.


def _quoted(breakdown):
    return _build([
        {"name": "record_quote", "input": {"breakdown": breakdown}},
        {"name": "set_outcome", "input": {"outcome": "quoted"}},
    ])


def test_loose_numbers_become_whole_non_negative_integers():
    r = _quoted({"total_cents": "40000", "eta_minutes": 90.0})
    assert r["total_cents"] == 40000 and r["eta_minutes"] == 90
    r = _quoted({"total_cents": "1,250,000", "eta_minutes": "soon"})
    assert r["total_cents"] == 1250000 and "eta_minutes" not in r


def test_ambiguous_or_out_of_range_numbers_fail_closed():
    # A fraction of a cent, a dollars-and-cents string or a badly grouped one is a
    # misheard amount, not something to round; past the backend's caps (and the
    # Integer columns) the whole result would be refused.
    for bad in (35000.4, "400.50", "40,00", "1e5", 100_000_001, float("inf")):
        assert "total_cents" not in _quoted({"total_cents": bad}), bad
    assert _quoted({"total_cents": 100_000_000})["total_cents"] == 100_000_000
    assert "eta_minutes" not in _quoted({"total_cents": 1, "eta_minutes": 86_401})


def test_unusable_numbers_are_dropped_not_sent():
    r = _quoted({"total_cents": -5, "eta_minutes": True})
    assert r["outcome"] == "quoted"
    assert "total_cents" not in r and "eta_minutes" not in r


def test_a_breakdown_that_is_not_an_object_is_no_quote():
    r = _quoted("about four hundred")
    assert r["outcome"] == "no_quote" and "breakdown" not in r


def test_long_texts_are_cut_to_what_the_backend_accepts():
    r = _build([
        {"name": "record_quote", "input": {"breakdown": {
            "total_cents": 100, "earliest_service": "x" * 500}}},
        {"name": "set_outcome", "input": {"outcome": "quoted", "note": "n" * 5000}},
    ])
    assert len(r["eta_text"]) == 128 and len(r["note"]) == 2000


def test_a_quote_given_after_the_outcome_replaces_its_stale_note():
    # Test call 3: the agent set the outcome, the shop kept talking (warranty, start
    # date), the quote was updated but the note still said "length not given".
    r = _build([
        {"name": "record_quote", "input": {"breakdown": {"total_cents": 200000}}},
        {"name": "set_outcome", "input": {"outcome": "quoted",
                                          "note": "Warranty length not given."}},
        {"name": "record_quote", "input": {"breakdown": {
            "total_cents": 200000, "warranty": "6 months",
            "availability_notes": "Can start today; about two days of work."}}},
    ])
    assert r["outcome"] == "quoted"
    assert r["note"] == "Can start today; about two days of work."


def test_the_outcome_note_stands_when_it_came_last():
    r = _build([
        {"name": "record_quote", "input": {"breakdown": {
            "total_cents": 100, "availability_notes": "In stock."}}},
        {"name": "set_outcome", "input": {"outcome": "quoted", "note": "All-in, 2 days."}},
    ])
    assert r["note"] == "All-in, 2 days."
