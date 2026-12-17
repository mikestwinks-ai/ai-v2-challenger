"""Trading-cost model used for ALL-IN sizing (commission + open-risk accounting).

Commission: MT5 does not expose it in ``symbol_info``, so it is configured per symbol
(``SymbolConfig.commission_per_lot_round_trip``) AND learned from the bot's own entry deals
(commission per lot x 2). The larger value wins - an under-estimate would quietly push real
risk above the hard cap, an over-estimate only makes the trade a little smaller.
"""

from __future__ import annotations

from typing import Callable, Iterable, Optional

import pandas as pd

from smc.risk.models import DealInfo, PositionInfo, SymbolSpec, TickState


class CommissionModel:
    LOOKBACK = pd.Timedelta(days=30)
    REFRESH = pd.Timedelta(hours=1)

    def __init__(self, configured: Callable[[str], float]) -> None:
        self._configured = configured  # broker symbol -> configured round-trip per lot
        self._learned: dict[str, float] = {}
        self._last_learn: Optional[pd.Timestamp] = None

    def learn(self, deals: Iterable[DealInfo]) -> None:
        per_symbol: dict[str, float] = {}
        for d in deals:
            if not d.is_trade or not d.is_entry or d.volume <= 0:
                continue
            rt = abs(d.commission) / d.volume * 2.0  # entry side x 2 = round trip
            per_symbol[d.symbol] = max(per_symbol.get(d.symbol, 0.0), rt)
        for sym, v in per_symbol.items():
            self._learned[sym] = max(self._learned.get(sym, 0.0), v)

    def maybe_learn(self, now: pd.Timestamp, fetch: Callable[[pd.Timestamp, pd.Timestamp], list[DealInfo]]) -> None:
        if self._last_learn is not None and now - self._last_learn < self.REFRESH:
            return
        self._last_learn = now
        try:
            self.learn(fetch(now - self.LOOKBACK, now + pd.Timedelta(hours=1)))
        except Exception:  # cost learning is best effort; the configured floor still applies
            pass

    def round_trip_per_lot(self, broker_symbol: str) -> float:
        return max(float(self._configured(broker_symbol) or 0.0), self._learned.get(broker_symbol, 0.0))


def remaining_risk_money(pos: PositionInfo, spec: SymbolSpec, tick: TickState) -> float:
    """Money still lost (vs. the current price) if this position's stop is hit.

    A position without a stop is treated as risking its full notional distance to zero -
    i.e. it blocks new risk - because "no stop" is unbounded risk.
    """
    px = tick.bid if pos.is_buy else tick.ask
    if pos.sl <= 0:
        return float("inf")
    dist = (px - pos.sl) if pos.is_buy else (pos.sl - px)
    if dist <= 0:
        return 0.0  # stop already locks in profit / is at the market
    return dist / spec.tick_size * spec.tick_value_loss * pos.volume
