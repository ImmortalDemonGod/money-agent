"""Offline contract for new paper observations. No keys, network or historical fixtures."""
import datetime as dt
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import edge_pnl as edge
from rails import edge_events as events


class Broker:
    """Deterministic pages with tied timestamps and exclusive ID cursors."""
    def __init__(self):
        self.time = events.timestamp("2098-12-31T23:55:00Z")
        self.equity = "100000"
        self.account = "synthetic-private-account"
        self.positions = []
        self.open_orders = []
        self.orders = []
        self.fills = []
        self.calls = []

    def now(self):
        return self.time.isoformat()

    def advance(self, seconds=1):
        self.time += dt.timedelta(seconds=seconds)

    def complete(self, count):
        self.advance()
        for i in range(len(self.orders), count):
            oid = f"synthetic-order-{i}"
            common = {"symbol": "FIXTURE", "side": "buy", "qty": "1"}
            self.orders.append(dict(common, id=oid, status="filled", filled_qty="1",
                                    submitted_at=self.now()))
            self.fills.append(dict(common, id=f"activity::{i}", order_id=oid, price="2",
                                   type="fill", activity_type="FILL", transaction_time=self.now(),
                                   cum_qty="1", leaves_qty="0"))
        self.advance()

    def __call__(self, url, headers=None):
        path = urlsplit(url).path
        params = dict(parse_qsl(urlsplit(url).query))
        self.calls.append((path, params))
        if path == "/v2/account":
            return {"id": self.account, "equity": self.equity}
        if path == "/v2/positions":
            return self.positions
        if path == "/v2/orders" and params == {"status": "open", "limit": "1"}:
            return self.open_orders
        if "/stocks/" in path:
            return {"bars": [{"c": 100}]}
        if path == "/v2/orders":
            assert params["status"] == "all" and params["limit"] == "500"
            assert ("after" in params) != ("after_order_id" in params) and "until" not in params
            rows, token, size = self.orders, params.get("after_order_id"), 500
        elif path == "/v2/account/activities":
            assert params["activity_types"] == "FILL" and params["page_size"] == "100"
            assert params["after"] and params["until"]
            rows, token, size = self.fills, params.get("page_token"), 100
        else:
            raise AssertionError(path)
        assert params["direction"] == "asc"
        offset = 0 if token is None else 1 + [r["id"] for r in rows].index(token)
        return rows[offset:offset + size]


