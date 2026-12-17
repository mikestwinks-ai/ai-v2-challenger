"""Position sizing from the broker's own symbol specification.

    loss_per_lot = ((stop_distance + spread_allowance) / tick_size) * tick_value_loss
                   + commission_round_trip_per_lot                     [account currency]
    volume       = risk_money / loss_per_lot, rounded DOWN onto the volume grid

ALL-IN risk: the money lost if the stop is hit must include what the broker takes on top
of the price distance - the round-trip commission (exact, per lot) and an adverse-execution
allowance of one live spread (stops fill on the far side of the book and slip in fast markets).
So "1% risk" means 1% of equity is the worst expected outcome, not 1% plus costs.

The grid is ``volume_min + k * volume_step``. Volume is never rounded up: if even
``volume_min`` would exceed the risk budget the trade is rejected, not enlarged.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
from typing import Optional

from smc.risk.models import PositionSizing, SymbolSpec


def floor_to_grid(value: float, volume_min: float, step: float) -> float:
    """Largest ``volume_min + k*step`` that is <= ``value`` (``value`` must be >= volume_min)."""
    d_val, d_min, d_step = Decimal(str(value)), Decimal(str(volume_min)), Decimal(str(step))
    k = ((d_val - d_min) / d_step).to_integral_value(rounding=ROUND_FLOOR)
    return float(d_min + k * d_step)


def loss_per_lot(sl_distance: float, spec: SymbolSpec) -> float:
    return (sl_distance / spec.tick_size) * spec.tick_value_loss


def all_in_per_lot(sl_distance: float, spec: SymbolSpec, spread: float = 0.0,
                   commission_round_trip_per_lot: float = 0.0) -> float:
    """Money lost per 1 lot if the stop is hit, costs included."""
    return loss_per_lot(sl_distance + max(0.0, spread), spec) + max(0.0, commission_round_trip_per_lot)


def compute_volume(equity: float, risk_pct: float, sl_distance: float, spec: SymbolSpec,
                   spread: float = 0.0, commission_round_trip_per_lot: float = 0.0,
                   ) -> tuple[Optional[PositionSizing], Optional[str]]:
    """Return ``(sizing, None)`` or ``(None, rejection_reason)``."""
    problems = spec.problems()
    if problems:
        return None, "; ".join(problems)
    if equity <= 0:
        return None, f"equity {equity} is not positive"
    if sl_distance <= 0:
        return None, f"stop distance {sl_distance} is not positive"

    risk_money = equity * risk_pct / 100.0
    if spread < 0 or commission_round_trip_per_lot < 0:
        return None, f"invalid cost inputs (spread {spread}, commission {commission_round_trip_per_lot})"
    per_lot = all_in_per_lot(sl_distance, spec, spread, commission_round_trip_per_lot)
    raw = risk_money / per_lot
    if raw < spec.volume_min:
        min_risk_pct = spec.volume_min * per_lot / equity * 100.0
        return None, (f"minimum lot {spec.volume_min} would risk {min_risk_pct:.2f}% of equity "
                      f"(limit {risk_pct:.2f}%) - trade rejected, not enlarged")
    volume = floor_to_grid(min(raw, spec.volume_max), spec.volume_min, spec.volume_step)
    actual = volume * per_lot
    if actual > risk_money * (1 + 1e-9):  # defensive: can only happen through a bug
        return None, f"internal sizing error: risk {actual:.2f} > budget {risk_money:.2f}"
    cost_per_lot = per_lot - loss_per_lot(sl_distance, spec)
    return PositionSizing(volume, risk_pct, risk_money, actual, sl_distance, per_lot,
                          cost_per_lot=cost_per_lot, spread=spread,
                          commission_per_lot=commission_round_trip_per_lot), None
