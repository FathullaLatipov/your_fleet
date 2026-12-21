from types import SimpleNamespace

from voice_service.brain import FALLBACK_LINE, ClaudeBrain, SentenceSplitter


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(id_, name, input_):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


class FakeStream:
    """Mimics the SDK's message stream: text deltas a few characters at a time."""

    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        for block in self.response.content:
            if block.type == "text":
                for i in range(0, len(block.text), 4):
                    yield SimpleNamespace(type="text", text=block.text[i : i + 4])
            yield SimpleNamespace(type="content_block_stop")

    async def get_final_message(self):
        return self.response


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def stream(self, **kwargs):
        # Snapshot: the brain keeps appending to the same list.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return FakeStream(self.responses.pop(0))


def fake_client(responses):
    messages = FakeMessages(responses)
    return SimpleNamespace(beta=SimpleNamespace(messages=messages)), messages


async def test_tool_only_reply_gets_a_second_round_for_speech(settings):
    client, messages = fake_client(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[tool("t1", "save_lead_info", {"field": "truck_count", "value": "12"})],
            ),
            SimpleNamespace(stop_reason="end_turn", content=[text("MC raqamingiz bormi?")]),
        ]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Assalomu alaykum")
    turn = await brain.reply("O'n ikkita mashinamiz bor")

    assert turn.text == "MC raqamingiz bormi?"
    assert [a.name for a in turn.actions] == ["save_lead_info"]
    second = messages.calls[1]
    assert second["messages"][-1]["content"][0]["tool_use_id"] == "t1"
    assert second["fallbacks"] == "default"
    assert second["output_config"] == {"effort": "low"}
    # History is append-only: the first request is a prefix of the second.
    assert second["messages"][: len(messages.calls[0]["messages"])] == messages.calls[0]["messages"]


async def test_tools_after_speech_ride_along_with_the_next_caller_turn(settings):
    client, messages = fake_client(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    text("Zo'r, yozib oldim. MC raqamingiz bormi?"),
                    tool("t1", "save_lead_info", {"field": "truck_count", "value": "12"}),
                ],
            ),
            SimpleNamespace(stop_reason="end_turn", content=[text("Rahmat.")]),
        ]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Assalomu alaykum")
    turn = await brain.reply("O'n ikkita mashinamiz bor")
    assert turn.text == "Zo'r, yozib oldim. MC raqamingiz bormi?"
    assert [a.name for a in turn.actions] == ["save_lead_info"]
    assert len(messages.calls) == 1  # no round trip while the caller waits

    await brain.reply("Bor, MC 123")
    sent = messages.calls[1]["messages"][-1]["content"]
    assert sent[0] == {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    assert sent[1] == {"type": "text", "text": "Bor, MC 123"}


async def test_end_call_marks_turn_as_ending(settings):
    client, _ = fake_client(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    text("Rahmat, xayr!"),
                    tool("t1", "end_call", {"summary": "qiziqdi"}),
                ],
            ),
        ]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Salom")
    turn = await brain.reply("Rahmat")
    assert turn.ends_call
    assert turn.text == "Rahmat, xayr!"


async def test_refusal_falls_back_to_safe_line(settings):
    client, _ = fake_client([SimpleNamespace(stop_reason="refusal", content=[])])
    brain = ClaudeBrain(settings, client=client)
    brain.start("Salom")
    turn = await brain.reply("...")
    assert turn.text == FALLBACK_LINE
    assert brain.messages[-1] == {"role": "assistant", "content": FALLBACK_LINE}


def test_key_from_settings_reaches_the_sdk(settings, monkeypatch):
    # pydantic-settings reads .env into Settings but not into os.environ, so the SDK
    # cannot find the key on its own.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings.anthropic_api_key = "sk-ant-test"
    assert ClaudeBrain(settings)._client.api_key == "sk-ant-test"


async def test_haiku_gets_no_effort_parameter(settings):
    settings.llm_model = "claude-haiku-4-5-20251001"
    client, messages = fake_client(
        [SimpleNamespace(stop_reason="end_turn", content=[text("Salom")])]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Assalomu alaykum")
    await brain.reply("Ha")
    assert "output_config" not in messages.calls[0]


async def test_sentences_are_delivered_while_streaming(settings):
    client, messages = fake_client(
        [SimpleNamespace(stop_reason="end_turn", content=[text("Zo'r, yozib oldim. Rahmat!")])]
    )
    heard = []

    async def on_sentence(sentence):
        heard.append(sentence)

    brain = ClaudeBrain(settings, client=client)
    brain.start("Salom")
    await brain.reply("12 ta", on_sentence=on_sentence)
    assert heard == ["Zo'r, yozib oldim.", "Rahmat!"]


def test_sentence_splitter_waits_for_the_end_of_a_sentence():
    splitter = SentenceSplitter()
    assert splitter.feed("Salom, Rus") == []
    assert splitter.feed("tam aka. Qanday") == ["Salom, Rustam aka."]
    assert splitter.feed(" ishlar sizda? Yax") == ["Qanday ishlar sizda?"]
    assert splitter.flush() == ["Yax"]


def test_sentence_splitter_joins_short_sentences_to_the_next():
    splitter = SentenceSplitter()
    assert splitter.feed("Rahmat. Tushunaman. Nechta mashinangiz bor? ") == [
        "Rahmat. Tushunaman. Nechta mashinangiz bor?"
    ]
    assert splitter.feed("Yaxshi. ") == []
    assert splitter.flush() == ["Yaxshi."]


async def test_speech_chunker_sends_first_sentence_then_the_rest_together():
    from voice_service.brain import SpeechChunker

    said: list[str] = []

    async def say(text: str) -> None:
        said.append(text)

    chunker = SpeechChunker(say)
    for sentence in ["Rahmat, Rustam aka.", "Tushunaman sizni.", "Nechta mashinangiz bor?"]:
        await chunker(sentence)
    assert said == ["Rahmat, Rustam aka."]
    await chunker.flush()
    assert said == ["Rahmat, Rustam aka.", "Tushunaman sizni. Nechta mashinangiz bor?"]

    said.clear()
    per_sentence = SpeechChunker(say, per_sentence=True)
    await per_sentence("Bir ikki uch.")
    await per_sentence("To'rt besh olti.")
    await per_sentence.flush()
    assert said == ["Bir ikki uch.", "To'rt besh olti."]


async def test_name_is_asked_only_once(settings):
    client, messages = fake_client(
        [
            SimpleNamespace(stop_reason="end_turn", content=[text("Ismingiz nima?")]),
            SimpleNamespace(stop_reason="end_turn", content=[text("Yuz dollar.")]),
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    text("Rahmat, Aziz aka."),
                    tool("t1", "save_lead_info", {"field": "contact_name", "value": "Aziz"}),
                ],
            ),
            SimpleNamespace(stop_reason="end_turn", content=[text("Nechta trak bor?")]),
        ]
    )
    brain = ClaudeBrain(settings, client=client)
    brain.start("Assalomu alaykum")
    await brain.reply("Ha")
    assert messages.calls[0]["messages"][-1]["content"] == "Ha"
    await brain.reply("Necha pul?")
    assert "allaqachon" in messages.calls[1]["messages"][-1]["content"]
    await brain.reply("Aziz")
    await brain.reply("Ha")
    assert "allaqachon" not in str(messages.calls[3]["messages"][-1]["content"])
