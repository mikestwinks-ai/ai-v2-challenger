# Audit and Changes — `ai-audit-experimental`

Branch `ai-audit-experimental` was created locally from `main` at `681d7cb`. Nothing was pushed: the clone's push URL is set to `DISABLED_NO_PUSH`, and `main` and the GitHub remote are unchanged.

Test suite: **415 passed before the changes and 423 passed after** (8 new regression tests in `tests/test_audit_fixes.py`). MetaTrader5 is not needed to run the tests.

---

## 1. What the project is built to do

This is an adaptive **Smart Money Concepts (SMC) trading bot for MetaTrader 5**. It trades XAUUSD, EURUSD, GBPUSD and BTCUSD (Exness `m` suffix). Dry-run is the default. Live orders need both `SMC_LIVE_EXECUTION=true` and `SMC_LIVE_CONFIRM=I_ACCEPT_LIVE_ORDER_RISK`. A real account also needs `SMC_ALLOW_REAL_ACCOUNT`.

### Core methodology
- **Two structure layers.** External structure uses H4 and M30; internal structure uses M15 and M5.
  - Fractal swings use 5 bars on each side.
  - BOS/CHoCH needs a **body close**. MSS is a CHoCH with displacement of at least 1.5 ATR (internal layer only).
- **Premium/discount.** Uses the dealing range from the latest swing high and low, with a 0.48–0.52 equilibrium band. It is a hard block, applied on both layers.
- **Zones.**
  - Order block: the last opposing candle before displacement.
  - FVG: the 3-candle pattern.
  - Liquidity: equal highs/lows, swings, previous day and previous session highs/lows.
  - A sweep is a wick beyond a level that closes back inside. Flips happen on a body-close break, at most once.
- **Entry models.** Priority order is OB+FVG > OB > FVG (RR ≥ 2) > Sweep+MSS (RR ≥ 1.5).
  - Plan lifecycle: `PLANNED → ACTIVE` (within 1 ATR) `→ READY_TO_EXECUTE`. Plans expire after 96 bars. A flip creates an opposite retest plan.
- **Risk.**
  - Risk per trade is 0.5% below $10k equity and 1% from $10k up, with a 1% hard cap. Volume is floored onto the broker's lot grid.
  - Daily loss limit is 2% of start-of-day balance, counting realised and floating loss.
  - Limits: 2 consecutive losses, 3 trades per day, 2 open trades, 1 per direction per symbol.
  - All counters are rebuilt from MT5 history.
- **Sessions.** London and NY, 08:00–17:00 local time. No new trades after 22:30; flatten at 23:00 in the strategy timezone. Crypto is exempt.
- **Execution safety.**
  - The idempotency key `PLAN-SYM-NNNN|ddHHMM` goes into the order comment and into a write-ahead intent in the JSON state file.
  - `order_check` runs in dry-run, and uncertain sends are reconciled against MT5.
  - Plan IDs come from SQLite, so they survive restarts.
- **Trade management.** Close 50% at +1.5R, then move to break-even (only after the partial is confirmed), then trail on structure.
- **Support services.**
  - News guard: ±10 min around high-impact USD events. It blocks trading if the calendar is stale.
  - Telegram notifications.
  - SQLite journal in WAL mode, plus Excel export and a read-only Streamlit dashboard.

### Data flow (`main.py` loop)
1. `MarketDataManager.update_all()` returns closed-candle `CandleEvent`s, highest timeframe first.
2. `PlanManager.on_candle_events()` drives `StructureHub.update()` (structure, zones, FVG, OB, liquidity). Then it runs flips, invalidation, expiry, refresh/progress, and a new scan for candidates.
3. Structure events, market observations and plan changes are written to the journal.
4. `ExecutionSystem.run_cycle()` runs these steps:
   - TradeManager: sync, flatten, pending orders, partial/BE/trail.
   - Reconciliation, then the kill switch.
   - `ExecutionEngine.process_all`: prior outcome → live gate → session → news → validation → risk sizing → final re-validation → `order_check` → `order_send`.
5. An atomic dashboard snapshot is written every 5 seconds.

---

## 2. What was challenged

### Fixed (high impact)

