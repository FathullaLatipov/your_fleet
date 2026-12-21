"""Voice engine abstraction + a mock implementation.

`VoiceEngine.call_shop` is "dial this shop, ask for a price + ETA for this
problem, return a structured outcome". The MockEngine returns realistic quotes
with no real dialing (Phase 1). The RingCentralEngine is Phase 2 — a thin HTTP
client to the Node voice service — and raises NotImplementedError for now.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Protocol

from app.models import WorkOrderServiceType

# Per-service (min_price_cents, max_price_cents, min_eta_min, max_eta_min).
# Starting US truck-repair figures (see the design doc); the owner tunes later.
_RANGES: dict[WorkOrderServiceType, tuple[int, int, int, int]] = {
    WorkOrderServiceType.REPAIR: (30000, 150000, 120, 480),
    WorkOrderServiceType.PM: (25000, 50000, 120, 240),
    WorkOrderServiceType.INSPECTION: (7500, 15000, 60, 120),
    WorkOrderServiceType.ROADSIDE: (15000, 35000, 45, 120),
    WorkOrderServiceType.TOWING: (50000, 120000, 45, 90),
    WorkOrderServiceType.TRUCK_WASH: (5000, 20000, 30, 90),
    WorkOrderServiceType.PARKING: (2000, 8000, 15, 60),
    WorkOrderServiceType.ORDER_PARTS: (10000, 80000, 1440, 4320),
}
_DEFAULT_RANGE = (30000, 150000, 120, 480)
_NO_ANSWER_RATE = 0.20


@dataclass
class CallContext:
    service_type: WorkOrderServiceType
    description: str
    ai_analysis: dict | None
    language: str  # "uz" | "en"
    city: str | None
    state: str | None
    shop_name: str


@dataclass
class CallOutcome:
    answered: bool
    price_cents: int | None = None
    eta_minutes: int | None = None
    eta_text: str | None = None
    notes: str | None = None
    transcript: list | None = field(default=None)
    llm_usd: float = 0.0
    tts_chars: int = 0


def _eta_text(minutes: int) -> str:
    if minutes < 90:
        return f"about {minutes} min"
    hours = minutes / 60
    if minutes < 1440:
        return f"about {hours:.0f} h" if hours == int(hours) else f"about {hours:.1f} h"
    return f"about {minutes // 1440} day(s)"


class VoiceEngine(Protocol):
    def call_shop(self, phone: str, ctx: CallContext) -> CallOutcome: ...


class MockEngine:
    """Realistic, deterministic-per-(seed, phone) quotes. No real dialing."""

    def __init__(self, seed: int = 0) -> None:
        self._seed = seed

    def call_shop(self, phone: str, ctx: CallContext) -> CallOutcome:
        rng = random.Random(f"{self._seed}:{phone}")
        if rng.random() < _NO_ANSWER_RATE:
            return CallOutcome(answered=False, notes="No answer",
                               transcript=[{"speaker": "system", "text": "no answer"}])
        lo_p, hi_p, lo_e, hi_e = _RANGES.get(ctx.service_type, _DEFAULT_RANGE)
        price = rng.randrange(lo_p, hi_p + 1, 500)  # round to $5
        eta = rng.randint(lo_e, hi_e)
        return CallOutcome(
            answered=True, price_cents=price, eta_minutes=eta, eta_text=_eta_text(eta),
            notes=f"{ctx.shop_name}: ~${price / 100:,.0f}, {_eta_text(eta)}",
            transcript=[
                {"speaker": "agent", "text": f"Quote request for: {ctx.description}"},
                {"speaker": "shop", "text": f"${price / 100:,.0f}, {_eta_text(eta)}"},
            ],
        )


class RingCentralEngine:
    """Phase 2: HTTP client to the Node RingCentral voice service."""

    def call_shop(self, phone: str, ctx: CallContext) -> CallOutcome:
        raise NotImplementedError(
            "RingCentral voice engine is Phase 2 (Node Cloud Phone SDK service)."
        )


def get_engine(settings) -> VoiceEngine:
    engine = getattr(settings, "shop_call_engine", "mock")
    if engine == "ringcentral":
        return RingCentralEngine()
    return MockEngine()
