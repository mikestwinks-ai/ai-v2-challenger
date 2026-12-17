# CHALLENGER_UPGRADE.md - smc_bot v2 ("ai-v2-challenger")

Branch: `ai-v2-challenger`, created from `ai-audit-experimental` (which is built on `main` @ `681d7cb`).
Nothing was pushed. The push URL of `origin` is set to `DISABLED_NO_PUSH` in this clone.

This document describes every decision taken on this branch, why it beats the alternatives, and what it
costs. Where the first audit (`AUDIT_AND_CHANGES.md`) left a choice open, this branch makes the
decision.

Test suite: 476 passed, 0 failed (423 pre-existing + 53 new in `tests/test_challenger_v2.py`).

---

## Part 1 - the four deferred items

### 1. Premium/Discount anchored on the impulse leg
Files: `smc/structure/tracker.py` (`dealing_range`, `_impulse_leg_range`, `_swing_pair_range`).

**Decision.** The dealing range is now measured from the protected swing that launched the last
structure break (`event.origin_index`) to the extreme of that leg up to the current bar. Bullish break:
low = protected low, high = highest high since. Bearish break: the mirror image. The old
"latest swing high / latest swing low" pair is kept only as a fallback during warm-up, before any break
exists or once the anchor has been trimmed from the buffer.

**Why.** Premium/discount is a statement about where price sits in the move that changed structure.
Any minor internal pullback creates a new swing low, so the old pair collapsed the range onto a
6-point micro-leg. Price could then read as "discount" while it was in the top 30% of the real
impulse.

Concrete case (test `test_micro_pullback_no_longer_disguises_premium_as_discount`): leg 131.8 -> 150.2,
minor pullback to 143.8, price at 145.
- Old logic: 0.19, so "discount" and longs allowed.
- v2: 0.72, so premium and longs refused.

**Alternatives rejected.**
- Fixed-lookback high/low (e.g. 100 bars): this ignores structure entirely, so a range from two
  unrelated legs is meaningless.
- Fractal-of-N swing filtering (only major swings): it needs a tuning parameter per symbol and still
  re-anchors on the wrong leg after a BOS.

**Trade-off.** The range only re-anchors when structure breaks again. In a long one-way leg without
new breaks, the range keeps expanding with the extreme. That is correct SMC behaviour, but entries
become rarer late in a trend.

### 2. True all-in risk sizing
Files: `smc/risk/sizing.py`, `smc/risk/costs.py` (new), `smc/risk/risk_manager.py`,
`smc/risk/models.py`, `smc/execution/execution_engine.py`, and `SymbolConfig.commission_per_lot_round_trip`.

**Decision.**
`loss_per_lot = ((stop distance + live spread) / tick_size) * tick_value_loss + round-trip commission`.
Volume = budget / loss_per_lot, rounded down onto the broker grid and never rounded up. If the
minimum lot exceeds the budget, the trade is rejected rather than enlarged.

- **Commission.** MT5 does not expose commission in `symbol_info`, so it comes from two sources:
  a configured floor per symbol, and `CommissionModel`, which learns commission from the bot's own
  entry deals (|commission| / volume x 2, refreshed hourly, 30-day lookback). The larger of the two
  wins. An under-estimate would silently push real risk above the cap; an over-estimate only makes
  the trade slightly smaller.
- **Spread.** One live spread is added as an allowance for stop-out execution: stops trigger on the
  far side of the book.
- **Worst-case daily headroom (new).** The current drawdown (realised + floating), plus the remaining
  risk to every open stop and resting order, plus the new trade's all-in risk, must stay inside
  `max_daily_drawdown_pct`. A position or order without a stop counts as infinite risk.

**Why.** "1% risk" must mean that 1% is the worst expected result. Without costs, a tight-stop XAUUSD
scalp with a 7 USD/lot commission and a 0.3 spread risked roughly 1.15-1.3%, a 15-30% overshoot. The
headroom rule closes the classic prop-firm trap: two open 1% trades on a -1.5% day, plus a third entry,
make a possible -4.5% day. The old check only blocked entries after the 2% had already been lost.

