"""Read-only observability for live XAU accounting and manager maturity.

No broker writes, strategy decisions, stop changes, harvesting, entries or exits.
Designed to be installed by the production intrahour entrypoint after all live
manager overrides are in place.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Dict

VERSION = "metals_observability_v1.2_2026_11_30"


def _f(core: Any, v: Any, default: float = 0.0) -> float:
    try:
        x = core.safe_float(v)
        return float(x) if x is not None else default
    except Exception:
        try:
            return float(v)
        except Exception:
            return default


def _s(core: Any, v: Any) -> str:
    try:
        return str(core.safe_str(v) or "")
    except Exception:
        return str(v or "")


def _dt(core: Any, v: Any):
    try:
        return core.parse_dt(v)
    except Exception:
        return None


def _optional_number(core: Any, value: Any):
    """Do not turn missing/invalid evidence into a real zero."""
    if isinstance(value, bool):
        return None
    try:
        parsed = core.safe_float(value)
        result = float(parsed) if parsed is not None else None
        return result if result is not None and math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def build_manager_audit(core: Any, *, now: datetime | None = None) -> Dict[str, Any]:
    """Canonical, read-only XAU manager audit shared by both legacy/API routes."""
    now = now or datetime.now(timezone.utc)
    errors = []
    try:
        broker = dict(core.metals_xau_live_broker_snapshot(include_account_summary=False) or {})
    except Exception as exc:
        broker = {}
        errors.append({"source": "broker_snapshot", "error_type": type(exc).__name__})
    broker_ok = broker.get("ok") is True
    if not broker_ok and not errors:
        errors.append({"source": "broker_snapshot", "error_type": "UNAVAILABLE"})
    by_id = {}
    if broker_ok:
        for bt in broker.get("owned_open_trades") or []:
            if isinstance(bt, dict):
                tid = _s(core, bt.get("id") or bt.get("tradeID"))
                if tid:
                    by_id[tid] = bt
    links_ok = True
    try:
        with core.get_conn() as conn:
            links = [dict(r) for r in conn.execute(
                "SELECT * FROM metals_xau_live_trade_links WHERE status='OPEN' ORDER BY id"
            ).fetchall()]
    except Exception as exc:
        links_ok = False
        links = []
        errors.append({"source": "open_links", "error_type": type(exc).__name__})
    rows = []
    for link in links:
        tid = _s(core, link.get("broker_trade_id"))
        bt = by_id.get(tid, {})
        try:
            # Production's side-aware manager accepts exactly one link argument.
            metrics = dict(core._metals_xau_live_trade_metrics(dict(link)) or {})
        except Exception as exc:
            metrics = {"ok": False, "reason": f"{type(exc).__name__}: {exc}",
                       "metrics_error": f"{type(exc).__name__}: {exc}"}
        numeric_hold = _optional_number(core, metrics.get("hold_candles"))
        hold = (int(numeric_hold) if metrics.get("ok") is True
                and numeric_hold is not None and numeric_hold >= 0
                and numeric_hold.is_integer() else None)
        count_ok = hold is not None
        mature = hold >= 48 if hold is not None else None
        side = _s(core, metrics.get("side") or link.get("side")).lower()
        if side not in {"long", "short"}:
            units = _optional_number(core, bt.get("currentUnits"))
            side = ("short" if units is not None and units < 0 else
                    "long" if units is not None and units > 0 else "unknown")
        opened = _dt(core, bt.get("openTime") or link.get("broker_open_time_utc")
                     or link.get("opened_at_utc") or link.get("open_time"))
        age_h = None
        if opened:
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            age_h = max(0.0, (now - opened).total_seconds() / 3600.0)
        age_48h_plus = age_h >= 48.0 if age_h is not None else None
        def metric(name):
            return _optional_number(core, metrics.get(name)) if count_ok else None
        values = {k: metric(k) for k in ("current_price", "current_r", "mfe_r", "mae_r")}
        metrics_ok = count_ok and all(v is not None for v in values.values())
        metrics_ok = metrics_ok and values["current_price"] > 0
        # The legacy nested metrics payload also must remain JSON-safe.
        safe_metrics = {k: (None if isinstance(v, float) and not math.isfinite(v) else v)
                        for k, v in metrics.items()}
        rows.append({
            "trade_id": tid, "broker_trade_id": tid,
            "side": side, "age_hours": age_h,
            "hold_candles": hold, "minimum_hold_candles": 48,
            "mature_by_manager": mature,
            # Retain the legacy key, but use completed candles, not clock hours.
            "mature_48h": mature, "age_48h_plus": age_48h_plus,
            "maturity_mismatch": (age_48h_plus and not mature
                                  if age_48h_plus is not None and mature is not None else None),
            "policy": _s(core, link.get("active_exit_policy") or link.get("exit_policy")),
            "entry_price": _optional_number(core, link.get("entry_price") or bt.get("price")),
            **values,
            "broker_unrealized_pl": _optional_number(core, bt.get("unrealizedPL")),
            "broker_link_matched": bool(bt) if broker_ok else None,
            "metrics_ok": metrics_ok,
            "metrics_reason": (metrics.get("reason") or ("invalid_completed_candle_count"
                               if not count_ok else ("missing_manager_metrics" if not metrics_ok else None))),
            "manager_metrics": safe_metrics,
        })
    shorts = [r for r in rows if r["side"] == "short"]
    mature_shorts = [r for r in shorts if r["mature_by_manager"] is True]
    unknown = sum(r["mature_by_manager"] is None for r in rows)
    unknown_short = sum(r["mature_by_manager"] is None for r in shorts)
    population_matched = (len(rows) == len(by_id) and
                          {r["broker_trade_id"] for r in rows} == set(by_id)) if broker_ok and links_ok else None
    incomplete_metrics = sum(not r["metrics_ok"] for r in rows)
    unknown_side = sum(r["side"] == "unknown" for r in rows)
    complete = broker_ok and links_ok and population_matched and incomplete_metrics == 0 and unknown_side == 0
    def count_if_available(value):
        return value if links_ok else None
    return {
        "ok": bool(complete), "status": "COMPLETE" if complete else "INCOMPLETE",
        "scope": "READ_ONLY_LIVE_XAU_MANAGER_AUDIT", "version": VERSION,
        "execution_authority": False, "execution_mutated": False,
        "maturity_basis": "48_COMPLETED_1H_CANDLES", "minimum_hold_candles": 48,
        "note": "Clock age includes market closures; 48+ elapsed hours is not manager maturity. "
                "Counts are confirmed manager observations; unknowns are separately reported.",
        "broker_snapshot_ok": broker_ok, "open_links_ok": links_ok,
        "broker_population_matched": population_matched, "errors": errors,
        "open_count": count_if_available(len(rows)),
        "broker_open_count": len(by_id) if broker_ok else None,
        "long_count": count_if_available(sum(r["side"] == "long" for r in rows)),
        "short_count": count_if_available(len(shorts)),
        "manager_mature_count": count_if_available(sum(r["mature_by_manager"] is True for r in rows)),
        "mature_short_count": count_if_available(len(mature_shorts)),
        "mature_short_with_positive_mfe": count_if_available(
            sum(r["mfe_r"] is not None and r["mfe_r"] > 0 for r in mature_shorts)),
        "maturity_unknown_count": count_if_available(unknown),
        "metrics_incomplete_count": count_if_available(incomplete_metrics),
        "unknown_side_count": count_if_available(unknown_side),
        "short_maturity_unknown_count": count_if_available(unknown_short),
        "age_48h_plus_count": count_if_available(sum(r["age_48h_plus"] is True for r in rows)),
        "maturity_mismatch_count": count_if_available(sum(r["maturity_mismatch"] is True for r in rows)),
        "trades": rows, "time_utc": now.isoformat(),
    }


def install(core: Any, app: Any) -> Dict[str, Any]:
    if getattr(core, "_METALS_OBSERVABILITY_INSTALLED", False):
        return dict(getattr(core, "_METALS_OBSERVABILITY_STATUS", {}))

    def broker_snapshot() -> Dict[str, Any]:
        fn = getattr(core, "metals_xau_live_broker_snapshot", None)
        if not callable(fn):
            return {"ok": False, "error": "broker snapshot helper unavailable"}
        try:
            return dict(fn() or {})
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def manager_audit() -> Dict[str, Any]:
        return build_manager_audit(core)

    def lane_accounting() -> Dict[str, Any]:
        snap = broker_snapshot()
        by_id = {}
        for bt in snap.get("owned_open_trades") or []:
            if isinstance(bt, dict):
                tid = _s(core, bt.get("id") or bt.get("tradeID"))
                if tid:
                    by_id[tid] = bt
        lanes = {
            "long": {"open_count": 0, "open_upl_gbp": 0.0, "closed_count": 0, "realised_pl_gbp": 0.0},
            "short": {"open_count": 0, "open_upl_gbp": 0.0, "closed_count": 0, "realised_pl_gbp": 0.0},
        }
        links = []
        try:
            with core.get_conn() as conn:
                links = [dict(r) for r in conn.execute("SELECT * FROM metals_xau_live_trade_links ORDER BY id").fetchall()]
        except Exception:
            pass
        for link in links:
            tid = _s(core, link.get("broker_trade_id"))
            bt = by_id.get(tid, {})
            side = _s(core, link.get("side")).lower()
            if side not in lanes:
                side = "short" if _f(core, bt.get("currentUnits"), 0.0) < 0 else "long"
            status = _s(core, link.get("status")).upper()
            if status == "OPEN":
                lanes[side]["open_count"] += 1
                lanes[side]["open_upl_gbp"] += _f(core, bt.get("unrealizedPL"))
            else:
                lanes[side]["closed_count"] += 1
                lanes[side]["realised_pl_gbp"] += _f(core, link.get("realized_pl"))
        return {
            "ok": True,
            "scope": "LIVE_XAU_LONG_SHORT_LANE_SPLIT",
            "version": VERSION,
            "execution_authority": False,
            "note": "Lane realised P/L is trade-link realised P/L. Account financing remains in authoritative aggregate accounting to avoid allocating shared/non-trade cash flows incorrectly.",
            "lanes": lanes,
            "time_utc": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/analysis/live-xau-manager-audit")
    def _manager_audit_route():
        return manager_audit()

    @app.get("/analysis/live-xau-lane-accounting")
    def _lane_accounting_route():
        return lane_accounting()

    # Make the exact same read-only snapshots available to the existing health
    # loop and weekly exporter without duplicating maturity/accounting logic.
    core._METALS_XAU_MANAGER_AUDIT_SNAPSHOT = manager_audit
    core._METALS_XAU_LANE_ACCOUNTING_SNAPSHOT = lane_accounting

    # One startup reconciliation line makes the 48h dashboard-vs-manager mismatch
    # visible in Railway logs without changing manager eligibility or protection.
    try:
        audit = manager_audit()
        print(
            "METALS_XAU_MATURITY_AUDIT "
            f"open={audit.get('open_count')} long={audit.get('long_count')} short={audit.get('short_count')} "
            f"age48={audit.get('age_48h_plus_count')} manager48={audit.get('manager_mature_count')} "
            f"mismatch={audit.get('maturity_mismatch_count')}",
            flush=True,
        )
    except Exception as exc:
        print(f"METALS_XAU_MATURITY_AUDIT unavailable={type(exc).__name__}:{exc}", flush=True)

    status = {"installed": True, "version": VERSION, "read_only": True, "execution_authority": False}
    core._METALS_OBSERVABILITY_INSTALLED = True
    core._METALS_OBSERVABILITY_STATUS = status
    return status

