"""Human-readable "why" reports built from the durable journal.

``python -m smc.journal explain PLAN-0007``  -> full timeline of one plan: created, updated,
invalidated / cancelled (and why), risk check (volume, all-in risk, spread, commission), news
decision, order submitted / accepted / rejected, fill slippage, management actions.

``python -m smc.journal skips [--symbol XAUUSD]`` -> the most recent setups that were NOT taken
and the exact rule that rejected each one (alignment, inducement, RR floor, ...), plus any
circuit-breaker trips.

Plan ids restart from 0001 after a process restart, so one id can name several plans across
runs. The timeline is therefore grouped by correlation key (``PLAN-0007|171530`` = id + creation
time) and every distinct run is shown separately.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Iterable, Optional

from smc.journal.store import JournalStore

# payload fields worth showing, in priority order
_FIELDS = ("note", "reason", "message", "reasons", "status", "volume", "all_in_risk", "realised_risk", "budget",
           "slippage", "spread", "commission", "cost_per_lot", "order_kind", "price", "retcode", "broker_comment",
           "action", "succeeded", "rr_estimate", "stop_loss", "targets", "entry_model", "drawdown_pct")


def _summary(event: dict[str, Any]) -> str:
    p = event.get("payload") or {}
    parts = []
    for k in _FIELDS:
        v = p.get(k)
        if v is None or v == "" or v == [] or k == "action":
            continue
        if isinstance(v, float):
            v = f"{v:.5g}"
        parts.append(f"{k}={v}")
    return ", ".join(parts)


def _belongs(event: dict[str, Any], ident: str) -> bool:
    if event.get("plan_id") == ident:
        return True
    corr = event.get("correlation_id") or ""
    if corr == ident or corr.startswith(ident + "|"):
        return True
    return (event.get("payload") or {}).get("plan_id") == ident


def plan_timeline(journal: JournalStore, ident: str) -> "OrderedDict[str, list[dict[str, Any]]]":
    groups: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for e in journal.events():
        if _belongs(e, ident):
            key = e.get("correlation_id") or ident
            if "|" not in key and e.get("plan_id"):  # an un-keyed event of that plan: attach to its latest run
                key = next(reversed(groups), key) if groups else key
            groups.setdefault(key, []).append(e)
    return groups


def explain_plan(journal: JournalStore, ident: str) -> str:
    groups = plan_timeline(journal, ident)
    if not groups:
        return f"No journal events found for {ident}."
    out = []
    for key, events in groups.items():
        out.append(f"=== {key} ({len(events)} events) ===")
        for e in events:
            out.append(f"{e['occurred_at']}  {e['event_type']:<24} {_summary(e)}".rstrip())
        out.append(f"VERDICT: {_verdict(events)}")
        out.append("")
    return "\n".join(out).rstrip()


def _verdict(events: list[dict[str, Any]]) -> str:
    types = [e["event_type"] for e in events]
    last = events[-1]
    if "slippage_reduce" in types:
        return "filled, then reduced by the slippage guard (see slippage_reduce)"
    if "order_accepted" in types:
        return "order sent and accepted by the broker"
    if "order_rejected" in types:
        return "broker rejected the order: " + _summary(next(e for e in reversed(events)
                                                             if e["event_type"] == "order_rejected"))
    for t in ("plan_cancelled", "plan_invalidated", "plan_expired"):
        if t in types:
            return f"{t.split('_', 1)[1]}: " + _summary(next(e for e in reversed(events) if e["event_type"] == t))
    if any(t.startswith("risk_") or t.endswith("_rejected") for t in types):
        return "blocked before sending: " + _summary(last)
    return f"last state: {last['event_type']} ({_summary(last)})"


def recent_skips(journal: JournalStore, symbol: Optional[str] = None, limit: int = 30) -> list[dict[str, Any]]:
    rows = journal.recent_events_by_prefix(("setup_rejected", "trade_rejected", "plan_rejected", "risk_",
                                            "circuit_breaker", "news_"), limit=limit * 4)
    if symbol:
        rows = [r for r in rows if (r.get("symbol") or "").upper() == symbol.upper()]
    return rows[:limit]


def explain_skips(journal: JournalStore, symbol: Optional[str] = None, limit: int = 30) -> str:
    rows = recent_skips(journal, symbol, limit)
    if not rows:
        return "No rejected or skipped setups recorded."
    return "\n".join(_line(r) for r in rows)


def _line(r: dict[str, Any]) -> str:
    p = r.get("payload") or {}
    what = " ".join(str(x) for x in (r.get("symbol"), p.get("timeframe"), p.get("entry_model"), p.get("zone_id"))
                    if x)
    return f"{r['occurred_at']}  {r['event_type']:<22} {what:<34} {_summary(r)}".rstrip()


def format_lines(lines: Iterable[str]) -> str:  # small helper for tests / dashboards
    return "\n".join(lines)
