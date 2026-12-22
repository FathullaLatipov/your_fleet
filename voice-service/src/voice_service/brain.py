"""The conversation: the model decides what to say and which CRM actions to take.

LLM_PROVIDER picks the model family: claude (ClaudeBrain, here) or gemini
(GeminiBrain, brain_gemini.py). Both take the same prompt and tools and return the
same `Turn`, so the phone call and the lab don't care which one runs.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic

from voice_service.config import Settings, effort_config
from voice_service.prompts import polish, system_prompt

LEAD_FIELDS = [
    "contact_name",
    "company_name",
    "truck_count",
    "mc_or_dot",
    "current_provider",
    "pain_points",
    "best_call_time",
]

# Appended to the caller's words once the agent has asked for their name.
NAME_ALREADY_ASKED = "\n\n(Eslatma: ismini allaqachon so'ragansan. Qayta so'rama, ismsiz davom et.)"
NAME_KNOWN = (
    "\n\n(Eslatma: mijozning ismi {name}. Ismini qayta so'rama, shu ism bilan murojaat qil.)"
)
_NAME_QUESTION = re.compile(r"ismingiz|your name|как вас зовут|ваше имя", re.IGNORECASE)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "save_lead_info",
        "description": "Save one fact the caller just told you about their company.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "field": {"type": "string", "enum": LEAD_FIELDS},
                "value": {"type": "string"},
            },
            "required": ["field", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_lead_temperature",
        "description": "Mark how interested the lead is after what they said.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "temperature": {"type": "string", "enum": ["cold", "warm", "hot"]},
                "reason": {"type": "string"},
            },
            "required": ["temperature", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "schedule_callback",
        "description": "Record a time the caller agreed to for a call from a human manager.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "when": {"type": "string", "description": "As the caller said it."},
                "note": {"type": "string"},
                "date": {
                    "type": "string",
                    "description": "The day in the caller's local time, YYYY-MM-DD; '' if none.",
                },
                "time": {
                    "type": "string",
                    "description": "The time in the caller's local time, HH:MM (24h); '' if none.",
                },
            },
            "required": ["when", "note", "date", "time"],
            "additionalProperties": False,
        },
    },
    {
        "name": "transfer_to_human",
        "description": (
            "The caller wants a human, or the question needs one. This only records it: "
            "there is no live transfer, a manager calls them back. The call goes on."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_opt_out",
        "description": "The caller asked not to be called again.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "end_call",
        "description": (
            "Hang up after you have said goodbye, and only once the caller has said "
            "goodbye or has no more questions. Never right after they agree to something."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        },
    },
]

FALLBACK_LINE = "Kechirasiz, sizni yaxshi eshitmadim. Qaytarib ayta olasizmi?"


@dataclass
class Action:
    name: str
    input: dict[str, Any]


USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# USD per 1M tokens (platform.claude.com/docs/en/about-claude/pricing, 2026-10):
# base input, 5-minute cache write, cache read, output.
PRICES = {
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    # ai.google.dev/gemini-api/docs/pricing (2026-10; 3.6/3.8 double on 2027-01-01).
    # Gemini has no cache-write charge: input price in that slot.
    "gemini-3.8-flash": (0.75, 0.75, 0.075, 3.75),
    "gemini-3.6-flash": (0.75, 0.75, 0.075, 3.75),
    "gemini-3.5-flash-lite": (0.30, 0.30, 0.03, 2.50),
    "gemini-2.5-flash": (0.30, 0.30, 0.03, 2.50),
}


def add_usage(total: dict[str, int], usage) -> None:
    for name in USAGE_FIELDS:
        total[name] = total.get(name, 0) + (getattr(usage, name, None) or 0)


def usage_cost_usd(model: str, usage: dict[str, int]) -> float | None:
    price = PRICES.get(model)
    if price is None or not usage:
        return None
    base, write, read, out = price
    return (
        usage.get("input_tokens", 0) * base
        + usage.get("cache_creation_input_tokens", 0) * write
        + usage.get("cache_read_input_tokens", 0) * read
        + usage.get("output_tokens", 0) * out
    ) / 1_000_000


@dataclass
class Turn:
    text: str
    actions: list[Action] = field(default_factory=list)
    # Token counts summed over the turn's API calls (input, output, cache read/write).
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def ends_call(self) -> bool:
        return any(a.name in ("end_call", "record_opt_out") for a in self.actions)

    @property
    def wants_human(self) -> bool:
        return any(a.name == "transfer_to_human" for a in self.actions)


# Receives each sentence as soon as it is complete, so speech can start before the
# whole reply (and its CRM tool calls) are done.
OnSentence = Callable[[str], Awaitable[None]]
# Called once, when the first piece of reply text arrives (for latency measurement).
OnFirstText = Callable[[], None]

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


class SentenceSplitter:
    """Turns streamed text deltas into whole sentences.

    A sentence under MIN_WORDS words ("Rahmat.", "Tushunaman.") is held and
    spoken together with the next one: TTS pads and stretches one-word inputs,
    which sounds like a stutter on the line.
    """

    MIN_WORDS = 3

    def __init__(self) -> None:
        self._buffer = ""
        self._held = ""

    def feed(self, delta: str) -> list[str]:
        self._buffer += delta
        *done, self._buffer = _SENTENCE_END.split(self._buffer)
        out = []
        for sentence in (s.strip() for s in done):
            if not sentence:
                continue
            sentence = f"{self._held} {sentence}".strip()
            if len(sentence.split()) < self.MIN_WORDS:
                self._held = sentence
            else:
                self._held = ""
                out.append(sentence)
        return out

    def flush(self) -> list[str]:
        rest = f"{self._held} {self._buffer.strip()}".strip()
        self._buffer = self._held = ""
        return [rest] if rest else []


class SpeechChunker:
    """Groups a turn's sentences into as few TTS requests as latency allows.

    The first sentence goes out at once, so the caller hears an answer quickly;
    the rest are joined and sent as one request when the turn ends. Some
    VoiceLab voices (Shohruxmirzo) add a short "a"-like sound at the start and
    end of every request, so each extra request is an extra noise on the line.
    With `per_sentence`, every sentence is its own request (the old behaviour).
    """

    def __init__(self, say: OnSentence, per_sentence: bool = False) -> None:
        self._say = say
        self._per_sentence = per_sentence
        self._sent_first = False
        self._rest: list[str] = []

    async def __call__(self, sentence: str) -> None:
        if self._per_sentence or not self._sent_first:
            self._sent_first = True
            await self._say(sentence)
        else:
            self._rest.append(sentence)

    async def flush(self) -> None:
        if self._rest:
            rest, self._rest = " ".join(self._rest), []
            await self._say(rest)


class Brain(Protocol):
    def start(self, opening_line: str) -> None: ...

    async def reply(
        self,
        caller_text: str,
        on_sentence: OnSentence | None = None,
        on_first_text: OnFirstText | None = None,
    ) -> Turn:
        """With `on_sentence`, every spoken sentence is delivered through it as well."""
        ...


class NameMemory:
    """The prompt alone didn't stop models asking the name again and again, so the
    code remembers it was asked (or given) and says so in the next turns."""

    def __init__(self) -> None:
        self.reset_names()

    def reset_names(self) -> None:
        self._name_asked = self._name_known = False
        self._name: str | None = None

    def annotate(self, caller_text: str) -> str:
        if self._name_known:
            return caller_text + NAME_KNOWN.format(name=self._name or "ma'lum")
        if self._name_asked:
            return caller_text + NAME_ALREADY_ASKED
        return caller_text

    def remember(self, spoken: str, actions: list[Action]) -> None:
        if _NAME_QUESTION.search(spoken):
            self._name_asked = True
        for a in actions:
            if a.name == "save_lead_info" and a.input.get("field") == "contact_name":
                self._name_known, self._name = True, str(a.input.get("value") or "") or None


class ClaudeBrain(NameMemory):
    """Multi-turn conversation with tool use. The history is append-only, which
    keeps the prompt cache warm and the model's thinking blocks valid."""

    MAX_TOOL_ROUNDS = 4

    def __init__(
        self,
        settings: Settings,
        client: anthropic.AsyncAnthropic | None = None,
        memory: str | None = None,
        today: str | None = None,
        *,
        tools: list[dict[str, Any]] | None = None,
        system: str | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._client = client or anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        self._tools = tools or TOOLS
        self._system = system or system_prompt(
            settings.company_name, settings.language, memory, today
        )
        self.messages: list[dict[str, Any]] = []
        # Results for tool calls that came after the spoken text. They ride along with
        # the caller's next words instead of costing a round trip while the caller waits.
        self._pending_results: list[dict[str, Any]] = []

    def start(self, opening_line: str) -> None:
        # The opening line is spoken before the caller says anything, so the
        # conversation starts with a placeholder user turn that the model sees.
        self._pending_results = []
        self.reset_names()
        self.messages = [
            {"role": "user", "content": "(Qo'ng'iroq ulandi.)"},
            {"role": "assistant", "content": opening_line},
        ]

    async def reply(
        self,
        caller_text: str,
        on_sentence: OnSentence | None = None,
        on_first_text: OnFirstText | None = None,
    ) -> Turn:
        caller_text = self.annotate(caller_text)
        if self._pending_results:
            content: Any = [*self._pending_results, {"type": "text", "text": caller_text}]
            self._pending_results = []
        else:
            content = caller_text
        self.messages.append({"role": "user", "content": content})
        spoken: list[str] = []
        actions: list[Action] = []

        async def say(sentences: list[str]) -> None:
            for sentence in map(polish, sentences):
                spoken.append(sentence)
                if on_sentence:
                    await on_sentence(sentence)

        effort = effort_config(self._settings.llm_model, self._settings.llm_effort)
        usage: dict[str, int] = {}
        for _ in range(self.MAX_TOOL_ROUNDS):
            splitter = SentenceSplitter()
            async with self._client.beta.messages.stream(
                model=self._settings.llm_model,
                max_tokens=4000,
                system=self._system,
                tools=self._tools,
                messages=self.messages,
                **({"output_config": effort} if effort else {}),
                **(
                    {"thinking": {"type": "between_tools"}}
                    if self._settings.llm_thinking == "off"
                    else {}
                ),
                cache_control={"type": "ephemeral"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            ) as stream:
                async for event in stream:
                    if event.type == "text":
                        if on_first_text and event.text:
                            on_first_text()
                            on_first_text = None
                        await say(splitter.feed(event.text))
                    elif event.type == "content_block_stop":
                        # Text blocks around a tool call are separate sentences.
                        await say(splitter.flush())
                response = await stream.get_final_message()
            add_usage(usage, getattr(response, "usage", None))
            await say(splitter.flush())
            if response.stop_reason == "refusal":
                # Keep the history valid for the next turn, then recover in speech.
                self.messages.append({"role": "assistant", "content": FALLBACK_LINE})
                await say([FALLBACK_LINE])
                return Turn(" ".join(spoken), actions, usage)
            self.messages.append({"role": "assistant", "content": response.content})
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not tool_uses:
                break
            # The CRM actions are applied after the call, so every tool result is "ok"
            # and nothing the caller hears waits on them.
            results = []
            for block in tool_uses:
                actions.append(Action(block.name, dict(block.input)))
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": "ok"})
            if any(b.type == "text" and b.text.strip() for b in response.content):
                # The caller has already heard the answer; don't make them wait for more.
                self._pending_results = results
                break
            self.messages.append({"role": "user", "content": results})
        if not spoken:
            await say([FALLBACK_LINE])
        text = " ".join(spoken)
        self.remember(text, actions)
        return Turn(text, actions, usage)


class ScriptedBrain:
    """Runs the pipeline without an Anthropic key: asks fixed questions, then ends."""

    QUESTIONS = [
        "Kompaniyangiz nomi nima?",
        "Nechta yuk mashinangiz bor?",
        "Menejerimiz sizga qachon qo'ng'iroq qilsa qulay?",
    ]

    def __init__(self) -> None:
        self._step = 0

    def start(self, opening_line: str) -> None:
        self._step = 0

    async def reply(
        self,
        caller_text: str,
        on_sentence: OnSentence | None = None,
        on_first_text: OnFirstText | None = None,
    ) -> Turn:
        if on_first_text:
            on_first_text()
        if self._step < len(self.QUESTIONS):
            turn = Turn(self.QUESTIONS[self._step])
            self._step += 1
        else:
            turn = Turn(
                "Rahmat, menejerimiz siz bilan bog'lanadi. Xayr!",
                [Action("end_call", {"summary": "scripted demo"})],
            )
        if on_sentence:
            await on_sentence(turn.text)
        return turn


def build_brain(
    settings: Settings,
    *,
    tools: list[dict[str, Any]] | None = None,
    system: str | None = None,
    memory: str | None = None,
    today: str | None = None,
) -> Brain:
    """`memory`: what is already known about this lead, for the system prompt. `today`:
    the caller's local date and time, so "ertaga soat ikkida" becomes a real date."""
    if not settings.llm_enabled:
        return ScriptedBrain()
    if settings.llm_provider == "gemini":
        from voice_service.brain_gemini import GeminiBrain

        return GeminiBrain(settings, memory=memory, today=today)
    return ClaudeBrain(settings, memory=memory, today=today, tools=tools, system=system)