**Alternatives rejected.**
- A fixed "risk 0.8% to leave room for costs" haircut: wrong on every symbol, and still wrong for
  tight stops.
- Ignoring the spread because the entry already pays it: the stop also fills at the bid/ask, so the
  cost is real at exit.

**Trade-off.** Positions are slightly smaller. Near the daily limit the bot refuses trades it used to
take. Both are intended.

### 3. Target reached before entry -> setup invalidated
File: `smc/planning/plan_manager.py` (`_refresh`, `_refresh_and_progress`).

**Decision.** If price trades through any target of a plan that has not yet been entered, the plan is
cancelled with the note "target X reached before entry ... liquidity draw completed, setup
invalidated". It is no longer re-pointed to the next target. Touch and target detection now use the
full high/low of every candle in a catch-up batch, so a back-filled gap cannot hide a touch or a target
hit.

**Why.** The plan's thesis is "price returns to the zone to fetch the liquidity at the target". Once
that liquidity has been taken, the draw is spent. A later return to the zone is a different market,
often a distribution move, and must be re-evaluated from scratch by the planner rather than
inherited. Re-targeting turned completed setups into stale, lower-quality trades.

**Trade-off.** Some valid continuation entries are dropped. The planner can still create a new plan
from fresh structure, with its own RR check.

### 4. Strategy clock: Africa/Kampala by default, and the cutoffs proven reachable
Files: `smc/config.py` (`SessionConfig.cutoff_timezone`, `allow_inactive_cutoffs`,
`cutoff_problems()`), `.env.example`, `README.md`, `tests/harness.py`, `tests/test_phase4_safety.py`.

**Decision.** The 22:30 no-new-trades cutoff and the 23:00 flatten deadline are evaluated in
`Africa/Kampala` by default (env `STRATEGY_TIMEZONE`), i.e. 19:30 and 20:00 UTC all year, since EAT
has no DST. `validate()` now proves that the rules can fire. It samples a winter and a summer week
every 15 minutes, and refuses any configuration where 22:30 in the strategy clock never falls inside
an allowed session. That is exactly what happened with the old UTC default: 22:30 UTC is after the
New York session ends, so both rules were dead code. A UTC clock is still possible, but only with the
explicit opt-in `allow_inactive_cutoffs = True`, which the test harness uses for its UTC fixtures.

**Why.** A safety rule that can never trigger is worse than none, because it reads as protection. The
check makes misconfiguration fail at start-up instead of silently in production.

**Trade-off.** Users in other time zones must set `STRATEGY_TIMEZONE`. Start-up fails until they do,
if their cutoffs would be dead.

---

## Part 2 - what else separated a script from a trading system

### 5. Multi-timeframe alignment gate (H4 > M30 > internal)
Files: `smc/planning/alignment.py` (new) and `PlanManager._gate()`.

The rules:
- H4 is the authority. If H4 is neutral, M30 takes over. If both are neutral, the model rules decide.
- OB / FVG / OB+FVG trades against H4 are refused. Zones that fade the higher timeframe are the
  liquidity for the HTF move.
- The only counter-H4 trade allowed is a Sweep+MSS, and only once M30 has already flipped in the
  trade's direction. The reversal must be confirmed on the external layer, not just on M5/M15.
- H4/M30 conflict (M30 retracing against H4): a with-H4 entry also needs the internal bias to have
  turned back with H4. Otherwise the bot buys into a still-falling M30 leg.
- The OB RR floor (`risk.min_rr_other`) is applied at planning time too, so plans that could never
  execute never reach the store, the dashboard or the alerts.

Rejections are recorded as discards, then journaled as `setup_rejected` with the exact rule text.

**Alternative rejected.** Scoring or weighting the timeframes: that is opaque, hard to test and
impossible to explain afterwards. A hard hierarchy is auditable.

**Trade-off.** Fewer counter-trend trades, including some that would have worked.

