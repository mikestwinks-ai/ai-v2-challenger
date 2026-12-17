"""v2 challenger upgrades: every new rule and its edge cases.

Part 1  - impulse-leg dealing range, all-in sizing (spread + commission), worst-case daily headroom,
          target-reached-before-entry invalidation, strategy clock (Africa/Kampala) and cutoff proof.
Part 2  - MTF alignment gate, inducement rule, proven-only structural trailing on the anchor TF,
          post-fill slippage guard, equity circuit breaker, journal "explain" / "skips" reports.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from smc.config import BotConfig, SessionConfig, StructureConfig
from smc.core.timeframes import StructureLayer, Timeframe
from smc.execution.execution_engine import Outcome
from smc.execution.state_store import StateStore
from smc.journal.explain import explain_plan, explain_skips
from smc.journal.store import JournalStore
from smc.models.plan import EntryModel, PlanDirection, PlanStatus, PlanZones, PriceRange
from smc.planning.alignment import alignment_rejection
from smc.planning.inducement import find_inducement, needs_inducement
from smc.risk.costs import CommissionModel, remaining_risk_money
from smc.risk.models import DealInfo, PositionInfo, SymbolSpec, TickState
from smc.risk.sessions import SessionClock
from smc.risk.sizing import all_in_per_lot, compute_volume
from smc.structure.models import Bias, SwingPoint, SwingType
from smc.structure.tracker import StructureTracker
from tests.harness import BSYM, SYM, add_plan, make_env
from tests.synth import zigzag
from tests.test_phase3 import build_world, inject_plan, make_ob, next_candle
from tests.test_phase4_management import (
    StubTracker, bos_bullish, closes, open_long, swing_low, trail_env, trailing_manager, after,
)

M5, M15, M30, H4 = Timeframe.M5, Timeframe.M15, Timeframe.M30, Timeframe.H4
T = pd.Timestamp("2026-01-07 10:00", tz="UTC")
L, S = PlanDirection.LONG, PlanDirection.SHORT
BU, BE, NE = Bias.BULLISH, Bias.BEARISH, Bias.NEUTRAL


def spec(**kw) -> SymbolSpec:
    d = dict(name="X", digits=2, point=0.01, tick_size=0.01, tick_value_profit=1.0, tick_value_loss=1.0,
             contract_size=100.0, volume_min=0.01, volume_max=100.0, volume_step=0.01, stops_level_points=10,
             freeze_level_points=0, trade_mode=4, filling_flags=3, expiration_flags=15, fetched_at=T)
    d.update(kw)
    return SymbolSpec(**d)


# ============================================================ 1. impulse-leg dealing range
def leg_tracker() -> StructureTracker:
    # 100 -> 120 -> 105 -> 140 -> 132 -> 150 (BOS) -> 144 (minor pullback) -> 147
    t = StructureTracker(SYM, M15, StructureLayer.INTERNAL, StructureConfig(), True)
    for ts, r in zigzag([100, 120, 105, 140, 132, 150, 144, 147]).iterrows():
        t.process_candle(ts, r.open, r.high, r.low, r.close)
    return t


def test_dealing_range_anchors_on_the_protected_low_of_the_last_break_not_the_micro_pullback():
    t = leg_tracker()
    last = t.events[-1]
    assert last.direction is Bias.BULLISH
    high, low = t.dealing_range()
    assert low == pytest.approx(t.buffer.low(last.origin_index)) == pytest.approx(131.8)  # protected low
    assert high == pytest.approx(150.2)  # extreme of the leg
    micro_high, micro_low = t._swing_pair_range()
    assert micro_low == pytest.approx(143.8)  # the old logic anchored on the internal pullback


def test_micro_pullback_no_longer_disguises_premium_as_discount():
    t = leg_tracker()
    price = 145.0
    hi, lo = t.dealing_range()
    mh, ml = t._swing_pair_range()
    assert (price - lo) / (hi - lo) > 0.5  # v2: 145 is PREMIUM of the real 131.8-150.2 leg -> no longs here
    assert (price - ml) / (mh - ml) < 0.5  # old: "discount" of a 6-point micro range


def test_dealing_range_falls_back_to_swing_pair_without_events():
    t = StructureTracker(SYM, M15, StructureLayer.INTERNAL, StructureConfig(), True)
    for ts, r in zigzag([100, 120, 110, 118]).iterrows():
        t.process_candle(ts, r.open, r.high, r.low, r.close)
    t.events.clear()
    assert t.dealing_range() == t._swing_pair_range()


# ============================================================ 2. all-in sizing
def test_all_in_per_lot_adds_spread_and_round_trip_commission():
    s = spec()
    assert all_in_per_lot(3.0, s) == pytest.approx(300.0)
    assert all_in_per_lot(3.0, s, spread=0.5, commission_round_trip_per_lot=7.0) == pytest.approx(357.0)


@pytest.mark.parametrize("equity,pct,sl,spread,comm", [
    (5000, 0.5, 3.0, 0.3, 7.0), (10000, 1.0, 1.5, 0.25, 7.0), (25000, 1.0, 0.8, 0.4, 12.0), (5000, 0.5, 10.0, 0.0, 0.0),
])
def test_all_in_risk_never_exceeds_the_cap(equity, pct, sl, spread, comm):
    sz, err = compute_volume(equity, pct, sl, spec(), spread=spread, commission_round_trip_per_lot=comm)
    assert err is None
    worst = sz.volume * (all_in_per_lot(sl, spec(), spread, comm))
    assert worst <= equity * pct / 100 + 1e-9
    assert sz.actual_risk == pytest.approx(worst)
    assert sz.cost_per_lot == pytest.approx(spread * 100 + comm)


def test_costs_shrink_volume_versus_naive_sizing():
    naive, _ = compute_volume(5000, 0.5, 3.0, spec())
    allin, _ = compute_volume(5000, 0.5, 3.0, spec(), spread=0.3, commission_round_trip_per_lot=7.0)
    assert allin.volume < naive.volume


def test_costs_can_push_a_minimum_lot_trade_over_the_cap():
    sz, err = compute_volume(1000, 0.5, 4.9, spec())  # 0.01 lot x 490 = 4.9 <= 5.0
    assert err is None
    sz, err = compute_volume(1000, 0.5, 4.9, spec(), spread=0.2, commission_round_trip_per_lot=7.0)
    assert sz is None and "rejected, not enlarged" in err


def test_commission_model_learns_round_trip_and_never_drops_below_configured():
    m = CommissionModel(lambda sym: 5.0)
    assert m.round_trip_per_lot(BSYM) == 5.0
    deal = DealInfo(1, 1, 1, T, True, False, True, 0.5, 100.0, -2.0, 0.0, 0.0, 0.0, 1, BSYM, "")
    m.learn([deal])  # 2.0 per 0.5 lot entry -> 4/lot entry -> 8/lot round trip
    assert m.round_trip_per_lot(BSYM) == pytest.approx(8.0)
    m2 = CommissionModel(lambda sym: 10.0)
    m2.learn([deal])
    assert m2.round_trip_per_lot(BSYM) == 10.0  # the larger (safer) value wins


def test_commission_model_is_learned_from_the_fake_broker_deals(tmp_path):
    env = make_env(tmp_path, live=True, commission_per_lot=3.5)
    open_long(env)
    m = CommissionModel(lambda sym: 0.0)
    m.learn(env.system.gateway.deals(env.now - pd.Timedelta(days=1), env.now + pd.Timedelta(hours=1)))
    assert m.round_trip_per_lot(BSYM) == pytest.approx(7.0)


def test_remaining_risk_money_cases():
    s = spec()
    tick = TickState(110.0, 110.1, T, T)
    pos = PositionInfo(ticket=1, symbol="X", is_buy=True, volume=0.1, price_open=108.0, sl=105.0, tp=0.0,
                       price_current=110.0, swap=0.0, profit=0.0, time=T, magic=1, comment="", identifier=1)
    assert remaining_risk_money(pos, s, tick) == pytest.approx(50.0)  # 5.00 / 0.01 ticks x 1.0 x 0.1 lot
    from dataclasses import replace
    assert remaining_risk_money(replace(pos, sl=0.0), s, tick) == float("inf")
    assert remaining_risk_money(replace(pos, sl=111.0), s, tick) == 0.0


def test_worst_case_headroom_blocks_a_new_trade_that_could_breach_the_daily_limit(tmp_path):
    env = make_env(tmp_path)
    gw = env.system.gateway
    args = dict(account=gw.account(), spec=gw.symbol_spec(BSYM), broker_symbol=BSYM, is_buy=True,
                entry=115.05, sl=112.0, now=env.now)
    ok = env.system.risk.evaluate(**args, open_risk_money=0.0)
    assert ok.approved
    # 2% of 5000 = 100; 90 already at risk on open stops + ~25 new -> worst case 2.3% -> refuse
    bad = env.system.risk.evaluate(**args, open_risk_money=90.0)
    assert not bad.approved and any("worst case" in r or "headroom" in r for r in bad.reasons), bad.reasons
    lazy = env.system.risk.evaluate(**args, open_risk_money=lambda: float("inf"))  # stop-less position
    assert not lazy.approved


def test_engine_passes_live_spread_into_sizing(tmp_path):
    env = make_env(tmp_path, live=True)
    env.broker.set_price(115.0, 115.30)  # wide 0.30 spread
    res = env.system.engine.process_plan(add_plan(env, status=PlanStatus.READY_TO_EXECUTE))
    assert res.outcome is Outcome.FILLED
    assert res.sizing.spread == pytest.approx(0.30) and res.sizing.cost_per_lot > 0
    assert res.sizing.actual_risk <= res.sizing.risk_amount + 1e-9


# ============================================================ 3. target reached before entry
def test_target_reached_before_entry_cancels_the_plan_instead_of_retargeting():
    cfg, hub, mgr, df = build_world()  # last close 118
    t = hub.get_tracker(SYM, M15)
    ob = make_ob(Bias.BULLISH, top=110.0, bottom=108.0, idx=t.buffer.last_index)
    hub.zones.add(ob)
    plan = inject_plan(mgr, hub, L, PriceRange(110.0, 108.0), ob.id, stop=106.0, targets=[125.0, 140.0])
    mgr.run_candles(SYM, M15, next_candle(df, 118.0, 126.0, 117.5, 125.5))  # runs 125 without touching 108-110
    assert plan.status is PlanStatus.CANCELED
    assert "reached before entry" in plan.history[-1].note and "liquidity draw completed" in plan.history[-1].note
    assert plan.targets[0] == 125.0  # NOT re-pointed to 140


def test_short_target_reached_before_entry_is_cancelled_too():
    cfg, hub, mgr, df = build_world()
    t = hub.get_tracker(SYM, M15)
    ob = make_ob(Bias.BEARISH, top=130.0, bottom=128.0, idx=t.buffer.last_index)
    hub.zones.add(ob)
    plan = inject_plan(mgr, hub, S, PriceRange(130.0, 128.0), ob.id, stop=132.0, targets=[110.0])
    mgr.run_candles(SYM, M15, next_candle(df, 118.0, 118.5, 109.5, 110.5))
    assert plan.status is PlanStatus.CANCELED


def test_multi_candle_catch_up_still_detects_the_zone_touch():
    cfg, hub, mgr, df = build_world()
    t = hub.get_tracker(SYM, M15)
    ob = make_ob(Bias.BULLISH, top=116.0, bottom=114.0, idx=t.buffer.last_index)
    hub.zones.add(ob)
    plan = inject_plan(mgr, hub, L, PriceRange(116.0, 114.0), ob.id, stop=112.0, targets=[150.0])
    c1 = next_candle(df, 118.0, 118.2, 115.5, 116.5)  # dips into the zone
    c2 = next_candle(pd.concat([df, c1]), 116.5, 119.5, 116.4, 119.0)  # and leaves it
    mgr.run_candles(SYM, M15, pd.concat([c1, c2]))  # delivered in ONE batch (gap back-fill)
    assert plan.status is PlanStatus.READY_TO_EXECUTE


# ============================================================ 4. strategy clock
def test_default_strategy_clock_is_africa_kampala_and_validates():
    cfg = BotConfig()
    assert cfg.sessions.cutoff_timezone == "Africa/Kampala"
    assert cfg.sessions.cutoff_problems() == []


def test_utc_cutoff_clock_is_refused_because_22_30_never_falls_in_a_session():
    s = SessionConfig()
    s.cutoff_timezone = "UTC"
    probs = s.cutoff_problems()
    assert probs and "22:30" in " ".join(probs)
    cfg = BotConfig()
    cfg.sessions.cutoff_timezone = "UTC"
    with pytest.raises(Exception):
        cfg.validate()
    cfg.sessions.allow_inactive_cutoffs = True  # explicit, documented escape hatch
    cfg.validate()


@pytest.mark.parametrize("utc,allowed", [("2026-01-07 19:00", True), ("2026-01-07 19:31", False),
                                         ("2026-07-07 19:00", True), ("2026-07-07 19:45", False)])
def test_22_30_kampala_cutoff_fires_at_19_30_utc_all_year(utc, allowed):
    clock = SessionClock(BotConfig().sessions)
    ok, why = clock.entries_allowed(pd.Timestamp(utc, tz="UTC"))
    assert ok is allowed, why


def test_23_00_kampala_flatten_deadline_is_20_00_utc():
    clock = SessionClock(BotConfig().sessions)
    deadline = clock.close_deadline(pd.Timestamp("2026-01-07 14:00", tz="UTC"))
    assert deadline == pd.Timestamp("2026-01-07 20:00", tz="UTC")


# ============================================================ 5. MTF alignment
@pytest.mark.parametrize("d,model,h4,m30,internal,blocked,needle", [
    (L, EntryModel.OB, BU, BU, NE, False, ""),  # fully aligned
    (L, EntryModel.OB, BE, NE, BU, True, "against the H4"),  # counter-H4 zone trade
    (L, EntryModel.FVG, BE, BU, BU, True, "against the H4"),  # even with M30 flipped: zones may not fade H4
    (L, EntryModel.SWEEP_MSS, BE, BU, NE, False, ""),  # sweep+MSS confirmed by an M30 flip
    (L, EntryModel.SWEEP_MSS, BE, BE, BU, True, "against the H4"),  # sweep without the M30 flip
    (L, EntryModel.OB, BU, BE, BE, True, "conflict"),  # M30 still retracing, internal not turned
    (L, EntryModel.OB, BU, BE, BU, False, ""),  # internal turned back with H4
    (S, EntryModel.OB, NE, BE, NE, False, ""),  # H4 neutral -> M30 authority
    (L, EntryModel.OB, NE, BE, BU, True, "against the M30"),
    (L, EntryModel.OB, NE, NE, BE, False, ""),  # no HTF opinion
])
def test_alignment_matrix(d, model, h4, m30, internal, blocked, needle):
    why = alignment_rejection(d, model, h4, m30, internal)
    assert (why is not None) is blocked, why
    if needle:
        assert needle in why


# ============================================================ 6. inducement
def sw(kind, price, minutes):
    at = T + pd.Timedelta(minutes=minutes)
    return SwingPoint(kind, price, at, 10, at + pd.Timedelta(minutes=10), M15)


def test_find_inducement_geometry(tmp_path):
    env = make_env(tmp_path)
    plan = add_plan(env)  # long, zone 114-116
    created = T - pd.Timedelta(hours=1)
    assert find_inducement(plan, created, [sw(SwingType.LOW, 113.0, 10)]) is None  # inside / below zone
    assert find_inducement(plan, created, [sw(SwingType.LOW, 117.0, -120)]) is None  # formed BEFORE the zone
    assert find_inducement(plan, created, [sw(SwingType.HIGH, 120.0, 10)]) is None  # wrong side
    assert find_inducement(plan, created, [sw(SwingType.LOW, 117.0, 10)]).price == 117.0
    short = add_plan(env, direction=S)  # zone 140-142
    assert find_inducement(short, created, [sw(SwingType.HIGH, 139.0, 10)]).price == 139.0


def test_inducement_exemptions(tmp_path):
    env = make_env(tmp_path)
    assert needs_inducement(add_plan(env))
    assert not needs_inducement(add_plan(env, model=EntryModel.SWEEP_MSS))
    assert not needs_inducement(add_plan(env, zones=PlanZones(flipped_zone_id="FZ1")))


def test_validator_skips_first_touch_without_inducement_and_accepts_with_it(tmp_path):
    env = make_env(tmp_path)
    env.cfg.planning.require_inducement = True
    plan = add_plan(env)
    res = env.system.engine.process_plan(plan)
    assert res.outcome is Outcome.REJECTED and "no inducement" in " | ".join(res.reasons)
    tr = env.hub.get_tracker(SYM, M15)
    tr.swings.append(SwingPoint(SwingType.LOW, 117.2, env.now - pd.Timedelta(minutes=20), tr.buffer.last_index - 1,
                                env.now - pd.Timedelta(minutes=5), M15))
    res2 = env.system.engine.process_plan(add_plan(env))
    assert "no inducement" not in " | ".join(res2.reasons)


# ============================================================ 7. trailing
def test_no_structural_trail_before_the_trade_is_proven(tmp_path):
    env, _ = trail_env(tmp_path)
    mp = env.system.state.get_managed(env.broker.positions[0].ticket)
    mp.be_done = mp.partial_done = False
    mp.partial_skipped = False
    env.system.state.save_managed(mp)
    env.broker.set_price(116.0, 116.05)  # +0.3R: far from the partial
    tr = StubTracker(env.now - pd.Timedelta(minutes=15), [swing_low(115.8, after(env, 1), after(env, 6))],
                     [bos_bullish(after(env, 8))])
    acts = trailing_manager(env, tr).run()
    assert not any(a.kind == "trail" for a in acts)
    assert env.broker.positions[0].sl == 115.05


def test_trail_allowed_when_partial_impossible_but_trade_reached_partial_r(tmp_path):
    env, _ = trail_env(tmp_path)  # bid 130 -> ~4.9R
    mp = env.system.state.get_managed(env.broker.positions[0].ticket)
    mp.be_done = mp.partial_done = False
    mp.partial_skipped = True
    env.system.state.save_managed(mp)
    tr = StubTracker(env.now - pd.Timedelta(minutes=15), [swing_low(120.0, after(env, 1), after(env, 6))],
                     [bos_bullish(after(env, 8))])
    trailing_manager(env, tr).run()
    assert env.broker.positions[0].sl == pytest.approx(119.9)


def test_trailing_timeframe_is_never_below_the_internal_anchor(tmp_path):
    env, _ = trail_env(tmp_path)
    tm = trailing_manager(env, None)
    assert tm._trail_timeframe(M5) is M15
    assert tm._trail_timeframe(M15) is M15
    assert tm._trail_timeframe(M30) is M30


# ============================================================ 8. slippage guard
def test_slippage_guard_closes_the_excess_volume(tmp_path):
    env = make_env(tmp_path, live=True)
    env.broker.set_price(115.0, 115.05)
    env.broker.fill_slippage = 1.0  # fills at 116.05 instead of 115.05: stop distance 3.05 -> 4.05
    res = env.system.engine.process_plan(add_plan(env, status=PlanStatus.READY_TO_EXECUTE))
    assert res.outcome is Outcome.FILLED
    assert any("SLIPPAGE GUARD" in r for r in res.reasons)
    pos = env.broker.positions[0]
    assert pos.volume < 0.08 and closes(env)
    realised = all_in_per_lot(pos.price_open - pos.sl, env.system.gateway.symbol_spec(BSYM), res.sizing.spread,
                              res.sizing.commission_per_lot) * pos.volume
    assert realised <= res.sizing.risk_amount + 1e-6
    kinds = [e["event_type"] for e in env.system.journal.events()]
    assert "fill_slippage" in kinds and "slippage_reduce" in kinds


def test_small_slippage_inside_tolerance_is_accepted(tmp_path):
    env = make_env(tmp_path, live=True)
    env.broker.set_price(115.0, 115.05)
    env.broker.fill_slippage = 0.05
    res = env.system.engine.process_plan(add_plan(env, status=PlanStatus.READY_TO_EXECUTE))
    assert res.outcome is Outcome.FILLED and not any("SLIPPAGE" in r for r in res.reasons)
    assert env.broker.positions[0].volume == pytest.approx(0.08) and not closes(env)


def test_extreme_slippage_closes_everything(tmp_path):
    env = make_env(tmp_path, live=True, balance=1000.0)  # budget 5.0; 0.01 lot min
    env.broker.set_price(115.0, 115.05)
    plan = add_plan(env, status=PlanStatus.READY_TO_EXECUTE, zone=(116.0, 114.0), sl=114.6)
    env.broker.fill_slippage = 5.0
    res = env.system.engine.process_plan(plan)
    assert res.outcome is Outcome.FILLED, res.reasons
    assert any("entire position" in r for r in res.reasons)
    assert env.broker.positions == []


# ============================================================ 9. equity circuit breaker
def test_equity_circuit_breaker_flattens_and_locks_the_day(tmp_path):
    env = make_env(tmp_path, live=True)
    open_long(env)
    env.broker.equity_override = 5000 * 0.97  # -3% floating
    rep = env.system.run_cycle()
    assert env.broker.positions == []
    assert any(a.kind == "breaker_close" and a.ok for a in rep.actions)
    assert any("locked for the day" in e for e in rep.errors)
    day = env.system.clock.trading_day_key(env.now)
    assert "EQUITY CIRCUIT BREAKER" in env.system.state.breaker(day)
    env.broker.equity_override = None  # equity recovers
    add_plan(env, status=PlanStatus.READY_TO_EXECUTE)
    rep2 = env.system.run_cycle()
    assert rep2.results == [] and env.broker.positions == []  # still locked
    assert any(e["event_type"] == "circuit_breaker_tripped" for e in env.system.journal.events())
    assert env.restart().state.breaker(day)  # survives a restart


def test_breaker_cancels_pending_orders_too(tmp_path):
    env = make_env(tmp_path, live=True)
    plan = add_plan(env)
    assert env.system.engine.process_plan(plan).outcome is Outcome.PENDING_PLACED
    env.broker.equity_override = 5000 * 0.97
    rep = env.system.run_cycle()
    assert env.broker.orders == [] and any(a.kind == "breaker_cancel" for a in rep.actions)


def test_breaker_does_not_trip_below_its_threshold(tmp_path):
    env = make_env(tmp_path, live=True)
    open_long(env)
    env.broker.equity_override = 5000 * 0.98  # -2%: entries blocked by the normal gate, positions kept
    env.system.run_cycle()
    assert len(env.broker.positions) == 1
    assert env.system.state.breaker(env.system.clock.trading_day_key(env.now)) is None


def test_breaker_config_validation():
    cfg = BotConfig()
    cfg.risk.daily_equity_flatten_pct = 1.0  # below the 2% entry block makes no sense
    with pytest.raises(Exception):
        cfg.validate()
    cfg.risk.daily_equity_flatten_pct = 0.0  # disabled is allowed
    cfg.validate()


def test_breaker_state_persists_on_disk(tmp_path):
    p = tmp_path / "s.json"
    s = StateStore(p)
    s.trip_breaker("2026-01-07", "test")
    s.trip_breaker("2026-01-07", "second reason ignored")
    assert StateStore(p).breaker("2026-01-07") == "test"


# ============================================================ 10. observability
def test_explain_reports_the_full_plan_timeline(tmp_path):
    env = make_env(tmp_path, live=True)
    env.broker.set_price(115.0, 115.05)
    plan = add_plan(env, status=PlanStatus.READY_TO_EXECUTE)
    env.system.engine.process_all()
    text = explain_plan(env.system.journal, plan.plan_id)
    assert plan.plan_id in text and "risk_check" in text and "order_submitted" in text
    assert "VERDICT: order sent and accepted" in text
    assert "spread=" in text and "volume=" in text


def test_explain_shows_why_a_plan_was_rejected(tmp_path):
    env = make_env(tmp_path)
    env.cfg.planning.require_inducement = True
    plan = add_plan(env)
    env.system.engine.process_all()
    text = explain_plan(env.system.journal, plan.plan_id)
    assert "no inducement" in text


def test_explain_unknown_plan_and_skips_report(tmp_path):
    j = JournalStore(Path(":memory:"))
    assert "No journal events" in explain_plan(j, "PLAN-9999")
    assert "No rejected" in explain_skips(j)
    j.record_event("setup_rejected", occurred_at=T, idempotency_key="k1", symbol=SYM, timeframe="M15",
                   entry_model="OB", zone_id="OB-1", reason="MTF alignment: long is against the H4 bearish bias")
    j.record_event("setup_rejected", occurred_at=T, idempotency_key="k2", symbol="EURUSD", reason="other")
    out = explain_skips(j, symbol=SYM)
    assert "MTF alignment" in out and "EURUSD" not in out


def test_plan_manager_gate_applies_alignment_and_rr_floor():
    from types import SimpleNamespace
    cfg, hub, mgr, df = build_world()
    hub.external.bias_by_timeframe = lambda symbol: {H4: BE, M30: BE}
    hub.internal.bias = lambda symbol: BE
    cand = SimpleNamespace(model=EntryModel.OB, direction=L, rr=3.0)
    assert "against the H4" in mgr._gate(SYM, cand)
    assert mgr._gate(SYM, SimpleNamespace(model=EntryModel.OB, direction=S, rr=3.0)) is None
    assert "floor" in mgr._gate(SYM, SimpleNamespace(model=EntryModel.OB, direction=S, rr=0.6))
    assert "n/a" in mgr._gate(SYM, SimpleNamespace(model=EntryModel.OB, direction=S, rr=None))
