"""Regression tests for the fixes documented in AUDIT_AND_CHANGES.md (no MT5 needed)."""

from __future__ import annotations

import pandas as pd

from smc.config import AssetClass, BotConfig, BrokerConfig, SymbolConfig
from smc.core.data_manager import MarketDataManager
from smc.core.mt5_connection import MT5Connection
from smc.core.timeframes import Timeframe
from smc.execution.state_store import StateStore
from smc.models.plan import PlanDirection, PlanStatus
from smc.planning import PlanManager
from smc.planning.entry_models import Candidate
from smc.structure import StructureHub
from tests.fake_mt5 import FakeMT5
from tests.synth import T0
from tests.test_phase3 import EV, SYM, M15, build_world, make_ctx, make_fvg


# ------------------------------------------------ 1. candle gaps are back-filled
def _data_manager(fake: FakeMT5) -> MarketDataManager:
    cfg = BotConfig(
        broker=BrokerConfig(retry_delay_seconds=0, max_connect_retries=2),
        symbols=[SymbolConfig("XAUUSD", AssetClass.METAL, "m")],
    )
    cfg.data.fetch_retry_delay_seconds = 0
    conn = MT5Connection(cfg.broker, fake)
    conn.connect()
    manager = MarketDataManager(conn, cfg)
    manager.initialize()
    return manager


def test_update_backfills_candles_missed_during_a_stall():
    fake = FakeMT5()
    manager = _data_manager(fake)
    before = manager.get_candles("XAUUSD", Timeframe.M5)
    fake.extra_bars = 12  # 12 candles closed while the loop was stalled; overlap is only 3
    assert manager.update("XAUUSD", Timeframe.M5) == 12
    after = manager.get_candles("XAUUSD", Timeframe.M5)
    gaps = after.index.to_series().diff().dropna()
    assert (gaps == pd.Timedelta(minutes=5)).all(), "a hole was left in the closed-candle history"
    assert after.index[-1] - before.index[-1] == pd.Timedelta(minutes=5 * 12)


def test_normal_update_still_fetches_only_the_overlap():
    fake = FakeMT5()
    manager = _data_manager(fake)
    calls: list[int] = []
    original = fake.copy_rates_from_pos

    def spy(symbol, tf, start, count):
        calls.append(count)
        return original(symbol, tf, start, count)

    fake.copy_rates_from_pos = spy
    fake.extra_bars = 1
    assert manager.update("XAUUSD", Timeframe.M5) == 1
    assert calls == [manager._cfg.data.update_overlap_bars]


# ---------------------------------- 2. one zone -> at most one executed trade
def _fvg_candidate():
    cfg, hub, mgr, df = build_world()
    ctx = mgr.view.build(SYM, M15)
    fvg = make_fvg(top=102.0, bottom=101.0, stop_ref=99.5)
    hub.zones.add(fvg)
    cand = EV.evaluate_fvg(make_ctx(targets=[112.0]), fvg)
    assert isinstance(cand, Candidate)
    return cfg, hub, mgr, ctx, cand


def test_zone_of_an_executed_plan_is_never_planned_again():
    cfg, hub, mgr, ctx, cand = _fvg_candidate()
    created = mgr._apply_candidate(cand, ctx, T0)
    plan = mgr.store.get(created[0].plan_id)
    mgr.store.set_status(plan.plan_id, PlanStatus.EXECUTED, T0, "filled")  # what FillRegistrar does
    assert mgr._apply_candidate(cand, ctx, T0 + pd.Timedelta("15min")) == []
    assert mgr.store.list_active(SYM) == []


def test_retired_zones_survive_a_restart(tmp_path):
    path = tmp_path / "execution_state.json"
    cfg, hub, mgr, ctx, cand = _fvg_candidate()
    mgr.attach_retired_registry(StateStore(path))
    created = mgr._apply_candidate(cand, ctx, T0)
    mgr.store.cancel(created[0].plan_id, "test", T0)
    mgr._retire(mgr.store.get(created[0].plan_id))

    # "restart": brand-new manager and plan store, same state file
    restarted = PlanManager(cfg, hub)
    restarted.attach_retired_registry(StateStore(path))
    assert restarted._apply_candidate(cand, ctx, T0) == []
    assert StateStore(path).retired_zones()  # persisted on disk


def test_retired_registry_is_bounded(tmp_path):
    store = StateStore(tmp_path / "s.json")
    for i in range(StateStore.MAX_RETIRED_ZONES + 50):
        store.add_retired_zone(f"FVG:{i}", PlanDirection.LONG.value)
    assert len(store.retired_zones()) == StateStore.MAX_RETIRED_ZONES


# ---------------------------------------- 3. state file write is durable
def test_state_store_survives_a_leftover_tmp_file(tmp_path):
    path = tmp_path / "execution_state.json"
    path.with_suffix(".tmp").write_text("{garbage", encoding="utf-8")
    store = StateStore(path)
    store.set_intent("PLAN-X-0001|010000", status="sending")
    assert StateStore(path).get_intent("PLAN-X-0001|010000")["status"] == "sending"


# ---------------------------------- 4. tick from the future fails closed
def test_tick_from_the_future_is_rejected_as_offset_misconfiguration(tmp_path):
    from tests.harness import add_plan, make_env
    from tests.test_phase4_execution import why

    env = make_env(tmp_path)
    env.broker.tick_age = -3600  # server offset one hour too small (classic DST mistake)
    assert "server UTC offset" in why(env.system.engine.process_plan(add_plan(env)))


# ---------------------------------- 5. main-loop failure back-off
def test_failure_backoff_grows_caps_and_resets():
    from smc.core.backoff import FailureBackoff

    b = FailureBackoff(base_seconds=2, max_seconds=60)
    delays = [b.failed("data") for _ in range(8)]
    assert delays[:4] == [2, 4, 8, 16] and max(delays) == 60
    assert b.failed("cycle") == 2  # stages are independent
    assert b.succeeded("data") == 8 and b.failures("data") == 0
    assert b.succeeded("data") == 0
