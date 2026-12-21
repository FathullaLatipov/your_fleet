"""Rank work-order quotes by a balanced price + ETA + distance score.

Lower is better on every axis, so the lowest combined score ranks first. A
quote missing a field (no price quoted, no ETA) is penalised so fully-specified
quotes always rank above it, but it is still returned and shown. The function
mutates each item's `.rank` (1 = best) and returns them sorted, capped at `top`.
"""
from __future__ import annotations

_MISSING_PENALTY = 10.0  # per missing field: pushes incomplete quotes to the back


def _norm(value, lo, hi):
    if value is None:
        return None
    if hi == lo:
        return 0.0
    return (value - lo) / (hi - lo)


def _bounds(items, attr):
    vals = [getattr(i, attr) for i in items if getattr(i, attr) is not None]
    return (min(vals), max(vals)) if vals else (0.0, 0.0)


def rank_quotes(items, *, w_price=0.45, w_eta=0.35, w_dist=0.20, top=5):
    if not items:
        return []
    p_lo, p_hi = _bounds(items, "price_cents")
    e_lo, e_hi = _bounds(items, "eta_minutes")
    d_lo, d_hi = _bounds(items, "distance_mi")

    def score(i):
        s = 0.0
        for attr, w, lo, hi in (("price_cents", w_price, p_lo, p_hi),
                                ("eta_minutes", w_eta, e_lo, e_hi),
                                ("distance_mi", w_dist, d_lo, d_hi)):
            n = _norm(getattr(i, attr), lo, hi)
            s += w * (n if n is not None else 1.0 + _MISSING_PENALTY)
        return s

    ordered = sorted(items, key=score)
    for idx, it in enumerate(ordered, start=1):
        it.rank = idx
    return ordered[:top]
