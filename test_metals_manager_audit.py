"""Regression coverage for the strictly read-only XAU diagnostic endpoints."""
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import ModuleType, SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch
import json
import sys

from metals_observability_patch import build_manager_audit, install

NOW = datetime(2026, 11, 30, 8, 17, tzinfo=timezone.utc)


class FakeApp:
    def __init__(self):
        self.routes = {}

    def get(self, path):
        def decorate(fn):
            self.routes[path] = fn
            return fn
        return decorate


class FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql):
        assert sql == "SELECT * FROM metals_xau_live_trade_links WHERE status='OPEN' ORDER BY id"
        return self

    def fetchall(self):
        return self.rows


class FakeCore:
    def __init__(self, items):
        self.links, self.broker_trades, self.metrics = [], [], {}
        self.broker_ok, self.db_ok = True, True
        self.metric_calls = []
        self.app = FakeApp()
        for tid, age, hold, side in items:
            opened = (NOW - timedelta(hours=age)).isoformat()
            self.links.append({"id": int(tid), "broker_trade_id": tid, "side": side,
                               "entry_price": 3633.61, "active_exit_policy": "MFE_GIVEBACK_25"
                               if side == "short" else "ATR2_CHANDELIER"})
            self.broker_trades.append({"id": tid, "openTime": opened,
                                       "currentUnits": "-0.1" if side == "short" else "0.1",
                                       "unrealizedPL": "-1.71", "price": "3633.61"})
            self.metrics[tid] = {"ok": True, "side": side, "hold_candles": hold,
                                 "current_price": 3655.0, "current_r": -0.28,
                                 "mfe_r": 0.22, "mae_r": -0.88}

    def get_conn(self):
        if not self.db_ok:
            raise RuntimeError("database read failed")
        return FakeConn(self.links)

    def metals_xau_live_broker_snapshot(self, *, include_account_summary=False):
        return {"ok": self.broker_ok, "owned_open_trades": self.broker_trades if self.broker_ok else []}

    # Deliberately matches the production function's single-argument signature.
    def _metals_xau_live_trade_metrics(self, link):
        tid = link["broker_trade_id"]
        self.metric_calls.append(tid)
        result = self.metrics[tid]
        if isinstance(result, Exception):
            raise result
        return dict(result)

    @staticmethod
    def safe_float(value):
        try:
            return float(value)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def safe_str(value):
        return "" if value is None else str(value)

    @staticmethod
    def parse_dt(value):
        return datetime.fromisoformat(value) if value else None


