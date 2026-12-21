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
