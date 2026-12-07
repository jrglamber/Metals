"""Download LIVE Metals cash evidence, not the old practice/research bundle.

Read-only and broker-scoped. XAU figures are from the local, broker-synced
XAU accounting epoch; XAG SHORT movements are independently attributed to
OANDA and retained privately by its existing cash auditor. Incomplete proof is
shown as INCOMPLETE with blank combined amounts, never zero or fabricated GBP.
"""
from __future__ import annotations

import csv
import io
import json
import math
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi.responses import Response

VERSION = "metals_live_analysis_zip_v2_2026_12_07"
SCOPE = "LIVE_XAU_LONG_SHORT_PLUS_LIVE_XAG_SHORT"
_LONDON = ZoneInfo("Europe/London")
_MAX_ROWS = 100000


def _dt(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            return None
        return d.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _cash(r):
    return round(float(r), 6)


def _xau_trade_ids(value):
    """Return broker trade IDs from an OANDA transaction fragment."""
    out = set()

    def walk(item):
        if isinstance(item, dict):
            for key, child in item.items():
                if str(key).lower() in {"tradeid", "trade_id"}:
                    if child is not None and str(child).strip():
                        out.add(str(child).strip())
                else:
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return out


def _csv(zf, name, rows, fields):
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({f: row.get(f) for f in fields})
    zf.writestr(name, out.getvalue())


def _day(d):
    return d.astimezone(_LONDON).date().isoformat()


def _week(d):
    local = d.astimezone(_LONDON).date()
    return (local - timedelta(days=local.weekday())).isoformat()


def _month(d):
    return d.astimezone(_LONDON).strftime("%Y-%m")


def _periods(xau, xag, xag_ok, fn):
    buckets = defaultdict(lambda: {
        "xau": 0.0, "xau_long": 0.0, "xau_short": 0.0, "xau_unattributed": 0.0,
        "xau_events": 0, "xau_long_events": 0, "xau_short_events": 0,
        "xau_unattributed_events": 0, "xag": 0.0, "xag_events": 0,
    })
    for row in xau:
        p = fn(_dt(row["transaction_time_utc"]))
        buckets[p]["xau"] += row["net_realized_gbp"]
        buckets[p]["xau_events"] += 1
        side = str(row.get("side_attribution") or "").upper()
        key = "xau_long" if side == "LONG" else "xau_short" if side == "SHORT" else "xau_unattributed"
        buckets[p][key] += row["net_realized_gbp"]
        buckets[p][key + "_events"] += 1
    if xag_ok:
        for row in xag:
            p = fn(_dt(row["transaction_time_utc"]))
            buckets[p]["xag"] += row["net_realized_gbp"]
            buckets[p]["xag_events"] += 1
    result = []
    for period, v in sorted(buckets.items()):
        result.append({
            "period_london": period,
            "xau_long_short_net_gbp": _cash(v["xau"]),
            "xau_long_net_gbp": _cash(v["xau_long"]),
            "xau_short_net_gbp": _cash(v["xau_short"]),
            "xau_unattributed_net_gbp": _cash(v["xau_unattributed"]),
            "xag_short_net_gbp": _cash(v["xag"]) if xag_ok else None,
            "combined_live_net_gbp": _cash(v["xau"] + v["xag"]) if xag_ok else None,
            "xau_cash_events": v["xau_events"],
            "xau_long_cash_events": v["xau_long_events"],
            "xau_short_cash_events": v["xau_short_events"],
            "xau_unattributed_cash_events": v["xau_unattributed_events"],
            "xag_cash_events": v["xag_events"] if xag_ok else None,
            "status": "XAU_EPOCH_PLUS_XAG_BROKER_AUDITED" if xag_ok else "INCOMPLETE_XAG_NOT_VERIFIED",
        })
    return result


def _limited_rows(conn, table, cols, order):
    # Only fixed, source-controlled identifiers; never interpolate user input.
    row = conn.execute("SELECT COUNT(*) AS n FROM " + table).fetchone()
    count = int(dict(row).get("n") if row is not None else 0)
    if count > _MAX_ROWS:
        raise ValueError(table + " exceeds safe full-history export cap; refusing truncated ledger")
    q = "SELECT " + cols + " FROM " + table + " ORDER BY " + order
    return [dict(r) for r in conn.execute(q).fetchall()]


def _link_records(core, table, fields):
    with core.get_conn() as conn:
        items = _limited_rows(conn, table, "*", "id ASC")
    records = []
    for row in items:
        record = {f: row.get(f) for f in fields}
        # The live link tables store the broker's authoritative open time as
        # broker_open_time_utc; the export's stable public column is
        # opened_at_utc. Map the source field instead of emitting blank cells.
        if not record.get("opened_at_utc"):
            record["opened_at_utc"] = row.get("broker_open_time_utc")
        records.append(record)
    return records


_BUDGET_BLOCK_FIELDS = [
    "recorded_at_utc", "raw_signal_id", "asset", "side", "reason",
    "proof_valid", "nav_gbp", "risk_used_gbp", "cap_gbp",
    "new_risk_buffered_gbp", "cap_pct_nav", "open_count",
]


def _budget_blocks(core, lane):
    """Read persisted NAV budget rejects. Never consult/write OANDA or alter orders.

    Both source tables already exist and are populated by the currently installed
    entry gates. Parse only allow-listed numerical proof, never raw audit JSON:
    the full raw JSON can include broker responses or other sensitive material.
    """
    if lane == "XAU":
        table = "metals_demo_execution_audit"
        columns = "created_at_utc,raw_signal_id,message,raw_json"
        where = "action='xau_nav_budget' AND status='BLOCKED' AND message='xau_nav_budget_exhausted'"
        instrument,side = "XAUUSD", "UNKNOWN_MATCH_VIA_SIGNAL"
    elif lane == "XAG":
        table = "metals_xag_live_execution_audit"
        columns = "created_at_utc,raw_signal_id,reason,raw_json"
        where = "action='entry_governance' AND status='BLOCKED' AND reason='xag_nav_risk_budget_exhausted'"
        instrument,side = "XAGUSD", "SHORT"
    else:
        raise ValueError("unexpected_budget_lane")
    with core.get_conn() as conn:
        c = conn.execute("SELECT COUNT(*) AS n FROM " + table + " WHERE " + where).fetchone()
        count = int(dict(c).get("n") or 0) if c else 0
        if count > _MAX_ROWS:
            raise ValueError("budget_reject_export_exceeds_safe_cap")
        items = [dict(row) for row in conn.execute(
            "SELECT " + columns + " FROM " + table + " WHERE " + where
            + " ORDER BY id ASC"
        ).fetchall()]
    out = []
    for item in items:
        raw = {}
        try:
            raw = json.loads(item.get("raw_json") or "{}")
            if not isinstance(raw, dict):
                raw = {}
            if lane == "XAU":
                raw = raw.get("response") or {}
        except (TypeError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        def safe(field):
            return _num(raw.get(field))
        newrisk = safe("new_risk_with_buffer_gbp") if lane == "XAU" else safe("candidate_risk_buffered_gbp")
        used = safe("risk_used_gbp") if lane == "XAU" else safe("current_risk_gbp")
        cap = safe("cap_gbp") if lane == "XAU" else safe("budget_gbp")
        nav = safe("nav_gbp")
        cap_pct = safe("cap_pct_nav")
        open_count = safe("open_xau") if lane == "XAU" else safe("open_xag")
        valid = all(v is not None and math.isfinite(v) for v in (used,cap,nav,newrisk,cap_pct))
        out.append({
            "recorded_at_utc": item.get("created_at_utc"),
            "raw_signal_id": item.get("raw_signal_id"),
            "asset": instrument, "side": side,
            "reason": item.get("message") if lane == "XAU" else item.get("reason"),
            "proof_valid": valid,
            "nav_gbp": nav if valid else None,
            "risk_used_gbp": used if valid else None,
            "cap_gbp": cap if valid else None,
            "new_risk_buffered_gbp": newrisk if valid else None,
            "cap_pct_nav": cap_pct if valid else None,
            "open_count": open_count if valid else None,
        })
    return out



_PROTECTION_FIELDS = [
    "recorded_at_utc", "asset", "side", "source_table", "source_event_id",
    "broker_trade_id", "link_id", "raw_signal_id", "event_kind",
    "policy", "policy_version", "hold_candles", "minimum_hold_candles",
    "current_r", "mfe_r", "mae_r", "mfe_floor_r", "eligible",
    "threshold_reached", "candidate_eligible", "candidate_reason", "decision", "reason",
    "candidate_stop_price",
    "current_stop_price", "current_price", "high_water_r", "giveback_pct",
    "stop_update_status", "close_queue_status", "fixed_48h_r", "audit_only",
]


_PROTECTION_HISTORY_DAYS = 40


def _protection_observations(core, now=None):
    """Export a sanitized protection audit window with systematic sampling.

    Large manager-review sources are sampled across the whole window rather
    than exporting only the newest rows. Non-HOLD decisions and applied/error
    stop or close outcomes are retained in addition to the systematic sample.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=_PROTECTION_HISTORY_DAYS)
    cutoff_text = cutoff.isoformat()
    out = []
    coverage = []
    link_maps = {}
    for asset, link_table in (
        ("XAU", "metals_xau_live_trade_links"),
        ("XAG", "metals_xag_live_trade_links"),
    ):
        try:
            links = _link_records(core, link_table, ["id", "broker_trade_id", "side", "current_stop_price", "stop_price"])
        except Exception:
            links = []
        link_maps[asset] = {
            str(row.get("id")): {
                "broker_trade_id": row.get("broker_trade_id"),
                "side": row.get("side"),
                "current_stop_price": row.get("current_stop_price") or row.get("stop_price"),
            }
            for row in links if row.get("id") is not None
        }

    sources = (
        ("XAU", "metals_protection_observation_audit", "xau_sparse_hourly", "recorded_at_utc"),
        ("XAU", "metals_xau_live_manager_reviews", "xau_live_manager_review", "created_at_utc"),
        ("XAG", "metals_xag_live_execution_audit", "xag_signal_review", "created_at_utc"),
    )
    for asset, table, source_kind, time_column in sources:
        try:
            with core.get_conn() as conn:
                count_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM " + table + " WHERE " + time_column + " >= ?",
                    (cutoff_text,),
                ).fetchone()
                count = int(dict(count_row).get("n") or 0) if count_row else 0

                if table == "metals_protection_observation_audit":
                    order = "recorded_at_utc ASC,event_key ASC"
                    raw_rows = [dict(row) for row in conn.execute(
                        "SELECT * FROM " + table + " WHERE " + time_column + " >= ? ORDER BY " + order,
                        (cutoff_text,),
                    ).fetchall()]
                    action_rows = 0
                    stride = 1
                elif count <= _MAX_ROWS:
                    order = "created_at_utc ASC,id ASC"
                    raw_rows = [dict(row) for row in conn.execute(
                        "SELECT * FROM " + table + " WHERE " + time_column + " >= ? ORDER BY " + order,
                        (cutoff_text,),
                    ).fetchall()]
                    action_rows = count
                    stride = 1
                    selected_count = len(raw_rows)
                else:
                    # Keep every explicit decision/action outcome and add a
                    # deterministic ID-stride sample across the entire window.
                    action_predicate = (
                        "(COALESCE(decision,'') NOT IN ('','HOLD_MIN_48') "
                        "OR (COALESCE(stop_update_status,'') NOT IN ('','NO_UPDATE') "
                        "AND COALESCE(stop_update_status,'') NOT LIKE 'SUPPRESSED_%') "
                        "OR (COALESCE(close_queue_status,'') NOT IN ('','NO_UPDATE') "
                        "AND COALESCE(close_queue_status,'') NOT LIKE 'SUPPRESSED_%'))"
                    )
                    action_count_row = conn.execute(
                        "SELECT COUNT(*) AS n FROM " + table + " WHERE " + time_column +
                        " >= ? AND " + action_predicate, (cutoff_text,),
                    ).fetchone()
                    action_rows = int(dict(action_count_row).get("n") or 0) if action_count_row else 0
                    sample_slots = max(1, _MAX_ROWS - min(action_rows, _MAX_ROWS))
                    stride = max(1, int(math.ceil(count / sample_slots)))
                    selected_where = "(id % ? = 0 OR " + action_predicate + ")"
                    selected_count_row = conn.execute(
                        "SELECT COUNT(*) AS n FROM " + table + " WHERE " + time_column +
                        " >= ? AND " + selected_where,
                        (cutoff_text, stride),
                    ).fetchone()
                    selected_count = int(dict(selected_count_row).get("n") or 0) if selected_count_row else 0
                    raw_rows = [dict(row) for row in conn.execute(
                        "SELECT * FROM " + table + " WHERE " + time_column +
                        " >= ? AND " + selected_where +
                        " ORDER BY created_at_utc ASC,id ASC LIMIT ?",
                        (cutoff_text, stride, _MAX_ROWS),
                    ).fetchall()]

            truncated = count > len(raw_rows)
            critical_rows_preserved = (table != "metals_xau_live_manager_reviews" or
                                      (action_rows <= _MAX_ROWS and selected_count <= _MAX_ROWS))
            matched = 0
            for row in raw_rows:
                if table == "metals_xag_live_execution_audit" and str(row.get("action") or "") != "protection_observation":
                    continue
                payload_key = "payload_json" if table == "metals_protection_observation_audit" else "raw_json"
                try:
                    payload = json.loads(row.get(payload_key) or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
                decision_data = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
                stop_data = payload.get("stop") if isinstance(payload.get("stop"), dict) else {}
                link = link_maps.get(asset, {}).get(str(row.get("link_id")), {})
                decision = decision_data.get("decision") or row.get("decision") or row.get("action")
                reason = decision_data.get("reason") or row.get("reason")
                hold = row.get("hold_candles")
                if hold is None:
                    hold = metrics.get("hold_candles")
                policy = (row.get("policy") or metrics.get("active_exit_policy")
                          or decision_data.get("active_exit_policy"))
                minimum_hold = row.get("minimum_hold_candles") or metrics.get("minimum_hold_candles")
                if minimum_hold is None and policy:
                    minimum_hold = 48
                explicit_eligible = payload.get("eligible", decision_data.get("eligible"))
                if explicit_eligible is None and hold is not None and minimum_hold is not None:
                    try:
                        explicit_eligible = int(hold) >= int(minimum_hold)
                    except (TypeError, ValueError):
                        explicit_eligible = None
                threshold_reached = payload.get("threshold_reached", decision_data.get("threshold_reached"))
                if threshold_reached is None and "mfe25" in str(reason).lower() and "floor reached" in str(reason).lower():
                    threshold_reached = True

                event = {
                    "recorded_at_utc": row.get("recorded_at_utc") or row.get("created_at_utc"),
                    "asset": asset,
                    "side": row.get("side") or link.get("side"),
                    "source_table": table,
                    "source_event_id": row.get("event_key") or row.get("id"),
                    "broker_trade_id": row.get("broker_trade_id") or link.get("broker_trade_id"),
                    "link_id": row.get("link_id"), "raw_signal_id": row.get("raw_signal_id"),
                    "event_kind": row.get("event_kind") or row.get("action") or decision or row.get("stop_update_status"),
                    "policy": policy,
                    "policy_version": row.get("policy_version") or metrics.get("active_exit_policy_version"),
                    "hold_candles": hold,
                    "minimum_hold_candles": minimum_hold,
                    "current_r": row.get("current_r") if row.get("current_r") is not None else metrics.get("current_r"),
                    "mfe_r": row.get("mfe_r") if row.get("mfe_r") is not None else metrics.get("mfe_r"),
                    "mae_r": row.get("mae_r") if row.get("mae_r") is not None else metrics.get("mae_r"),
                    "mfe_floor_r": row.get("mfe_floor_r") if row.get("mfe_floor_r") is not None else decision_data.get("mfe_floor_r", metrics.get("mfe_floor_r")),
                    "eligible": explicit_eligible,
                    "threshold_reached": threshold_reached,
                    "candidate_eligible": payload.get("candidate_eligible", decision_data.get("candidate_eligible")),
                    "candidate_reason": payload.get("candidate_reason", decision_data.get("candidate_reason")),
                    "decision": decision,
                    "reason": reason,
                    "candidate_stop_price": stop_data.get("stop_price") or stop_data.get("candidate_stop_price") or row.get("proposed_stop_price"),
                    "current_stop_price": stop_data.get("current_stop_price") or metrics.get("current_stop_price") or link.get("current_stop_price"),
                    "current_price": row.get("current_price") if row.get("current_price") is not None else metrics.get("current_price"),
                    "high_water_r": row.get("high_water_r") if row.get("high_water_r") is not None else metrics.get("high_water_r"),
                    "giveback_pct": row.get("giveback_pct") if row.get("giveback_pct") is not None else metrics.get("giveback_pct"),
                    "stop_update_status": stop_data.get("status") or row.get("stop_update_status"),
                    "close_queue_status": row.get("close_queue_status"),
                    "fixed_48h_r": row.get("fixed_48h_r") if row.get("fixed_48h_r") is not None else metrics.get("fixed_48h_r"),
                    "audit_only": True,
                }
                out.append(event)
                matched += 1

            sampling_method = "systematic_id_stride_plus_all_action_rows" if stride > 1 else "complete_window"
            coverage.append({
                "asset": asset, "source_table": table, "capture_style": source_kind,
                "history_start_utc": cutoff_text, "history_days": _PROTECTION_HISTORY_DAYS,
                "source_rows": count, "exported_source_rows": len(raw_rows),
                "action_rows_in_window": action_rows,
                "protection_observation_rows": matched,
                "sampling_method": sampling_method, "sampling_stride": stride,
                "status": ("SAMPLED_WINDOW" if truncated and critical_rows_preserved else
                           "PARTIAL_ACTION_ROW_CAP" if truncated else
                           "AVAILABLE" if matched else "NO_OBSERVATION_ROWS_YET"),
                "critical_rows_preserved": critical_rows_preserved,
                "selected_source_rows": selected_count if table == "metals_xau_live_manager_reviews" and count > _MAX_ROWS else len(raw_rows),
                "truncated": truncated, "row_limit": _MAX_ROWS,
                "execution_authority": False,
            })
        except Exception as exc:
            coverage.append({
                "asset": asset, "source_table": table, "capture_style": source_kind,
                "history_start_utc": cutoff_text, "history_days": _PROTECTION_HISTORY_DAYS,
                "source_rows": None, "exported_source_rows": 0,
                "protection_observation_rows": 0,
                "status": "SOURCE_UNAVAILABLE", "reason_type": type(exc).__name__,
                "reason": str(exc)[:240], "execution_authority": False,
            })
    coverage.extend([
        {"asset": "XAU/XAG", "protection": "MFE25", "status": "LIVE_POLICY_OBSERVATION_CAPTURE_ENABLED",
         "interpretation": "New audit rows record eligibility, MFE/current R, floor and decision; historical backfill is unavailable."},
        {"asset": "XAU/XAG", "protection": "EARLY_2R", "status": "NO_DEDICATED_LIVE_ACTIVATION_AUDIT",
         "interpretation": "Manager reviews expose per-trade MFE/current R and stop/close outcomes, but not the early-2R threshold evaluation; absence is not evidence of non-activation. Keep challenger research-only."},
        {"asset": "XAU/XAG", "protection": "GRADUATED_BASKET_DEFENCE", "status": "NO_DEDICATED_LIVE_ACTIVATION_AUDIT",
         "interpretation": "No basket-level arming, trigger, stop, or effectiveness event is persisted; absence is not evidence of non-activation. Keep challenger research-only."},
    ])
    return out, coverage


def build_bundle(core, xag_reader=None, now=None):
    now = now or datetime.now(timezone.utc)
    if xag_reader is None:
        from metals_xag_transaction_audit import export_verified_cash_events
        xag_reader = export_verified_cash_events

    xau = []
    invalid_xau = []
    try:
        xau_link_rows = _link_records(
            core, "metals_xau_live_trade_links", ["broker_trade_id", "side"])
    except Exception:
        xau_link_rows = []
    xau_side_by_trade_id = {
        str(row.get("broker_trade_id")): str(row.get("side") or "").upper()
        for row in xau_link_rows
        if row.get("broker_trade_id") and str(row.get("side") or "").upper() in {"LONG", "SHORT"}
    }
    with core.get_conn() as conn:
        try:
            source_rows = _limited_rows(
                conn, "metals_xau_live_broker_transactions",
                "transaction_id,transaction_time,transaction_type,instrument,pl_gbp,financing_gbp,net_realized_gbp,synced_at_utc,raw_json",
                "transaction_time ASC,transaction_id ASC",
            )
        except Exception as exc:
            # Older/testing schemas may predate the retained transaction payload.
            # They keep correct aggregate cash totals but cannot claim side attribution.
            try:
                source_rows = _limited_rows(
                    conn, "metals_xau_live_broker_transactions",
                    "transaction_id,transaction_time,transaction_type,instrument,pl_gbp,financing_gbp,net_realized_gbp,synced_at_utc",
                    "transaction_time ASC,transaction_id ASC",
                )
            except Exception:
                raise exc
        try:
            epoch_row = conn.execute("SELECT value FROM metals_xau_live_runtime_state WHERE key='accounting_epoch_utc'").fetchone()
            epoch = str(dict(epoch_row).get("value")) if epoch_row else None
            cursor_row = conn.execute("SELECT updated_at_utc FROM metals_xau_live_runtime_state WHERE key='broker_transaction_cursor'").fetchone()
            cursor_synced_at = str(dict(cursor_row).get("updated_at_utc")) if cursor_row else None
        except Exception:
            epoch = None
            cursor_synced_at = None
        try:
            combined_hwm = conn.execute(
                "SELECT started_at_utc,high_water_gbp,high_water_at_utc FROM metals_combined_live_pnl_observed_hwm WHERE id=1"
            ).fetchone()
            combined_hwm = dict(combined_hwm) if combined_hwm else None
        except Exception:
            combined_hwm = None
    for r in source_rows:
        d = _dt(r.get("transaction_time"))
        pl, fin, net = (_num(r.get(k)) for k in ("pl_gbp", "financing_gbp", "net_realized_gbp"))
        if (d is None or pl is None or fin is None or net is None
                or abs(pl + fin - net) > 0.02 or str(r.get("instrument")) != "XAU_USD"):
            invalid_xau.append(str(r.get("transaction_id")))
            continue
        try:
            raw_transaction = json.loads(r.get("raw_json") or "{}")
        except (TypeError, ValueError):
            raw_transaction = {}
        linked_trade_ids = sorted(
            trade_id for trade_id in _xau_trade_ids(raw_transaction)
            if trade_id in xau_side_by_trade_id
        )
        attributed_sides = {xau_side_by_trade_id[trade_id] for trade_id in linked_trade_ids}
        side_attribution = (
            next(iter(attributed_sides)) if len(attributed_sides) == 1
            else "MIXED" if len(attributed_sides) > 1
            else "UNATTRIBUTED"
        )
        xau.append({
            "transaction_id": r.get("transaction_id"),
            "transaction_time_utc": d.isoformat(), "transaction_type": r.get("transaction_type"),
            "instrument": "XAU_USD", "pl_gbp": _cash(pl),
            "financing_gbp": _cash(fin), "net_realized_gbp": _cash(net),
            "side_attribution": side_attribution,
            "linked_trade_ids": ";".join(linked_trade_ids),
            "synced_at_utc": r.get("synced_at_utc"), "source": "LIVE_XAU_BROKER_SYNC_LEDGER",
        })

    xag = []
    xag_proof = None
    xag_error = None
    try:
        out = xag_reader(core)
        xag_proof = out["proof"]
        for idx, r in enumerate(out["events"], start=1):
            date = _dt(r.get("transaction_time_utc"))
            amount = _num(r.get("net_realized_gbp"))
            if date is None or amount is None:
                raise ValueError("XAG audit cash event malformed")
            xag.append({
                "event_number": idx, "transaction_time_utc": date.isoformat(),
                "transaction_type": r.get("transaction_type"), "instrument": "XAG_USD",
                "net_realized_gbp": _cash(amount), "source": "XAG_SHORT_VERIFIED_OANDA_CASH_AUDIT",
            })
        expected = _num(xag_proof.get("realised_all_time_gbp"))
        if expected is None or abs(sum(z["net_realized_gbp"] for z in xag) - expected) > 0.02:
            raise ValueError("XAG events do not match full-history verified proof")
    except Exception as exc:
        xag_error = type(exc).__name__ + ": " + str(exc)
        xag, xag_proof = [], None

    cursor_dt = _dt(cursor_synced_at)
    cursor_age = (now-cursor_dt).total_seconds() if cursor_dt is not None else None
    xau_fresh = bool(cursor_age is not None and 0 <= cursor_age <= 900)
    xau_good = not invalid_xau and bool(epoch) and _dt(epoch) is not None and xau_fresh
    xag_good = xag_proof is not None
    complete = bool(xau_good and xag_good)
    net_xau = _cash(sum(r["net_realized_gbp"] for r in xau)) if xau_good else None
    net_xag = _cash(sum(r["net_realized_gbp"] for r in xag)) if xag_good else None
    all_total = _cash(net_xau + net_xag) if complete else None
    day_rows = _periods(xau,xag,xag_good,_day)
    week_rows = _periods(xau,xag,xag_good,_week)
    month_rows = _periods(xau,xag,xag_good,_month)
    current_day, current_week, current_month = _day(now), _week(now), _month(now)
    def current_value(records, period):
        row = next((r for r in records if r["period_london"] == period), None)
        return _cash(row["combined_live_net_gbp"] if row else 0) if complete else None

    manifest = {
        "version": VERSION, "generated_at_utc": now.isoformat(),
        "scope": SCOPE, "currency": "GBP", "reporting_timezone": "Europe/London",
        "status": "COMPLETE_FOR_RECORDED_XAU_EPOCH_AND_VERIFIED_XAG_HISTORY" if complete else "INCOMPLETE_DO_NOT_USE_COMBINED_TOTALS",
        "combined_cash_totals_available": complete,
        "broker_execution_authority": False, "live_trading_controls_changed": False,
        "xau": {"scope": "LIVE_XAU_LONG_PLUS_SHORT_AGGREGATE",
                "source": "metals_xau_live_broker_transactions (owned XAU broker transactions only)",
                "accounting_epoch_utc": epoch, "event_count": len(xau),
                "broker_cursor_last_synced_at_utc": cursor_synced_at,
                "broker_cursor_age_seconds": round(cursor_age,1) if cursor_age is not None else None,
                "transaction_sync_fresh_within_15_minutes": xau_fresh,
                "invalid_transaction_ids": invalid_xau[:25], "accounting_epoch_valid": xau_good,
                "all_time_since_epoch_gbp": net_xau,
                "historical_broker_backfill_before_epoch_verified": False,
                "per_side_long_vs_short_cash_attribution_verified": bool(
                    xau and all(row["side_attribution"] in {"LONG", "SHORT"} for row in xau)
                ),
                "direction_attribution": {
                    "status": ("COMPLETE" if xau and all(
                        row["side_attribution"] in {"LONG", "SHORT"} for row in xau
                    ) else "PARTIAL_OR_UNAVAILABLE"),
                    "trade_link_count": len(xau_link_rows),
                    "attributed_event_count": sum(
                        row["side_attribution"] in {"LONG", "SHORT"} for row in xau
                    ),
                    "unattributed_or_mixed_event_count": sum(
                        row["side_attribution"] not in {"LONG", "SHORT"} for row in xau
                    ),
                    "note": "Direction is joined from broker trade IDs embedded in broker transaction payloads to owned XAU live trade links; raw broker payloads are never exported."
                }},
        "xag": {"scope": "LIVE_XAG_SHORT_ONLY", "source": "OANDA broker audited cash events",
                "verified": xag_good, "audit_time_utc": (xag_proof or {}).get("time_utc"),
                "event_count": len(xag), "net_all_time_gbp": net_xag, "error": xag_error},
        "all_time_net_gbp": all_total,
        "this_week_net_gbp": current_value(week_rows,current_week),
        "this_month_net_gbp": current_value(month_rows,current_month),
        "today_net_gbp": current_value(day_rows,current_day),
        "combined_open_basket_hwm": combined_hwm,
        "combined_hwm_note": "Observed open P&L peak only; began on 16 November 2026, not a lifetime economic P&L series",
        "note": "XAU transaction series starts at the persisted live-accounting epoch, not automatically the first traded XAU. XAG is entirely separate from demo transactions. Open P&L is not mixed with realised GBP. Any missing proof leaves combined totals BLANK, never zero.",
    }

    zip_mem = io.BytesIO()
    with zipfile.ZipFile(zip_mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        _csv(zf,"live-xau-broker-cash-events.csv",xau,
             ["transaction_id","transaction_time_utc","transaction_type","instrument","pl_gbp","financing_gbp","net_realized_gbp","side_attribution","linked_trade_ids","synced_at_utc","source"])
        _csv(zf,"live-xag-short-broker-cash-events.csv",xag,
             ["event_number","transaction_time_utc","transaction_type","instrument","net_realized_gbp","source"])
        period_fields=["period_london","xau_long_short_net_gbp","xau_long_net_gbp","xau_short_net_gbp","xau_unattributed_net_gbp","xag_short_net_gbp","combined_live_net_gbp","xau_cash_events","xau_long_cash_events","xau_short_cash_events","xau_unattributed_cash_events","xag_cash_events","status"]
        _csv(zf,"live-metals-weekly-realised-gbp.csv",week_rows,period_fields)
        _csv(zf,"live-metals-monthly-realised-gbp.csv",month_rows,period_fields)
        _csv(zf,"live-metals-daily-realised-gbp.csv",day_rows,period_fields)
        link_fields=["broker_trade_id","side","status","opened_at_utc","closed_at_utc","realized_pl","financing","estimated_risk_amount","requested_risk_amount","close_reason"]
        for name,table in [("live-xau-trade-links.csv","metals_xau_live_trade_links"),
                           ("live-xag-short-trade-links.csv","metals_xag_live_trade_links")]:
            try:
                records = _link_records(core,table,link_fields)
                _csv(zf,name,records,link_fields)
            except Exception as exc:
                zf.writestr(name.replace(".csv","-unavailable.json"),json.dumps({"error_type":type(exc).__name__}))
        _csv(zf,"live-xau-hwm-events.csv",
             _optional_records(core,"metals_xau_live_hwm_events"),
             ["created_at_utc","observed_at_utc","event_type","open_count","current_gbp","current_r","high_water_gbp","high_water_r","source"])
        _csv(zf,"live-xau-harvest-events.csv",
             _optional_records(core,"metals_xau_live_harvest_events"),
             ["created_at_utc","cycle_id","threshold_r","status","broker_trade_id","expected_upl_gbp","realized_pl_gbp","reason"])
        # Research-only entry-admission evidence, collected from existing
        # persisted gate audits. Never changes strategies or broker settings.
        budget_meta = {}
        for lane, name in [
            ("XAU", "live-xau-nav-budget-blocks.csv"),
            ("XAG", "live-xag-nav-budget-blocks.csv"),
        ]:
            try:
                blocks = _budget_blocks(core, lane)
                _csv(zf, name, blocks, _BUDGET_BLOCK_FIELDS)
                budget_meta[lane] = {
                    "status": "COMPLETE_FROM_RECORDED_AUDIT",
                    "count": len(blocks), "with_valid_proof": sum(
                        bool(row["proof_valid"]) for row in blocks),
                    "first_recorded_at_utc": blocks[0]["recorded_at_utc"] if blocks else None,
                    "last_recorded_at_utc": blocks[-1]["recorded_at_utc"] if blocks else None,
                }
            except Exception as exc:
                zf.writestr(name.replace(".csv", "-unavailable.json"),
                    json.dumps({"reason_type": type(exc).__name__, "records_not_exported": True}))
                budget_meta[lane] = {"status": "UNAVAILABLE",
                    "reason_type": type(exc).__name__}
        manifest["budget_block_research"] = {
            "scope": "ACTUAL_LIVE_NAV_GATE_REJECTIONS_ONLY",
            "generated_at_utc": now.isoformat(),
            "shadow_only": True, "broker_order_writes": False,
            "admission_or_management_logic_changed": False,
            "xau_side_requires_directional_signal_join": True,
            "lanes": budget_meta,
            "notes": "Historical rejects are only as complete as persisted audit records. "
                     "Rejected trades have no broker P&L. Join by raw_signal_id and "
                     "asset/direction to prospective research outcomes; no actual "
                     "counterfactual execution is claimed.",
        }
        # Forward-only research recorder: timestamped economic-equity path and
        # all underlying LIVE broker marks, independent of demo history.
        # A failed/empty capture is explicitly disclosed, never silently
        # replaced by reconstructed or fabricated historical values.
        forward_fields=[
            "sampled_at_utc","source_generated_at_utc","status","reason",
            "xau_open_count","xag_open_count","total_open_count",
            "xag_campaign_epoch_utc","xag_campaign_entries","xag_open_r",
            "xag_banked_r_proxy","xag_funding_r_proxy","xag_funding_status",
            "xau_verified_since_epoch_gbp","xag_verified_lifetime_gbp",
            "combined_realised_since_epochs_gbp","combined_open_pnl_gbp",
            "family_campaign_id","family_bootstrap_partial",
            "family_baseline_realised_gbp","realised_since_family_baseline_gbp",
            "economic_equity_gbp","economic_high_water_gbp",
            "economic_giveback_gbp","mark_to_market_complete",
            "broker_population_matched","cash_broker_verified",
            "position_marks_json","execution_authority"
        ]
        try:
            from metals_forward_economic_capture import export_rows,VERSION as forward_version
            forward = export_rows(core)
            _csv(zf,"live-metals-forward-economic-equity.csv",forward,forward_fields)
            manifest["forward_capture"]={
                "version":forward_version,
                "scope":"LIVE_METALS_FORWARD_SINCE_CAPTURE_DEPLOYMENT",
                "status":"ACTIVE_WITH_COMPLETE_SAMPLES" if any(
                    r.get("status")=="COMPLETE" for r in forward
                ) else "NO_COMPLETE_SAMPLES_YET",
                "sample_count":len(forward),
                "complete_count":sum(r.get("status")=="COMPLETE" for r in forward),
                "first_sample_utc":forward[0].get("sampled_at_utc") if forward else None,
                "last_sample_utc":forward[-1].get("sampled_at_utc") if forward else None,
                "captures_broker_marks_as_json":True,
                "xag_banked_r_is_proxy_excluding_unattributed_financing":True,
                "prior_history_backfilled":False,
                "execution_authority":False,
            }
        except Exception as exc:
            zf.writestr("live-metals-forward-economic-equity-unavailable.json",
                json.dumps({"status":"UNAVAILABLE","reason_type":type(exc).__name__,
                    "prior_history_backfilled":False,"execution_authority":False}))
            manifest["forward_capture"]={
                "status":"UNAVAILABLE","reason_type":type(exc).__name__,
                "prior_history_backfilled":False,"execution_authority":False}
        # Forward-only basket-full early MFE25 shadow, never broker fills.
        try:
            from metals_basket_full_early_exit_shadow import (
                export_rows as _basket_shadow_export, VERSION as _basket_shadow_version)
            shadow = _basket_shadow_export(core)
            shadow_sample_fields = [
                "id","sampled_at_utc","asset","status","reason",
                "broker_risk_used_gbp","broker_risk_cap_gbp","nav_gbp",
                "broker_open_count","budget_full","young_short_count",
                "legacy_young_excluded","execution_authority"]
            shadow_trade_fields = [
                "asset","broker_trade_id","policy","first_seen_utc",
                "opened_at_utc","last_observed_utc","observed_mfe_r",
                "armed_at_utc","armed_mfe_r","early_exit_at_utc",
                "early_exit_observed_r","early_exit_mark_gbp",
                "actual_broker_close_at_utc","actual_gross_realised_gbp",
                "last_status","notes","execution_authority"]
            _csv(zf,"live-metals-basket-full-shadow-budget.csv",
                 shadow["budget"],shadow_sample_fields)
            _csv(zf,"live-metals-basket-full-shadow-trades.csv",
                 shadow["trades"],shadow_trade_fields)
            manifest["basket_full_early_exit_shadow"] = {
                "version":_basket_shadow_version,
                "status":"COLLECTING" if shadow["budget"] else "NO_FORWARD_SAMPLES_YET",
                "sample_count":len(shadow["budget"]),
                "trade_policy_rows":len(shadow["trades"]),
                "scope":"XAU_SHORT_AND_XAG_SHORT;XAU_LONG_ATR2_NOT_MODELLED",
                "hypothetical_policies":["ANY_POSITIVE","MFE_1R",
                                         "MFE_1R_12H","MFE_2R"],
                "requires_actual_broker_budget":True,
                "uses_only_existing_confirmed_live_positions":True,
                "not_full_path_or_broker_fill_backtest":True,
                "no_backfill_pre_deployment":True,
                "execution_authority":False,"broker_order_writes":False,
                "live_entry_stop_exit_unchanged":True,
            }
        except Exception as exc:
            zf.writestr("live-metals-basket-full-shadow-unavailable.json",
                json.dumps({"status":"UNAVAILABLE",
                            "error_type":type(exc).__name__,
                            "execution_authority":False}))
            manifest["basket_full_early_exit_shadow"] = {
                "status":"UNAVAILABLE","error_type":type(exc).__name__,
                "execution_authority":False}
        # Observed-entry contraction research derived from existing snapshots.
        # No live worker, broker requests, trade hooks or extra persistence.
        try:
            from metals_contraction_entry_research import (
                analyse, summarize, FIELDS, SUMMARY_FIELDS, VERSION as contraction_version)
            from metals_forward_economic_capture import export_rows as contraction_marks
            links = {asset:_link_records(core,table,link_fields)
                     for asset,table in (("XAU","metals_xau_live_trade_links"),
                                         ("XAG","metals_xag_live_trade_links"))}
            contraction = analyse(contraction_marks(core),links)
            _csv(zf,"live-metals-contraction-entry-challengers.csv",contraction,FIELDS)
            _csv(zf,"live-metals-contraction-entry-summary.csv",summarize(contraction),SUMMARY_FIELDS)
            manifest["contraction_entry_research"] = {
                "version":contraction_version,"status":"AVAILABLE" if contraction else "NO_OBSERVED_ENTRIES",
                "entries":len(contraction),"scope":"ACTUAL_LIVE_ENTRIES_ONLY",
                "significant_giveback_fraction":0.25,"peak_window_hours":3,
                "protective_release_window_hours":1,"maximum_sample_gap_seconds":900,
                "unknown_is_not_block_or_allow":True,"realised_basis":"GROSS_TRADE_LINK",
                "protective_release_is_observed_proxy_not_causal_budget_attribution":True,
                "not_full_portfolio_replay":True,"execution_authority":False,
                "broker_order_writes":False}
        except Exception as exc:
            manifest["contraction_entry_research"] = {
                "status":"UNAVAILABLE","reason_type":type(exc).__name__,
                "execution_authority":False}
            zf.writestr("live-metals-contraction-entry-unavailable.json",
                json.dumps(manifest["contraction_entry_research"]))
        # Persisted live manager observations are exported as a sanitized
        # research audit. Early 2R and graduated defence remain research-only
        # unless their own explicit activation records exist.
        try:
            protection_rows, protection_coverage = _protection_observations(core, now=now)
            _csv(zf, "live-metals-protection-observations.csv",
                 protection_rows, _PROTECTION_FIELDS)
            zf.writestr("live-metals-protection-coverage.json",
                        json.dumps(protection_coverage, indent=2, default=str))
            manifest["protection_observation_audit"] = {
                "version": "metals_protection_observation_export_v2_2026_12_07",
                "rows": len(protection_rows), "coverage": protection_coverage,
                "execution_authority": False, "broker_order_writes": False,
                "historical_backfill": False,
            }
        except Exception as exc:
            manifest["protection_observation_audit"] = {
                "status": "UNAVAILABLE", "reason_type": type(exc).__name__,
                "execution_authority": False,
            }
            zf.writestr("live-metals-protection-audit-unavailable.json",
                        json.dumps(manifest["protection_observation_audit"]))
        zf.writestr("manifest.json",json.dumps(manifest,indent=2,default=str))
        zf.writestr("README.txt",("LIVE Metals analysis, not practice/demo. UTC events bucketed into Europe/London dates.\n"
          "XAU source = broker-synced XAU transaction ledger since its accounting epoch; verify separately before treating as independently complete lifetime history.\n"
          "XAG source = independently verified short-only OANDA cash attribution, including daily financing and fees.\n"
          "Partial/missing XAG cash proof -> BLANK combined amounts, NOT zero.\n"
          "Forward economic-equity samples begin only when the research recorder is installed; no backfilled live portfolio history.\n"
          "XAG campaign funding R is explicitly a trade-link proxy, which excludes unallocated broker financing.\n"
          "Position marks for future counterfactual replays are JSON within the forward-equity CSV.\n"
          "No live order placement, exits, stake sizing, or other trading changes.\n"))
    return zip_mem.getvalue(), manifest


def _optional_records(core, table):
    with core.get_conn() as conn:
        return _limited_rows(conn,table,"*","id ASC")


def install(app, core, prioritize):
    """Late read-only route must precede the pre-existing mounted legacy app."""
    def live_export():
        payload, _ = build_bundle(core)
        return Response(payload,media_type="application/zip",headers={
            "Content-Disposition":'attachment; filename="metals-live-analysis.zip"',
            "Cache-Control":"no-store"})
    app.add_api_route("/export/metals-live-analysis.zip",live_export,methods=["GET"],include_in_schema=False)
    status=prioritize(app,"/export/metals-live-analysis.zip",live_export)
    return {"installed":True,"version":VERSION,"route":status,"scope":SCOPE,
            "execution_authority":False,"replaces_old_demo_analysis_button":True}