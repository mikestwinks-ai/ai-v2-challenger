"""Inducement (IDM) rule: an OB / FVG is only traded once the market has built - and will
therefore sweep - internal liquidity in front of it.

Why: a zone reached on the very first pullback after it formed has no liquidity protecting it;
the "smart money" sweep happens THROUGH it, not from it. Institutional SMC waits for an internal
swing (inducement) to form between the zone and price, because price must run that liquidity on
the way into the zone. Geometry makes the check simple and restart-safe:

    long : an internal swing LOW formed after the zone, priced ABOVE the zone top
    short: an internal swing HIGH formed after the zone, priced BELOW the zone bottom

If such a swing exists, any fill in the zone happens AFTER it was swept (it lies in between);
if none exists, a fill would be a first-touch entry into an unprotected zone -> skip.
Sweep+MSS plans carry their own sweep and flip-retest plans trade a broken zone, so both are exempt.
"""

from __future__ import annotations

from typing import Iterable, Optional

import pandas as pd

from smc.models.plan import EntryModel, Plan, PlanDirection
from smc.structure.models import SwingPoint, SwingType

EXEMPT_MODELS = (EntryModel.SWEEP_MSS,)


def needs_inducement(plan: Plan) -> bool:
    return plan.entry_model not in EXEMPT_MODELS and not plan.zones.flipped_zone_id and plan.parent_plan_id is None


def find_inducement(plan: Plan, zone_created: pd.Timestamp, swings: Iterable[SwingPoint]) -> Optional[SwingPoint]:
    long = plan.direction is PlanDirection.LONG
    want = SwingType.LOW if long else SwingType.HIGH
    best = None
    for s in swings:
        if s.type is not want or s.time <= zone_created:
            continue
        if (long and s.price > plan.entry_zone.top) or (not long and s.price < plan.entry_zone.bottom):
            if best is None or s.time > best.time:
                best = s
    return best