class Pages(unittest.TestCase):
    def setUp(self):
        self.b = Broker()
        self.start = self.b.now()

    def replay(self, get=None, previous=None):
        return events.replay(get or self.b, self.start, self.b.now(), previous)[0]

    def test_boundaries_ties_and_explicit_exhaustion(self):
        for n in (0, 99, 100, 101, 499, 500, 501, 600):
            with self.subTest(n=n):
                self.b.calls.clear()
                self.b.complete(n)
                s = self.replay()
                self.assertEqual((s["filled_orders"], s["fill_events"]), (n, n))
                self.assertEqual(s["order_pages"], (n + 499) // 500)
                self.assertEqual(s["fill_pages"], (n + 99) // 100)
                self.assertEqual(len(self.b.calls), s["order_pages"] + s["fill_pages"] + 2)
                if n:
                    self.assertEqual(self.b.calls[-1][1]["page_token"], self.b.fills[-1]["id"])
                    self.assertEqual(self.b.calls[s["order_pages"]][1]["after_order_id"],
                                     self.b.orders[-1]["id"])

    def test_short_page_and_reordered_ties(self):
        self.b.complete(4)
        first = self.replay(lambda url: self.b(url)[:1])
        self.b.orders.reverse()
        self.b.fills.reverse()
        self.assertEqual(first["history"], self.replay(previous=first)["history"])

    def test_duplicate_rows_and_conflicts(self):
        self.b.complete(2)
        self.b.fills.insert(0, self.b.fills[0].copy())
        self.b.orders.insert(0, self.b.orders[0].copy())
        self.assertEqual(self.replay()["filled_orders"], 2)
        self.b.fills[0]["price"] = "7"
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.replay()

    def test_partial_canceled_then_separate_completed_sample(self):
        self.b.complete(2)
        self.b.orders[0].update(status="canceled", filled_qty="0.4")
        self.b.fills[0].update(type="partial_fill", qty="0.4", cum_qty="0.4", leaves_qty="0.6")
        s = self.replay()
        self.assertEqual((s["fill_events"], s["partial_fill_events"], s["filled_orders"]), (2, 1, 1))

    def test_split_across_page_boundary(self):
        self.b.complete(100)
        last = self.b.fills[-1]
        self.b.fills.insert(99, dict(last, id="part::1", type="partial_fill",
                                     qty="0.3", cum_qty="0.3", leaves_qty="0.7"))
        last["qty"] = "0.7"
        s = self.replay()
        self.assertEqual((s["fill_events"], s["filled_orders"]), (101, 100))
        del self.b.fills[99]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.replay()

    def test_second_terminal_event_refused(self):
        self.b.complete(1)
        self.b.fills.append(dict(self.b.fills[0], id="other::1"))
        with self.assertRaises(ValueError):
            self.replay()

    def test_bad_or_missing_page(self):
        self.b.complete(102)
        for bad in (None, {}, [], self.b.fills[:100], self.b.fills, self.b.fills[101:]):
            with self.subTest(kind=type(bad)), self.assertRaises(ValueError):
                self.replay(lambda url: bad if "page_token" in url else self.b(url))

    def test_capped_pull_never_truncated(self):
        self.b.complete(100)
        with patch.object(events, "MAX_PAGES", 1):
            self.assertEqual(self.replay()["filled_orders"], 100)
            self.b.complete(101)
            with self.assertRaisesRegex(ValueError, "limit"):
                self.replay()
            self.b.complete(501)
            with self.assertRaisesRegex(ValueError, "limit"):
                self.replay()

    def test_execution_window_and_quantities(self):
        self.b.complete(1)
        for changes in ({"transaction_time": self.start}, {"transaction_time": "2100-01-01T00:00:00Z"},
                        {"transaction_time": "2098-12-31"}, {"price": "NaN"}, {"qty": "0"},
                        {"cum_qty": "2"}, {"leaves_qty": "1"}, {"type": "unknown"}):
            with self.subTest(changes=changes), patch.dict(self.b.fills[0], changes):
                with self.assertRaises(ValueError):
                    self.replay()


class Continuity(unittest.TestCase):
    registration = ("EDGE_ID: fixture\nMETRIC: excess_return_pct\nBAR: 0.05\nMIN_FILLED_ORDERS: 1\n"
                    "MAX_DRAWDOWN_USD: 25\nBENCHMARK: FIXTURE\nRESOLVE_BY: 2099-01-01T00:00:00Z\n"
                    "HYPOTHESIS: synthetic\nFALSIFIED_IF: synthetic\n")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"MONEY_AGENT_STATE": str(self.root / "state"),
                                      "ALPACA_PAPER_KEY_ID": "k", "ALPACA_PAPER_SECRET_KEY": "s",
                                      "LEDGER_MAX_AGE_S": "60"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.b = Broker()
        self.restart()
        self.assertEqual(self.observe()["verdict"], "PENDING")
        self.b.equity = "100100"
        self.b.complete(1)

    def restart(self):
        importlib.reload(edge.prereg)
        importlib.reload(edge)
        edge.EDGE = self.root / "ledger" / "edge.json"
        edge.RAW = edge.EDGE.parent / "raw"
        edge.EDGE_MANIFEST = edge.RAW / "EDGE_MANIFEST.sha256"
        edge._get = self.b
        edge._now = self.b.now
        edge.committed_registration = lambda: (self.registration, None)

    def observe(self, status=0):
        self.assertEqual(edge.main(), status)
        result = json.loads(edge.EDGE.read_text())
        self.assertIs(result["verified"], status == 0)
        if status:
            self.assertEqual(result["verdict"], "NONE")
            self.assertTrue(result["errors"])
        return result

    def test_restart_replay_and_private_storage(self):
        first = self.observe()
        self.assertEqual(first["verdict"], "VERIFIED_POSITIVE_EV")
        self.restart()
        self.b.advance()
        self.assertEqual(self.observe()["filled_orders_since_freeze"], 1)
        self.b.complete(2)
        self.assertEqual(self.observe()["filled_orders_since_freeze"], 2)
        for path in edge.EDGE.parent.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.b.account, path.read_text())
                self.assertNotIn("synthetic-order", path.read_text())

    def test_partial_to_complete(self):
        self.b.orders[0].update(status="partially_filled", filled_qty="0.3")
        self.b.fills[0].update(type="partial_fill", qty="0.3", cum_qty="0.3", leaves_qty="0.7")
        self.assertEqual(self.observe()["verdict"], "PENDING")
        self.restart()
        self.b.advance()
        self.b.orders[0].update(status="filled", filled_qty="1")
        self.b.fills.append(dict(self.b.fills[0], id="final::1", type="fill", qty="0.7",
                                 cum_qty="1", leaves_qty="0", transaction_time=self.b.now()))
        self.b.advance()
        self.assertEqual(self.observe()["filled_orders_since_freeze"], 1)

    def test_prior_event_removed_from_both_feeds(self):
        self.observe()
        self.b.advance()
        self.b.orders.clear()
        self.b.fills.clear()
        self.restart()
        self.observe(2)

    def test_event_rewrite(self):
        self.observe()
        self.b.advance()
        self.b.fills[0]["price"] = "9"
        self.observe(2)

    def test_incomplete_pull_stays_unverified_on_restart_and_expiry(self):
        self.b.complete(101)
        def fail(url, headers):
            if "page_token" in url:
                raise TimeoutError("private-cursor")
            return self.b(url)
        edge._get = fail
        self.assertNotIn("private-cursor", str(self.observe(2)))
        self.restart()
        self.b.advance()
        self.b.calls.clear()
        self.observe(2)
        self.b.advance(500)
        self.observe(2)
        self.assertFalse(self.b.calls)

    def test_crash_before_checkpoint(self):
        with patch.object(edge, "_get", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                edge.main()
        self.restart()
        self.observe(2)

    def test_gap_budget_is_frozen(self):
        self.b.advance(58)
        self.observe()
        os.environ["LEDGER_MAX_AGE_S"] = "900"
        self.b.advance(61)
        self.restart()
        self.observe(2)

    def test_gap_at_deadline_invalidates_stale_success(self):
        self.observe()
        self.b.advance(500)
        self.observe(2)

    def test_repeated_observation_time(self):
        self.observe()
        self.observe(2)

    def test_missing_private_pull(self):
        self.observe()
        next(edge.STATE_DIR.rglob("alpaca_fill_pages_*.json")).unlink()
        self.restart()
        self.b.advance()
        self.observe(2)

    def test_missing_manifest(self):
        edge.EDGE_MANIFEST.unlink()
        self.observe(2)

    def test_rolled_back_receipt(self):
        stale = edge.EDGE.read_bytes()
        self.observe()
        edge.EDGE.write_bytes(stale)
        self.b.advance()
        self.observe(2)

    def test_legacy_checkpoint_requires_reconciliation(self):
        runtime = json.loads(edge.RUNTIME.read_text())
        del next(iter(runtime["registrations"].values()))["evidence_id"]
        edge.RUNTIME.write_text(json.dumps(runtime))
        self.b.calls.clear()
        self.observe(2)
        self.assertFalse(self.b.calls)

    def test_changed_account(self):
        self.b.account = "changed"
        self.observe(2)

    def test_missing_freeze_does_not_reset(self):
        edge.FROZEN.unlink()
        self.observe(2)

    def test_modified_freeze(self):
        frozen = json.loads(edge.FROZEN.read_text())
        frozen["max_gap_s"] = 900
        edge.FROZEN.write_text(json.dumps(frozen))
        self.observe(2)

    def test_missing_both_private_files_does_not_reset(self):
        edge.FROZEN.unlink()
        edge.RUNTIME.unlink()
        self.observe(2)
        self.restart()
        self.observe(2)

    def test_baseline_exposure_refused(self):
        edge.prereg.clear("edge_registration")
        self.registration = self.registration.replace("fixture", "fresh")
        self.b.open_orders = [{}]
        self.observe(2)
        self.b.open_orders = []
        self.b.positions = [{}]
        self.observe(2)
        self.assertFalse(edge.FROZEN.exists())

    def test_expiry_idempotent_across_restart(self):
        self.b.advance(58)
        for _ in range(5):
            self.observe()
            self.b.advance(60)
        self.b.calls.clear()
        first = self.observe()
        self.assertTrue(first["cutoff_reached"])
        self.assertEqual(first["verdict"], "VERIFIED_POSITIVE_EV")
        self.restart()
        self.b.advance()
        self.assertEqual(first, self.observe())
        self.assertFalse(self.b.calls)

    def test_in_time_breach_during_late_replay_blocks_previous_pass(self):
        self.b.advance(58)
        for _ in range(4):
            self.observe()
            self.b.advance(60)
        self.b.equity = "99000"
        def slow(url, headers):
            if "/stocks/" in url:
                self.b.advance()
            return self.b(url)
        edge._get = slow
        self.observe(2)
        self.restart()
        self.observe(2)


if __name__ == "__main__":
    unittest.main()