### 6. Inducement (IDM) before an OB/FVG entry
Files: `smc/planning/inducement.py` (new), `PlanValidator._inducement()`, and
`PlanningConfig.require_inducement` (default True).

**Rule.**
- Long: an internal swing low (M15 or M5) must have formed after the zone was created, priced above
  the zone top.
- Short: the mirror image.

Geometrically, any fill in the zone then happens after that liquidity was swept, because it lies
between price and the zone. The check is stateless and restart-safe.

**Exempt:** Sweep+MSS (it carries its own sweep), flip retests and child plans.

The rule is enforced at validation, not at touch, because ACTIVE plans already get resting limit
orders. Without the check, a first-touch fill into an unprotected zone would happen at the broker
before the bot could judge it.

**Alternative rejected.** Waiting for a live sweep candle and then entering at market: that needs
tick-level detection, gives worse fills, and contradicts the resting-limit design.

**Trade-off.** The first pullback into a fresh zone is skipped. Statistically it is the most likely
to be run through.

### 7. Trailing that does not choke winners
File: `smc/execution/trade_manager.py` (`_manage`, `_trail_timeframe`).

- **Activation.** There is no structural trail until the trade has proven itself: partial taken and
  stop at break-even, or, if a partial was impossible at the lot size, price has reached the partial R
  (1.5R).
- **Timeframe.** Trailing runs on the internal anchor timeframe (M15) or the setup timeframe,
  whichever is higher, never on M5. An M5 entry trailed on M5 swings is stopped out by ordinary M15
  retracements.
- **Unchanged.** The existing protected-swing rule stays: the swing must be confirmed after entry and
  then proven by a new BOS, with a 0.1 ATR buffer. The stop never widens, and broker stop distance is
  respected.

**Trade-off.** In a trade that reverses between 0.5R and 1.5R, the full initial risk remains at stake
for longer. That is the price of not converting good trades into 0.3R scratches.

### 8. Post-fill slippage guard
File: `ExecutionEngine._slippage_guard()`; config `execution.max_risk_overrun_pct = 10`.

After every market fill, risk is re-priced at the actual fill price: |fill - stop| plus the spread
allowance plus commission. If realised all-in risk exceeds the budget by more than 10%, the excess
volume is closed immediately. If the remainder would be below the broker minimum, the whole position
is closed. Every fill is journaled with requested vs filled price (`fill_slippage`), and any reduction
as `slippage_reduce`.

- Limit orders fill at their price or better, so they need no guard.
- Demo-acceptance mode is exempt, because it deliberately uses the minimum lot.
- `deviation = max_slippage_points` still caps slippage before the fill.

**Alternative rejected.** Only relying on `deviation`: it is in points, not risk. Twenty points is
harmless on a wide stop and a 30% overshoot on a tight one.

### 9. Equity circuit breaker (prop-firm protection)
Files: `ExecutionSystem._equity_breaker()`, `TradeManager.emergency_flatten()`,
`StateStore.breaker()/trip_breaker()`; config `risk.daily_equity_flatten_pct = 2.5` (0 disables; must
be >= `max_daily_drawdown_pct`).

The breaker runs first in every cycle, before management or entries. If today's drawdown on equity
(realised + floating, against the start-of-day baseline) reaches 2.5%:
- every bot pending order is cancelled and every bot position is closed;
- the day is locked in the persisted state, so a restart cannot resume trading;
- `circuit_breaker_tripped` is journaled;
- the flatten is retried every cycle until MT5 shows nothing left.

The existing 2% rule still blocks new entries only.

**Why two levels.** At 2% the bot stops adding risk. At 2.5% it removes the risk it has, which sits
safely below a typical 3-5% prop-firm daily limit. A single level would either flatten too eagerly or
protect too late.

