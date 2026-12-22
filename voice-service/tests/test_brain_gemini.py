"""GeminiBrain against a fake streamGenerateContent (server-sent events)."""

import json

import httpx
import pytest

from voice_service.brain import build_brain
from voice_service.brain_gemini import GeminiBrain, gemini_tools
from voice_service.config import Settings


def sse(*chunks: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(c).encode() + b"\r\n\r\n" for c in chunks)


def text(t: str, **extra) -> dict:
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": t, **extra}]}}]}


def settings(**kw) -> Settings:
    return Settings(
        _env_file=None, llm_provider="gemini", gemini_api_key="g", anthropic_api_key=None, **kw
    )


def brain_with(responses: list[bytes], seen: list[dict]) -> GeminiBrain:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=responses.pop(0))

    client = httpx.AsyncClient(
        base_url="https://g.test/v1beta", transport=httpx.MockTransport(handler)
    )
    return GeminiBrain(settings(), client=client)


def test_provider_switch_picks_gemini_and_declares_tools():
    assert isinstance(build_brain(settings()), GeminiBrain)
    names = [d["name"] for d in gemini_tools()[0]["functionDeclarations"]]
    assert "save_lead_info" in names and "end_call" in names
    opt_out = next(
        d for d in gemini_tools()[0]["functionDeclarations"] if d["name"] == "record_opt_out"
    )
    assert "parameters" not in opt_out


async def test_streams_sentences_and_returns_tool_calls_as_actions():
    seen: list[dict] = []
    call = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "save_lead_info",
                                "args": {"field": "truck_count", "value": "15"},
                            },
                            "thoughtSignature": "sig1",
                        }
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 20},
    }
    brain = brain_with(
        [sse(text("O'n beshta trak, "), text("to'g'rimi? Rahmat."), call), sse(text("Xo'p."))],
        seen,
    )
    brain.start("Assalomu alaykum!")
    said, first = [], []

    async def on_sentence(s):
        said.append(s)

    turn = await brain.reply("Bizda o'n beshta trak bor", on_sentence, lambda: first.append(1))
    assert said and first == [1]
    assert turn.text.startswith("O'n beshta trak, to'g'rimi?")
    assert [a.name for a in turn.actions] == ["save_lead_info"]
    assert turn.usage["input_tokens"] == 1000 and turn.usage["output_tokens"] == 20
    # the signature goes back with the model's turn; the tool result rides with the next words
    model_turn = brain.contents[-1]
    assert model_turn["role"] == "model" and model_turn["parts"][-1]["thoughtSignature"] == "sig1"
    await brain.reply("Ha")
    last_user = seen[-1]["contents"][-1]
    assert last_user["parts"][0]["functionResponse"]["name"] == "save_lead_info"
    assert last_user["parts"][-1]["text"].startswith("Ha")
    assert seen[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


async def test_http_error_is_raised():
    def handler(request):
        return httpx.Response(429, text="quota")

    client = httpx.AsyncClient(
        base_url="https://g.test/v1beta", transport=httpx.MockTransport(handler)
    )
    brain = GeminiBrain(settings(), client=client)
    brain.start("Salom")
    with pytest.raises(RuntimeError, match="429"):
        await brain.reply("Ha")
