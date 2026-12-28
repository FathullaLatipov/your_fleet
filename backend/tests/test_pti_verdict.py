"""Pure PTI verdict core: pass/fail rules and the chat status block."""
import pytest

from app.services.pti import Verdict, pti_verdict, verdict_body

ADVISORY = "Advisory AI review — not an official DOT inspection."
UNAVAILABLE = "(AI check unavailable — reviewed from the driver's checklist only.)"


_CLEAN = object()  # default: the AI confirmed the part and saw nothing wrong


def _item(label, status="ok", note="", photos=("p1.jpg",), ai=_CLEAN):
    item = {
        "key": label.lower().replace(" ", "_"),
        "label": label,
        "status": status,
        "note": note,
        "photos": list(photos),
    }
    if ai is not None:
        item["ai"] = _ai() if ai is _CLEAN else ai
    return item


def _ai(defect=False, severity=None, description="", matches=True):
    return {
        "defect": defect,
        "severity": severity,
        "description": description,
        "seen": "",
        "matches": matches,
    }


def test_pass_when_all_ok_and_captured():
    photo = pti_verdict([_item("Tires"), _item("Lights")], "photo", ai_ran=True)
    video = pti_verdict(
        [_item("Tires", photos=(), ai=_ai()), _item("Lights", photos=(), ai=_ai())],
        "video",
        ai_ran=True,
    )
    for v in (photo, video):
        assert v.result == "pass"
        assert v.defect_count == 0
        assert v.failing == []
        assert v.uncaptured == []
        assert v.ai_ran is True


def test_driver_defect_fails():
    items = [_item("Tires", status="defect", note="flat left rear"), _item("Lights")]
    v = pti_verdict(items, "photo", ai_ran=True)
    assert v.result == "fail"
    assert v.failing == [{"label": "Tires", "reason": "flat left rear", "severity": "major"}]
    assert v.defect_count == 1


def test_gemini_defect_overrides_driver_ok():
    items = [_item("Tires", ai=_ai(defect=True, severity="minor", description="worn tread"))]
    v = pti_verdict(items, "photo", ai_ran=True)
    assert v.result == "fail"
    assert v.failing == [{"label": "Tires", "reason": "worn tread", "severity": "minor"}]


def test_video_uncaptured_is_reshoot():
    items = [
        _item("Tires", photos=(), ai=_ai(matches=False)),
        _item("Lights", photos=(), ai=_ai()),
    ]
    v = pti_verdict(items, "video", ai_ran=True)
    assert v.result == "fail"
    assert v.uncaptured == ["Tires"]
    assert v.failing == []


def test_photo_skipped_or_no_photo_is_uncaptured():
    items = [
        _item("Tires", status="skipped"),
        _item("Lights", photos=()),
        _item("Brakes"),
    ]
    v = pti_verdict(items, "photo", ai_ran=True)
    assert v.result == "fail"
    assert v.uncaptured == ["Tires", "Lights"]
    assert v.failing == []


def test_ai_not_run_video_not_marked_uncaptured():
    items = [_item("Tires", photos=(), ai=None), _item("Lights", photos=(), ai=None)]
    v = pti_verdict(items, "video", ai_ran=False)
    assert v.result == "pass"
    assert v.uncaptured == []
    assert v.ai_ran is False


def test_defect_count_and_result_consistent():
    items = [
        _item("Tires", status="defect", note="flat"),
        _item("Lights", status="skipped"),
        _item("Brakes"),
    ]
    v = pti_verdict(items, "photo", ai_ran=True)
    assert v.defect_count == 2
    assert v.result == "fail"


def test_verdict_body_fail_lists_each_part_html_escaped():
    items = [
        _item("Tires & Wheels", status="defect", note="tread <2mm & cracked"),
        _item("Lights", ai=_ai(defect=True, severity="minor", description="lens chipped")),
        _item("Brakes", status="skipped"),
    ]
    body = verdict_body(pti_verdict(items, "photo", ai_ran=True))
    assert body.startswith("❌ This inspection won't pass PTI (not DOT-compliant).")
    assert "Issues found:" in body
    assert "• Tires &amp; Wheels — tread &lt;2mm &amp; cracked (major)" in body
    assert "• Lights — lens chipped (minor)" in body
    assert "Also couldn't verify:\n• Brakes" in body
    assert "<2mm" not in body
    assert UNAVAILABLE not in body


def test_verdict_body_reshoot_and_pass_and_unavailable():
    reshoot = verdict_body(
        pti_verdict(
            [_item("Tires", status="skipped"), _item("Lights <rear>", photos=())],
            "photo",
            ai_ran=True,
        )
    )
    assert reshoot == (
        "⚠️ Couldn't verify these parts — please redo the inspection and capture:\n"
        "• Tires\n"
        "• Lights &lt;rear&gt;"
    )

    passed = verdict_body(pti_verdict([_item("Tires")], "photo", ai_ran=True))
    assert passed == f"✅ Passed the AI pre-trip check.\n<i>{ADVISORY}</i>"

    no_ai = verdict_body(Verdict("pass", [], [], 0, ai_ran=False))
    assert no_ai == (
        "✅ Inspection submitted — no issues on the driver's checklist.\n"
        f"{UNAVAILABLE}"
    )
    assert "Passed the AI pre-trip check" not in no_ai
    assert ADVISORY not in no_ai


REQUIRED = [{"key": "tires", "label": "Tires"}, {"key": "lights", "label": "Lights"}]


@pytest.mark.parametrize("mode", ["photo", "video"])
@pytest.mark.parametrize(
    "ai",
    [None, {"defect": False}, _ai(matches=False), _ai(matches=None)],
    ids=["no-read", "no-matches-field", "matches-false", "matches-none"],
)
def test_part_the_ai_did_not_confirm_is_uncaptured(mode, ai):
    v = pti_verdict([_item("Tires", ai=ai)], mode, ai_ran=True)
    assert v.result == "fail"
    assert v.uncaptured == ["Tires"]
    assert v.defect_count == 1


def test_video_skipped_is_uncaptured():
    for ai_ran in (True, False):
        v = pti_verdict([_item("Tires", status="skipped")], "video", ai_ran=ai_ran)
        assert v.result == "fail"
        assert v.uncaptured == ["Tires"]


def test_required_part_absent_from_items_is_uncaptured():
    v = pti_verdict([_item("Tires")], "photo", ai_ran=True, required_items=REQUIRED)
    assert v.result == "fail"
    assert v.uncaptured == ["Lights"]
    assert v.defect_count == 1


def test_required_parts_all_present_pass_and_are_not_double_counted():
    ok = [_item("Tires"), _item("Lights")]
    assert pti_verdict(ok, "photo", True, required_items=REQUIRED).result == "pass"

    bad = [_item("Tires", status="defect"), _item("Lights", status="skipped")]
    v = pti_verdict(bad, "photo", True, required_items=REQUIRED)
    assert v.uncaptured == ["Lights"]
    assert v.defect_count == 2


def test_empty_inspection_never_passes():
    for ai_ran in (True, False):
        v = pti_verdict([], "video", ai_ran=ai_ran)
        assert v.result == "fail"
        assert v.uncaptured == ["All inspection parts"]
        assert v.defect_count == 1

        listed = pti_verdict([], "photo", ai_ran=ai_ran, required_items=REQUIRED)
        assert listed.result == "fail"
        assert listed.uncaptured == ["Tires", "Lights"]
        assert listed.defect_count == 2


def test_unknown_mode_raises():
    with pytest.raises(ValueError):
        pti_verdict([_item("Tires")], "audio", ai_ran=True)