| # | Flaw | Effect in the real world |
|---|------|--------------------------|
| C1 | **A long MT5 outage killed the bot.** `ensure_connected()` raises `MT5ConnectionError` after about 5 retries (~45s). `update_all()` only catches `MT5DataError`, so the error reached `except SMCBotError` in `run()`, which returned 1. Any other unexpected exception in the loop also ended the process. | A terminal restart, VPS network blip or broker maintenance stops the bot while positions are open. Those positions then get **no 23:00 flatten, no break-even and no trailing**. This is the worst failure mode for a bot that manages risk. |
| C2 | **Candle gaps were never back-filled.** Each update fetches only `update_overlap_bars=3` closed bars. If the loop stalls for longer than 3 bars (15 min on M5, or an outage like C1), the missing candles are skipped for good. | Swings, ATR, displacement, FVG 3-candle patterns and BOS detection then run on a series with holes. This produces false structure, with no error. |
| C3 | **One zone could be traded twice.** `_retire()` was only called on cancel, flip, expiry and RR-cancel. It was never called when a plan became `EXECUTED`, because that status is set outside the manager (`FillRegistrar` / `ExecutionEngine._mark_executed`). `find_by_zones()` only looks at live plans. On top of that, `_retired` was kept in memory only. | A partially mitigated FVG, or any zone still valid after the first fill, could get a new plan and re-enter after the first trade closed. After a restart, every zone was eligible again, with a new plan ID and therefore a new idempotency key, so the duplicate guards could not catch it. In SMC a zone is used once. |
| C4 | **The write-ahead intent was not durable.** `StateStore._save()` wrote the temp file and called `os.replace()` without `flush`/`fsync`. | After a power loss or OS crash, the state file can be empty or out of date. The intent exists to prevent a blind re-send, so it must be on disk **before** `order_send`. |
| C5 | **A wrong server UTC offset disabled the stale-tick check.** `MT5_SERVER_UTC_OFFSET` is a fixed integer, but most brokers change offset with DST. If the offset is too small, `tick.time` is in the future, the age goes negative, and `age > max_tick_age_seconds` never fires. | A frozen feed passes validation, so orders can be priced on stale quotes. |

### Documented only (real weaknesses, not changed here)
- **The dealing range is oversimplified.** Using the latest swing high and low often gives a small pullback range instead of the structural range anchored on the BOS/CHoCH leg. That changes which zones count as premium or discount. This is a strategy decision, so I did not change it without your input.
- **The OB model has no RR floor at planning time.** `min_rr_other` is only applied at execution, so low-RR OB plans fill the plan store and dashboard.
- **Targets reached before entry are re-pointed.** `_refresh` moves targets when they are hit before entry. In SMC, a target hit before entry usually voids the setup. Only FVG models cancel, and only through the RR check.
- `_scan_sweeps` uses a magic `* 4` multiplier that should be a config value.
- `_pairs_done`, `_discard_seen` and the in-memory `_retired` grow without limit. This is slow growth, but a long-running process should prune them.
- `OrderBlockDetector._seen` clears completely at 2000 entries, which can briefly allow duplicate OBs.
- The displacement ATR includes the leg's own candles. This inflates ATR on exactly the move being measured.
- **Sizing ignores commission and spread**, so realised risk can slightly exceed the 1% "hard" cap.
- The daily drawdown uses equity, so a withdrawal or a manual trade can trigger the 2% lock.
- `_refresh_and_progress` only checks the last candle during a multi-candle catch-up, so a zone touch inside a catch-up can be missed. This is less likely now that C2 back-fills gaps.
- With the default `STRATEGY_TIMEZONE=UTC`, the 22:30 cutoff never applies, because sessions end at 17:00 New York time. The cutoff is only useful with a different timezone.
- Idempotency through order comments depends on the broker keeping comments (31-character limit). Current keys are about 23 characters, which is fine.
- The intents dict in the state file is never pruned. The whole JSON is rewritten on every `set_intent`, so this will slowly get heavier.

---

## 3. What was modified

