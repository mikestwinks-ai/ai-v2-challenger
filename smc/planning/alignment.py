"""Multi-timeframe bias alignment - the gate between "a valid zone" and "a zone worth trading".

Hierarchy (firm stance, v2):

* H4 is the directional authority. M30 confirms or contradicts it. M15 (internal anchor) is the
  trigger layer.
* With-H4 trades are allowed. While M30 is in a retracement AGAINST H4 (H4/M30 conflict), a
  with-H4 entry additionally needs the internal layer to have turned back in the H4 direction
  (internal CHoCH/MSS) - otherwise the bot is buying into a still-falling M30 leg.
* Counter-H4 trades are refused for OB / FVG / OB+FVG. Fading the higher timeframe from a zone is
  the classic retail trap: the zone is just liquidity for the HTF move. The ONLY counter-H4 model
  is Sweep+MSS, and only once M30 itself has flipped to the trade direction (the reversal is then
  confirmed on the external layer, not just on M5/M15).
* H4 neutral: M30 takes over as the authority with the same rules. Both neutral: no HTF opinion,
  premium/discount and the model rules decide alone.
"""

from __future__ import annotations

from typing import Optional

from smc.models.plan import EntryModel, PlanDirection
from smc.structure.models import Bias


def alignment_rejection(direction: PlanDirection, model: EntryModel, h4: Bias, m30: Bias,
                        internal: Bias) -> Optional[str]:
    want = direction.bias
    if h4 is not Bias.NEUTRAL:
        authority, label = h4, "H4"
    elif m30 is not Bias.NEUTRAL:
        authority, label = m30, "M30"
    else:
        return None
    if want is not authority:
        if model is EntryModel.SWEEP_MSS and label == "H4" and m30 is want:
            return None  # counter-H4 reversal, confirmed by an external (M30) structure flip
        return (f"MTF alignment: {direction.value} is against the {label} {authority.value} bias "
                f"({'only Sweep+MSS confirmed by an M30 flip may fade H4' if label == 'H4' else 'no HTF support'})")
    if label == "H4" and m30 is not Bias.NEUTRAL and m30 is not h4 and internal is not want:
        return (f"MTF alignment: H4 {h4.value} vs M30 {m30.value} conflict - M30 is still retracing; "
                f"waiting for the internal layer to turn {want.value} before joining H4")
    return None