### 10. Rejections and partial fills (reviewed, kept)
The existing handling was verified against the tests, and no code change was needed:
- Write-ahead intents are fsynced before `order_send`.
- UNCERTAIN results are reconciled against positions, orders and deals before any retry.
- Retryable (requote/price-off) and final rejections are classified separately.
- Attempts are capped at `max_send_attempts`.
- A partial market fill is registered at its real volume, and the remainder is not re-sent (that
  would double the exposure decision).
- The new slippage guard re-prices partial fills at the real volume too.

### 11. Observability: "why was this taken / skipped / cancelled?"
Files: `smc/journal/explain.py` (new), `smc/journal/__main__.py`.

```
python -m smc.journal explain PLAN-0007          # full timeline + verdict for one plan
python -m smc.journal skips --symbol XAUUSD      # latest rejected setups with the exact rule
```

`explain` shows, for one plan:
- created / updated / cancelled events, with notes;
- the risk check (volume, all-in risk, spread, commission, reasons);
- the news decision;
- order submitted / accepted / rejected;
- fill slippage and management actions;
- a one-line VERDICT.

Plan ids restart after a process restart, so events are grouped per run by correlation key (id +
creation time). `skips` covers alignment, inducement, RR-floor, risk, news and circuit-breaker
rejections.

---

## Configuration added
| Setting | Default | Meaning |
|---|---|---|
| `sessions.cutoff_timezone` (`STRATEGY_TIMEZONE`) | `Africa/Kampala` | Clock for the 22:30 / 23:00 rules |
| `sessions.allow_inactive_cutoffs` | `False` | Explicit opt-in for a clock where the cutoffs cannot fire |
| `symbols[].commission_per_lot_round_trip` | `0.0` | Commission floor; the learned value is used if higher |
| `planning.require_inducement` | `True` | IDM rule for OB/FVG entries |
| `execution.max_risk_overrun_pct` | `10.0` | Slippage-guard tolerance |
| `risk.daily_equity_flatten_pct` | `2.5` | Equity circuit breaker (0 = off) |

## Test coverage (tests/test_challenger_v2.py, 53 tests)
- Dealing range: impulse anchor, micro-pullback case and fallback.
- All-in sizing: per-lot cost, a 4-case cap matrix, smaller volume than naive sizing, and a
  minimum-lot rejection caused by costs.
- Commission learning: unit and from fake-broker deals.
- Remaining-risk cases and worst-case headroom, including stop-less positions.
- Live spread reaching the sizing.
- Target before entry: long and short, plus multi-candle catch-up touch.
- Kampala default and validation, refusal of a UTC clock plus the escape hatch, and the 19:30 UTC
  cutoff and 20:00 UTC flatten in winter and summer.
- A 10-case alignment matrix and the planner gate (alignment, RR floor, RR None).
- Inducement geometry, exemptions and validator integration.
- Trailing: activation gate, partial-impossible path and anchor timeframe.
- Slippage: excess close, tolerance, full close.
- Circuit breaker: flatten + lock + journal + restart persistence, pending cancel, below-threshold
  no-op, config validation and on-disk persistence.
- Explain / skips reports.

The phase-4 harness fixtures (hand-injected plans on synthetic trackers) set
`require_inducement = False`. They test execution mechanics; the rule itself is tested directly.

## How to review
```bash
git checkout ai-v2-challenger
git diff main --stat                      # everything vs your original code
git diff ai-audit-experimental --stat     # only the v2 challenger changes
git diff ai-audit-experimental -- smc/    # production code only
python -m pytest -q                       # expect: 476 passed
```
`ai-v2-challenger.patch` (`git format-patch main`) contains both commits, so you can apply them
elsewhere with `git am`.

## Known limits (deliberately not done)
- The spread allowance is one live spread at sizing time. News-spike spreads are handled by the news
  guard and the `max_spread_to_stop_ratio` filter, not by sizing.
- The circuit breaker uses the bot's day baseline. A prop firm that measures from the day's equity
  high-water mark needs a lower `daily_equity_flatten_pct`.
- Live-broker behaviour (MT5 on Windows) was not run here. All proofs are against the fake broker.
  Run a demo account first.