| File | Function / symbol | Change |
|------|-------------------|--------|
| `main.py` | `run()` main loop | The loop is split into **Stage A** (data → plans → journal) and **Stage B** (`run_cycle`), each in its own `try`. Failures are logged, journaled as `system_error` (the first one, then every 10th), and back off exponentially up to 60s. `ConfigError` is still fatal. Stage B runs even when Stage A fails. |
| `main.py` | startup order | `plans.bootstrap()` now runs **after** `ExecutionSystem` is built. Before it runs, `plans.attach_retired_registry(system.state)` is called. |
| `smc/core/backoff.py` (new) | `FailureBackoff` | Small dataclass that tracks consecutive failures per stage and returns the back-off delay. |
| `smc/core/data_manager.py` | `MarketDataManager.update()`, new `_has_gap()` | If the oldest bar fetched is more than 1.5 bars after the stored history, it logs a warning and re-fetches `bars_per_timeframe[tf]` closed bars. `merge()` removes duplicates. A normal update still makes exactly one 3-bar fetch. |
| `smc/planning/plan_manager.py` | new `attach_retired_registry()`, `_retire_executed()`; updated `_retire()`, `_apply_candidate()` | `EXECUTED` plans now retire their zones. Retired `(zone_id, direction)` keys are saved to the registry and loaded again at startup. Persistence is best effort, and the in-memory guard always applies. |
| `smc/execution/state_store.py` | `_save()`, new `add_retired_zone()`, `retired_zones()`, `MAX_RETIRED_ZONES` | `_save()` now writes, then `flush` and `os.fsync`, then `os.replace`. There is a new `retired` section capped at 5000 entries; the oldest are removed first. Older state files without the section load fine. |
| `smc/execution/validation.py` | `_market_data()` | Rejects a tick that is more than `max_tick_age_seconds` in the future, with the reason "MT5 server UTC offset likely misconfigured" (fail-closed). |
| `tests/test_audit_fixes.py` (new) | 8 tests | Gap back-fill; normal update still a single overlap fetch; executed zone not re-planned; retired zones survive a restart; registry bound; state file write with a leftover temp file; future tick rejected; back-off growth, cap and reset. |
| `tests/test_phase5_integration.py` | `test_lock_is_rechecked_immediately_before_submission` | The test moves the bot clock 6 minutes away from the fake broker's tick clock. The new guard correctly flags that as a future tick. I widened `max_tick_age_seconds` in this one test so it still checks what it was written for (the news-lock re-check). The assertion is unchanged. |

---

## 4. Why each change was needed

- **C1 (loop resilience).** The bot's main job, once a trade is open, is to protect it. Exiting on a temporary disconnect is worse than any missed entry. Splitting the stages means one broken subsystem (for example, a journal lock during planning) cannot stop trade management. The back-off stops the bot from hammering a terminal that is restarting, and journaling only the first and every 10th failure keeps the journal readable. Config errors stay fatal on purpose, because a misconfigured bot should not keep running.
- **C2 (gap back-fill).** Every SMC primitive assumes contiguous candles: fractals count bars, FVG needs three consecutive candles, ATR averages bars. One silent hole can create a fake BOS or hide a real one. The check uses bar timestamps only (no wall clock), so a continuously running loop never triggers it, including across weekends. A false trigger only costs one extra fetch.
- **C3 (one zone, one trade).** This matches the methodology, where a mitigated zone is spent. It also closes a real double-exposure risk on restart that the idempotency key could not catch, because the key comes from the plan ID and a new plan gets a new ID. Zone IDs are deterministic (`OB:sym:tf:YYYYmmddTHHMM:B`, `FVG:...`), so they are stable across restarts and safe to save.
- **C4 (fsync).** Without it, "atomic replace" only guarantees the file is not half-written while the OS is running. It does not guarantee the data reached the disk. The write-ahead intent only has value if it is durable.
- **C5 (future tick).** It turns a silent misconfiguration, which typically appears the first week after a DST change, into a clear, fail-closed rejection that you can see in the journal and dashboard.

---

## 5. What was left alone, and why

- **Closed-candle-only data with strict OHLC validation.** This is correct and removes repainting.
- **Fractal tie rule (strict on the left, non-strict on the right).** It is deterministic and avoids double swings on equal highs.
- **Body-close BOS versus wick-only sweeps.** This is the right SMC distinction and is implemented cleanly.
- **Fail-closed validation plus a second re-validation just before `order_send`.** This is good practice. The news-lock re-check test proves it works.
- **Write-ahead intent plus MT5 reconciliation before any retry.** This is the right design for uncertain sends; I only made the write durable (C4).
- **Double opt-in for live trading and real-account refusal by default.** This is appropriately paranoid.
- **Lot sizing floored onto the grid, rejecting instead of enlarging.** Correct: it never risks more than the cap because of rounding.
- **Risk counters and the start-of-day baseline rebuilt from MT5 history.** This is robust to restarts, and better than trusting local state.
- **Partial close confirmed by volume before break-even; trailing only tightens.** Correct ordering with no race.
- **News guard blocks when the calendar is stale; atomic dashboard snapshot; journal idempotency; durable plan IDs; DST-aware sessions through `zoneinfo`.** All of these work as intended.
- **Cancelling pending orders after a restart (because plans are in memory only).** This is the safe default. Persisting full plans is a larger design change and is not needed for safety.

---

## How to review

```bash
git checkout ai-audit-experimental
git diff main --stat
python -m pytest -q          # 423 passed
```

Nothing has been pushed. To keep these changes, review the diff and push the branch yourself, or apply `ai-audit-experimental.patch` to a fresh branch.

---

## Follow-up: v2 challenger
The items deferred above are resolved on branch `ai-v2-challenger`. See `CHALLENGER_UPGRADE.md`.
