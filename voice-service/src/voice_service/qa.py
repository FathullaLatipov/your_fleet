"""Post-call quality check: Claude scores the transcript against a fixed rubric."""

import json
from dataclasses import dataclass
from typing import Any

import anthropic

from voice_service.config import Settings, effort_config
from voice_service.prompts import QA_PROMPT

SCORES = ["politeness", "script_adherence", "info_collected", "objection_handling", "next_step"]

QA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **{name: {"type": "integer", "enum": [1, 2, 3, 4, 5]} for name in SCORES},
        "customer_sentiment": {"type": "string", "enum": ["positive", "neutral", "negative"]},
        "needs_review": {"type": "boolean"},
        "summary": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": [*SCORES, "customer_sentiment", "needs_review", "summary", "issues"],
    "additionalProperties": False,
}


@dataclass
class QAReport:
    scores: dict[str, int]
    customer_sentiment: str
    needs_review: bool
    summary: str
    issues: list[str]

    @property
    def average(self) -> float:
        return sum(self.scores.values()) / len(self.scores)

    def as_note(self) -> str:
        lines = [f"AI qo'ng'iroq bahosi: {self.average:.1f}/5"]
        lines += [f"- {k}: {v}" for k, v in self.scores.items()]
        lines.append(f"Kayfiyat: {self.customer_sentiment}")
        if self.needs_review:
            lines.append("DIQQAT: menejer ko'rib chiqishi kerak.")
        lines.append(f"Xulosa: {self.summary}")
        lines += [f"Muammo: {i}" for i in self.issues]
        return "\n".join(lines)


def format_transcript(lines: list[tuple[str, str]]) -> str:
    names = {"agent": "AI", "caller": "Mijoz"}
    return "\n".join(f"{names.get(who, who)}: {text}" for who, text in lines)


async def score_call(
    settings: Settings,
    transcript: list[tuple[str, str]],
    client: anthropic.AsyncAnthropic | None = None,
) -> QAReport | None:
    """Returns None when there is no Anthropic key, nothing to score, or a refusal."""
    if not settings.llm_enabled or not transcript:
        return None
    client = client or anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    prompt = QA_PROMPT.format(
        company=settings.company_name, transcript=format_transcript(transcript)
    )
    response = await client.beta.messages.create(
        model=settings.qa_model,
        max_tokens=16000,
        messages=[{"role": "user", "content": prompt}],
        output_config={
            **effort_config(settings.qa_model, settings.qa_effort),
            "format": {"type": "json_schema", "schema": QA_SCHEMA},
        },
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        return None
    text = next(b.text for b in response.content if b.type == "text")
    data = json.loads(text)
    return QAReport(
        scores={k: data[k] for k in SCORES},
        customer_sentiment=data["customer_sentiment"],
        needs_review=data["needs_review"],
        summary=data["summary"],
        issues=data["issues"],
    )
