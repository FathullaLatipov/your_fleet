"""Conversation profile for calling a truck-repair shop and collecting an itemized quote."""

from collections.abc import Sequence
from typing import Any

from voice_service.brain import ClaudeBrain, build_brain
from voice_service.config import Settings

OUTCOMES = ["quoted", "no_quote", "declined", "callback_requested", "wrong_number"]

_PART = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "qty": {"type": "integer"},
        "unit_price_cents": {"type": "integer"},
        "in_stock": {"type": "boolean"},
        "delivery_cost_cents": {"type": "integer"},
        "delivery_eta": {"type": "string"},
    },
    "required": ["name"],
    "additionalProperties": False,
}

BREAKDOWN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Itemized quote. All money is integer US cents.",
    "properties": {
        "parts": {"type": "array", "items": _PART},
        "labor_cents": {"type": "integer"},
        "labor_hours": {"type": "number"},
        "diagnostic_fee_cents": {"type": "integer"},
        "shipping_cents": {"type": "integer"},
        "tax_cents": {"type": "integer"},
        "subtotal_cents": {"type": "integer"},
        "total_cents": {"type": "integer", "description": "All-in total in cents."},
        "eta_minutes": {"type": "integer", "description": "Minutes until the work is done."},
        "earliest_service": {"type": "string"},
        "warranty": {"type": "string"},
        "availability_notes": {"type": "string"},
        "currency": {"type": "string", "description": "ISO code, normally USD."},
    },
    "required": ["total_cents"],
    "additionalProperties": False,
}

SHOP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "record_quote",
        "description": (
            "Record the shop's itemized quote. Call it as soon as you learn anything; "
            "each call replaces the previous one, so always send the full latest state."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"breakdown": BREAKDOWN_SCHEMA},
            "required": ["breakdown"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_outcome",
        "description": "Record how the call ended, right before end_call.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": OUTCOMES},
                "note": {"type": "string"},
            },
            "required": ["outcome"],
            "additionalProperties": False,
        },
    },
    {
        "name": "end_call",
        "description": "Hang up. Say a brief goodbye first.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
]


def opening_line(carrier_name: str) -> str:
    return (
        f"Hi, this is an automated assistant calling for {carrier_name} about a truck "
        "repair quote. This call is recorded. Do you have a minute to give me a price "
        "and timeline?"
    )


def shop_system_prompt(
    carrier_name: str,
    service_type: str,
    description: str,
    ai_analysis: str,
    questions: Sequence[str] | None = None,
) -> str:
    extra = ""
    if questions:
        extra = "\nAlso ask:\n" + "\n".join(f"- {q}" for q in questions)
    return f"""You are an automated phone assistant calling a truck-repair shop on behalf of \
{carrier_name}, a trucking carrier on YourFleet. You are collecting a quote. Speak English, \
be concise, professional and businesslike: one or two short sentences per turn, one question \
at a time. You already said you are an automated assistant and that the call is recorded.

The job:
- Service: {service_type}
- Driver's description: {description}
- Preliminary analysis: {ai_analysis}{extra}

Collect an itemized quote: each part with price and whether it is in stock, delivery cost and \
ETA for parts not in stock, labor (cost and hours), diagnostic fee, tax, the total, the \
earliest service time, and the warranty. Turn every amount into integer cents.

Tools:
- Call record_quote as information arrives, with everything known so far (the last call wins). \
total_cents is required; if the shop gives only a total, send that.
- When done, call set_outcome (quoted, no_quote, declined, callback_requested or wrong_number), \
then end_call.

Rules:
- If the shop refuses, is unwilling to be recorded, or is not interested, thank them politely, \
call set_outcome with "declined", then end_call.
- If it is a voicemail, an IVR menu or a wrong number, never read the script. Call set_outcome \
(wrong_number if applicable, otherwise no_quote) and end_call.
- Do not commit the carrier to any work or payment; you only gather the quote.
- Never invent prices; record only what the shop says."""


def build_shop_brain(
    settings: Settings, context: dict[str, Any], *, today: str | None = None
) -> ClaudeBrain:
    system = shop_system_prompt(
        context["carrier_name"],
        context["service_type"],
        context["description"],
        context["ai_analysis"],
        context.get("questions"),
    )
    return build_brain(settings, tools=SHOP_TOOLS, system=system, today=today)  # type: ignore[return-value]