class AuditTests(TestCase):
    def check(self, core):
        out = build_manager_audit(core, now=NOW)
        # FastAPI cannot emit nonfinite JSON numbers.
        json.dumps(out, allow_nan=False)
        self.assertFalse(out["execution_authority"])
        self.assertFalse(out["execution_mutated"])
        return out

    def test_weekend_clock_age_is_not_maturity(self):
        core = FakeCore([("124124", 65, 14, "short"), ("124139", 61, 10, "short")])
        out = self.check(core)
        self.assertTrue(out["ok"])
        self.assertEqual(out["age_48h_plus_count"], 2)
        self.assertEqual(out["mature_short_count"], 0)
        self.assertEqual(out["maturity_mismatch_count"], 2)
        self.assertEqual(core.metric_calls, ["124124", "124139"])
        row = out["trades"][0]
        self.assertEqual(row["age_hours"], 65)
        self.assertEqual(row["hold_candles"], 14)
        self.assertFalse(row["mature_48h"])
        self.assertFalse(row["mature_by_manager"])
        self.assertEqual(row["mfe_r"], 0.22)
        self.assertEqual(row["current_r"], -0.28)
        self.assertEqual(row["broker_unrealized_pl"], -1.71)
        self.assertEqual(row["trade_id"], row["broker_trade_id"])

    def test_exact_48_candles_and_short_only_counts(self):
        core = FakeCore([("1", 80, 47, "short"), ("2", 81, 48, "short"),
                         ("3", 90, 49, "long"), ("4", 91, 50, "short")])
        core.metrics["4"]["mfe_r"] = 0.0
        out = self.check(core)
        self.assertTrue(out["ok"])
        self.assertEqual(out["manager_mature_count"], 3)
        self.assertEqual(out["mature_short_count"], 2)
        self.assertEqual(out["mature_short_with_positive_mfe"], 1)

    def test_zero_completed_candles_is_valid_not_missing(self):
        core = FakeCore([("1", 0.25, 0, "short")])
        out = self.check(core)
        self.assertTrue(out["ok"])
        self.assertEqual(out["trades"][0]["hold_candles"], 0)
        self.assertEqual(out["maturity_unknown_count"], 0)

    def test_manager_exception_cannot_become_false_maturity_or_zero_mfe(self):
        core = FakeCore([("1", 65, 14, "short")])
        core.metrics["1"] = TypeError("metrics failed")
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertEqual(out["maturity_unknown_count"], 1)
        self.assertIsNone(out["trades"][0]["hold_candles"])
        self.assertIsNone(out["trades"][0]["mature_48h"])
        self.assertIsNone(out["trades"][0]["mfe_r"])
        self.assertFalse(out["trades"][0]["metrics_ok"])
        self.assertIn("TypeError", out["trades"][0]["metrics_reason"])

    def test_failed_metric_reply_never_trusts_default_count(self):
        core = FakeCore([("1", 65, 0, "short")])
        core.metrics["1"] = {"ok": False, "reason": "missing_entry_price", "hold_candles": 0}
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["trades"][0]["hold_candles"])
        self.assertEqual(out["trades"][0]["metrics_reason"], "missing_entry_price")

    def test_invalid_candle_count_and_nonfinite_values(self):
        for bad in (None, -1, 48.5, float("nan"), float("inf"), True):
            with self.subTest(bad=bad):
                core = FakeCore([("1", 65, bad, "short")])
                out = self.check(core)
                self.assertFalse(out["ok"])
                self.assertIsNone(out["trades"][0]["hold_candles"])
                self.assertEqual(out["maturity_unknown_count"], 1)

    def test_mature_but_missing_mfe_is_incomplete_not_zero(self):
        core = FakeCore([("1", 70, 48, "short")])
        core.metrics["1"]["mfe_r"] = None
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertTrue(out["trades"][0]["mature_by_manager"])
        self.assertIsNone(out["trades"][0]["mfe_r"])
        self.assertEqual(out["metrics_incomplete_count"], 1)

    def test_broker_failure_and_db_failure_are_not_reported_as_flat(self):
        core = FakeCore([("1", 65, 14, "short")])
        core.broker_ok = False
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["broker_open_count"])
        self.assertIsNone(out["trades"][0]["broker_unrealized_pl"])
        core.broker_ok, core.db_ok = True, False
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["open_count"])
        self.assertIsNone(out["mature_short_count"])
        self.assertEqual(out["broker_open_count"], 1)

    def test_unlinked_broker_position_is_disclosed(self):
        core = FakeCore([("1", 65, 14, "short")])
        core.links = []
        out = self.check(core)
        self.assertFalse(out["ok"])
        self.assertFalse(out["broker_population_matched"])
        self.assertEqual(out["broker_open_count"], 1)

    def test_verified_flat_is_valid(self):
        out = self.check(FakeCore([]))
        self.assertTrue(out["ok"])
        self.assertEqual(out["open_count"], 0)
        self.assertEqual(out["manager_mature_count"], 0)

    def test_both_registered_routes_use_identical_read_only_result(self):
        core = FakeCore([("124124", 65, 14, "short")])
        base = ModuleType("metals_live_basket_entrypoint")
        base.core = core
        base.analysis = SimpleNamespace(app=core.app, _rewrite_dashboard_version=lambda body, ct: body)
        # Stubs only; importing the legacy wrapper must not hit real live services.
        base._reset_live_xau_protection_cycle = lambda _id: {"ok": True, "skipped": True}
        with patch.dict(sys.modules, {"metals_live_basket_entrypoint": base}):
            legacy = sys.modules.pop("metals_live_dashboard_v2", None)
            try:
                mod = import_module("metals_live_dashboard_v2")
                install(core, core.app)
                api = core.app.routes["/api/live-xau-manager-audit"]()
                analysis = core.app.routes["/analysis/live-xau-manager-audit"]()
                for result in (api, analysis):
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["mature_short_count"], 0)
                    self.assertEqual(result["trades"][0]["hold_candles"], 14)
                    self.assertEqual(result["trades"][0]["mfe_r"], 0.22)
                    self.assertFalse(result["execution_authority"])
                self.assertIn("Completed candles", mod._OBS_UI)
                self.assertIn("x===null", mod._OBS_UI)
            finally:
                sys.modules.pop("metals_live_dashboard_v2", None)
                if legacy is not None:
                    sys.modules["metals_live_dashboard_v2"] = legacy


if __name__ == "__main__":
    main()

