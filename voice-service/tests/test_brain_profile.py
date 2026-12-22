from types import SimpleNamespace

from voice_service.brain import TOOLS, ClaudeBrain
from tests.test_brain import fake_client, text, tool

CUSTOM_TOOLS = [
    {
        "name": "record_quote",
        "description": "Record the shop's price quote.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"price_usd": {"type": "number"}},
            "required": ["price_usd"],
            "additionalProperties": False,
        },
    }
]
CUSTOM_SYSTEM = "You are a polite caller asking a repair shop for a quote."


async def test_injected_tools_and_system_reach_the_stream(settings):
    client, messages = fake_client(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    text("Thanks, noted."),
                    tool("t1", "record_quote", {"price_usd": 450}),
                ],
            ),
        ]
    )
    brain = ClaudeBrain(settings, client=client, tools=CUSTOM_TOOLS, system=CUSTOM_SYSTEM)
    brain.start("Hello")
    turn = await brain.reply("It is four fifty")

    assert turn.actions[0].name == "record_quote"
    assert messages.calls[0]["tools"] is CUSTOM_TOOLS
    assert messages.calls[0]["system"] == CUSTOM_SYSTEM


async def test_defaults_are_unchanged_without_a_profile(settings):
    client, messages = fake_client(
        [SimpleNamespace(stop_reason="end_turn", content=[text("Hi.")])]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Hello")
    await brain.reply("Hey")

    assert messages.calls[0]["tools"] is TOOLS
    assert "record_quote" not in str(messages.calls[0]["system"])
