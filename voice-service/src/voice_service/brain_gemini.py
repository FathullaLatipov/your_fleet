"""The same conversation as ClaudeBrain, on Gemini (LLM_PROVIDER=gemini).

Gemini's REST API, streamed as server-sent events: text parts are spoken as they
arrive, function calls become the same CRM `Action`s Claude's tool calls do. Gemini 3
attaches `thoughtSignature`s to its parts and wants them back in the history, so the
model's parts are kept as received. Tool results follow the Claude rule: when the caller
has already heard the answer, they ride along with the caller's next words.
"""

import json
from typing import Any

import httpx

from voice_service.brain import (
    FALLBACK_LINE,
    TOOLS,
    Action,
    NameMemory,
    OnFirstText,
    OnSentence,
    SentenceSplitter,
    Turn,
)
from voice_service.config import Settings
from voice_service.prompts import polish, system_prompt


def gemini_tools() -> list[dict[str, Any]]:
    """TOOLS as Gemini function declarations (OpenAPI subset: no strict/additional*)."""
    declarations = []
    for tool in TOOLS:
        schema = tool["input_schema"]
        decl: dict[str, Any] = {"name": tool["name"], "description": tool["description"]}
        if schema.get("properties"):
            decl["parameters"] = {
                "type": "object",
                "properties": schema["properties"],
                "required": schema.get("required", []),
            }
        declarations.append(decl)
    return [{"functionDeclarations": declarations}]


class GeminiError(RuntimeError):
    pass


class GeminiBrain(NameMemory):
    MAX_TOOL_ROUNDS = 4

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        memory: str | None = None,
        today: str | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._model = settings.gemini_llm_model
        self._client = client or httpx.AsyncClient(
            base_url=f"{settings.gemini_api_url}/v1beta",
            headers={"x-goog-api-key": settings.gemini_api_key or ""},
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
        self._system = system_prompt(settings.company_name, settings.language, memory, today)
        self.contents: list[dict[str, Any]] = []
        self._pending_results: list[dict[str, Any]] = []

    def start(self, opening_line: str) -> None:
        self.reset_names()
        self._pending_results = []
        self.contents = [
            {"role": "user", "parts": [{"text": "(Qo'ng'iroq ulandi.)"}]},
            {"role": "model", "parts": [{"text": opening_line}]},
        ]

    def _body(self) -> dict[str, Any]:
        config: dict[str, Any] = {"maxOutputTokens": 1024}
        if self._settings.gemini_llm_thinking:
            config["thinkingConfig"] = self._settings.gemini_llm_thinking
        return {
            "systemInstruction": {"parts": [{"text": self._system}]},
            "contents": self.contents,
            "tools": gemini_tools(),
            "generationConfig": config,
        }

    async def _stream(self, on_text) -> tuple[list[dict], dict, str]:
        """One request: the model's parts (as received), usage and finish reason."""
        parts: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        finish = ""
        async with self._client.stream(
            "POST",
            f"/models/{self._model}:streamGenerateContent",
            params={"alt": "sse"},
            json=self._body(),
        ) as resp:
            if resp.is_error:
                body = (await resp.aread()).decode(errors="replace")
                raise GeminiError(f"Gemini HTTP {resp.status_code}: {body[:300]}")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                chunk = json.loads(line[5:])
                usage = chunk.get("usageMetadata") or usage
                for cand in chunk.get("candidates", [])[:1]:
                    finish = cand.get("finishReason") or finish
                    for part in (cand.get("content") or {}).get("parts", []):
                        if part.get("thought"):
                            continue
                        if "text" in part and part["text"]:
                            await on_text(part["text"])
                            last = parts[-1] if parts else None
                            if (
                                last is not None
                                and "text" in last
                                and "thoughtSignature" not in last
                                and "thoughtSignature" not in part
                            ):
                                last["text"] += part["text"]
                                continue
                        parts.append(dict(part))
        return parts, usage, finish

    async def reply(
        self,
        caller_text: str,
        on_sentence: OnSentence | None = None,
        on_first_text: OnFirstText | None = None,
    ) -> Turn:
        caller_text = self.annotate(caller_text)
        user_parts: list[dict[str, Any]] = [*self._pending_results, {"text": caller_text}]
        self._pending_results = []
        self.contents.append({"role": "user", "parts": user_parts})
        spoken: list[str] = []
        actions: list[Action] = []
        usage: dict[str, int] = {}
        first = [on_first_text]

        async def say(sentences: list[str]) -> None:
            for sentence in map(polish, sentences):
                spoken.append(sentence)
                if on_sentence:
                    await on_sentence(sentence)

        for _ in range(self.MAX_TOOL_ROUNDS):
            splitter = SentenceSplitter()

            async def on_text(text: str, splitter=splitter) -> None:
                if first[0]:
                    first[0]()
                    first[0] = None
                await say(splitter.feed(text))

            parts, meta, finish = await self._stream(on_text)
            await say(splitter.flush())
            usage["input_tokens"] = usage.get("input_tokens", 0) + int(
                meta.get("promptTokenCount", 0)
            )
            usage["output_tokens"] = usage.get("output_tokens", 0) + int(
                meta.get("candidatesTokenCount", 0)
            )
            usage["cache_read_input_tokens"] = usage.get("cache_read_input_tokens", 0) + int(
                meta.get("cachedContentTokenCount", 0)
            )
            if not parts:  # blocked or empty: keep the history valid, recover in speech
                self.contents.append({"role": "model", "parts": [{"text": FALLBACK_LINE}]})
                if not spoken:
                    await say([FALLBACK_LINE])
                return Turn(" ".join(spoken), actions, usage)
            self.contents.append({"role": "model", "parts": parts})
            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not calls:
                break
            results = []
            for call in calls:
                actions.append(Action(call.get("name", ""), dict(call.get("args") or {})))
                results.append(
                    {
                        "functionResponse": {
                            "name": call.get("name", ""),
                            **({"id": call["id"]} if call.get("id") else {}),
                            "response": {"result": "ok"},
                        }
                    }
                )
            if any(p.get("text", "").strip() for p in parts):
                self._pending_results = results  # already answered; don't make them wait
                break
            self.contents.append({"role": "user", "parts": results})
        if not spoken:
            await say([FALLBACK_LINE])
        text = " ".join(spoken)
        self.remember(text, actions)
        return Turn(text, actions, usage)
