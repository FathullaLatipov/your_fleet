import json
from types import SimpleNamespace

from voice_service.qa import score_call


async def test_score_call_parses_structured_output(settings):
    settings.anthropic_api_key = "test"
    payload = {
        "politeness": 5,
        "script_adherence": 4,
        "info_collected": 3,
        "objection_handling": 4,
        "next_step": 2,
        "customer_sentiment": "neutral",
        "needs_review": False,
        "summary": "Mijoz qiziqdi",
        "issues": [],
    }
    captured = {}

    async def create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(payload))]
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    report = await score_call(settings, [("agent", "Salom"), ("caller", "Salom")], client=client)

    assert report.average == 3.6
    assert captured["output_config"]["format"]["type"] == "json_schema"
    assert "Mijoz: Salom" in captured["messages"][0]["content"]


async def test_score_call_skipped_without_key(settings):
    assert await score_call(settings, [("agent", "Salom")]) is None
