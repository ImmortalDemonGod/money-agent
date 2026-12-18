"""Synthetic end-to-end tests for private retention, automatic release and offline review."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_edge_events import Broker, edge
from test_paper_receipt import REG, keypair, receipt
from rails import paper_archive as archive
from rails.paper_simulator import PaperSimulator

SIM_REG = (REG + "PAPER_MODEL: offline-v1\nPAPER_FEE_USD_PER_FILL: 1.00\n"
           "PAPER_SLIPPAGE_BPS: 20\nPAPER_BORROW_BPS_PER_YEAR: 0\n")


def _feed(broker, view):
    broker.equity, broker.positions = view["equity"], view["positions"]
    broker.orders, broker.fills = view["orders"], view["fills"]


def _resume_verifier(state, ledger, broker):
    """Restart both components from disk with only synthetic prices and time."""
    edge.prereg.STATE_DIR = edge.STATE_DIR = state
    edge.FROZEN, edge.RUNTIME = state / "edge_registration.json", state / "edge_runtime.json"
    edge.EDGE, edge.RAW = ledger / "edge.json", ledger / "raw"
    edge.EDGE_MANIFEST = edge.RAW / "EDGE_MANIFEST.sha256"
    edge._get, edge._now = broker, broker.now
    edge.committed_registration = lambda: (SIM_REG, None)
    sim = PaperSimulator(state, edge.EDGE, SIM_REG)
    _feed(broker, sim.record("mark", broker.now(), reference="1100"))
    if edge.main() != 0:
        raise AssertionError("offline restart failed")
    sim.sync()
    broker.advance()
    try:
        sim.record("fill", broker.now(), reference="1100", side="buy", quantity=1)
    except PermissionError:
        return
    raise AssertionError("recovered simulation allowed another fill")


class SignedFixture(unittest.TestCase):
    registration = REG

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.state = root / "private"
        self.state.mkdir(mode=0o700)
        self.key = self.state / "verifier_signing_key"
        self.public = keypair(self.key)
        self.trust = root / "trusted"
        self.trust.mkdir()
        shutil.copyfile(self.public, self.trust / "verifier.pub")
        self.ledger = root / "ledger"
        self.b = Broker()
        for mock in (
            patch.dict(os.environ, {"ALPACA_PAPER_KEY_ID": "k", "ALPACA_PAPER_SECRET_KEY": "s",
                                     "LEDGER_MAX_AGE_S": "180"}, clear=True),
            patch.object(edge.prereg, "STATE_DIR", self.state),
            patch.multiple(edge, STATE_DIR=self.state, FROZEN=self.state / "edge_registration.json",
                           RUNTIME=self.state / "edge_runtime.json", EDGE=self.ledger / "edge.json",
                           RAW=self.ledger / "raw", EDGE_MANIFEST=self.ledger / "raw" / "EDGE_MANIFEST.sha256",
                           _get=self.b, _now=self.b.now, committed_registration=lambda: (self.registration, None)),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.first = self.observe()
        self.root = self.state / "paper-history" / json.loads(edge.FROZEN.read_bytes())["evidence_id"]
        self.history = self.root / "history"
        self.bundle = self.root / "closeout" / "receipt.json"

    def observe(self, expected=0):
        self.assertEqual(edge.main(), expected)
        result = json.loads(edge.EDGE.read_bytes())
        self.assertIs(result["verified"], expected == 0)
        return result

    def runtime(self):
        return next(iter(json.loads(edge.RUNTIME.read_bytes())["registrations"].values()))

    def on_time(self, breach=False):
        self.b.complete(1)
        self.b.advance(148)
        self.b.equity = "99900" if breach else "100100"
        self.observe()
        self.b.advance(150)
        self.b.equity = "100200"
        return self.observe()

    def close(self, expected=0):
        self.b.advance()
        self.b.calls.clear()
        result = self.observe(expected)
        self.assertFalse(self.b.calls)
        return result

    def pins(self, result):
        self.pinned = dict(revision=result["source_revision"],
                           registration=result["registration"]["sha256"],
                           tip=result["receipt_sha256"])
        (self.trust / "pins.json").write_bytes(receipt.canonical(self.pinned))
        os.environ.update(PAPER_REVIEW_TRUST_DIR=str(self.trust), PAPER_REVIEW_BUNDLE=str(self.bundle))

    def simulator(self, create=False):
        open_book = PaperSimulator.create if create else PaperSimulator
        return open_book(self.state, edge.EDGE, self.registration)


class OfflineEntrypoint(SignedFixture):
    """The verifier owns genesis. Every later fixture action enters a fresh CLI process."""
    registration = SIM_REG

    def setUp(self):
        super().setUp()
        self.workspace = self.state.parent
        (self.workspace / "EDGE_REGISTRATION.md").write_bytes(self.registration.encode())
        self.book = self.simulator(create=True)
        self.trust_key = self.trust / "verifier.pub"
        self.original_key = self.trust_key.read_bytes()
        self.trust_key.unlink()  # reviewer handoff is deliberately delayed

    def request(self, data, code=0, args=("--offline-v1",)):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(edge.REPO / "bin" / "paper_offline.py"), *args],
            cwd=self.workspace, env={"TMPDIR": str(self.workspace)}, timeout=30,
            input=data if isinstance(data, bytes) else receipt.canonical(data), capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            self.assertEqual(result.stdout, b"")
            self.assertTrue(result.stderr.startswith(b"OFFLINE REJECTED:"))
            if code == 3:
                self.assertEqual(result.stderr, b"OFFLINE REJECTED: stop latched\n")
        else:
            self.assertEqual(result.stderr, b"")
            self.assertEqual(result.stdout, f"OFFLINE ACCEPTED {data['kind']}\n".encode())

    def test_restart_after_stop_delayed_review_and_closeout(self):
        b = self.b
        b.advance()
        order = dict(kind="fill", side="buy", quantity=1, reference="1000")
        self.request(dict(order, at=b.now()))
        _feed(b, self.book.snapshot())
        pending = self.observe()
        self.assertEqual(pending["verdict"], "PENDING")
        self.assertEqual(receipt.review_status(pending), "PROVISIONAL")
        b.advance()
        self.request(dict(kind="cancel", at=b.now(), side="sell", quantity=1))
        b.advance(148)
        self.request(dict(kind="mark", at=b.now(), reference="977"))
        _feed(b, self.book.snapshot())
        self.assertEqual(self.observe()["verdict"], "FALSIFIED")

        # The first attempt discovers the breach. The next processes reopen
        # the latched book. Both sides and the zero-fill action must refuse.
        b.advance()
        before = self.book.snapshot()
        self.request(dict(order, at=b.now()), 3)
        self.request(dict(order, at=b.now(), side="sell"), 3)
        self.request(dict(kind="cancel", at=b.now(), side="buy", quantity=1), 3)
        self.request(dict(order, at=b.now(), kind="mark"), 2)
        self.assertEqual(self.book.snapshot(), before)

        b.advance(139)
        self.request(dict(kind="mark", at=b.now(), reference="1100"))
        _feed(b, self.book.snapshot())
        recovered = self.observe()
        self.assertEqual((recovered["paper_pnl_usd"], recovered["verdict"]), (97, "FALSIFIED"))
        b.advance()
        self.request(dict(order, at=b.now()), 3)
        self.assertEqual(self.book.snapshot()["fills"], before["fills"])
        b.advance(9)
        closed = self.close()
        self.request({"kind": "sync"})
        self.request(dict(kind="mark", at=b.now(), reference="1100"), 2)
        self.assertEqual(closed["filled_orders_since_freeze"], 1)
        self.assertEqual(receipt.review_status(closed), "PROVISIONAL")
        self.trust_key.write_bytes(self.original_key)
        self.pins(closed)
        self.assertEqual(receipt.review_status(closed), "VERIFIED (receipt integrity only)")
        self.assertEqual(closed["verdict"], "FALSIFIED")

    def test_no_default_transport_override_or_reinitialization(self):
        self.b.advance()
        valid = dict(kind="fill", at=self.b.now(), reference="1000", side="buy", quantity=1)
        before = self.book.snapshot()
        for args in ((), ("--live",), ("--offline-v1", "--live"), ("--offline-v1", "--reset")):
            self.request(valid, 2, args=args)
        for malformed in (dict(valid, mode="live"), dict(valid, transport="other"),
                          dict(valid, state="../alternate"), dict(valid, symbol="OTHER"),
                          dict(valid, kind="reset"), dict(valid, kind="sync"),
                          b'{"kind":"fill","kind":"sync"}', b'{"kind":"sync"}{}'):
            self.request(malformed, 2)
        self.assertEqual(self.book.snapshot(), before)
        self.book.db.unlink()
        self.request(valid, 2)
        self.assertFalse(self.book.db.exists())

    def test_signed_genesis_replay_cannot_reopen_the_book(self):
        # Save only synthetic observation files. The SQLite book stays at the
        # high-water mark while the verifier inputs are rewound together.
        paths = (edge.RUNTIME, edge.EDGE, Path(str(edge.EDGE) + ".sig"), edge.EDGE_MANIFEST)
        genesis = {p: p.read_bytes() for p in paths}
        pulls = set((self.state / "edge-pulls").rglob("*.json"))
        b = self.b
        b.advance()
        self.request(dict(kind="fill", at=b.now(), side="buy", quantity=1, reference="1000"))
        b.advance()
        self.request(dict(kind="mark", at=b.now(), reference="977"))
        _feed(b, self.book.snapshot())
        self.assertEqual(self.observe()["verdict"], "FALSIFIED")
        self.request({"kind": "sync"})
        before = self.book.snapshot()

        for p, data in genesis.items():
            p.write_bytes(data)
        for p in set((self.state / "edge-pulls").rglob("*.json")) - pulls:
            p.rename(self.workspace / p.name)
        (self.history / "000000002").rename(self.workspace / "later")
        self.assertEqual(self.book._source()[0], self.first)
        b.advance()
        self.request(dict(kind="fill", at=b.now(), side="buy", quantity=1, reference="1000"), 2)
        self.assertEqual(self.book.snapshot(), before)

    def test_missing_operational_signature_blocks_even_without_review(self):
        self.b.advance()
        before = self.book.snapshot()
        Path(str(edge.EDGE) + ".sig").unlink()
        self.request(dict(kind="fill", at=self.b.now(), reference="1000", side="buy", quantity=1), 2)
        self.assertEqual(self.book.snapshot(), before)


class Closeout(SignedFixture):
    registration = SIM_REG

    def test_paper_acceptance_costs_cancel_restart_and_stop(self):
        sim = self.simulator(create=True)
        b = self.b
        b.advance()
        canceled = sim.record("cancel", b.now(), side="buy", quantity=1)
        self.assertEqual(canceled["orders"][0]["status"], "canceled")
        self.assertEqual((canceled["fees"], canceled["slippage"], canceled["fills"]), ("0.00", "0.00", []))
        filled = sim.record("fill", b.now(), reference="1000", side="buy", quantity=1)
        self.assertEqual((filled["fees"], filled["slippage"], filled["fills"][0]["price"]),
                         ("1.00", "2.00", "1002.00"))
        with self.assertRaises(PermissionError):
            self.simulator().record("fill", b.now(), reference="1000", side="buy", quantity=1)

        b.advance(149)
        _feed(b, sim.record("mark", b.now(), reference="977"))
        with self.assertRaises(PermissionError):  # no intervening recovery can hide the loss
            self.simulator().record("mark", b.now(), reference="1100")
        breach = self.observe()
        self.assertEqual(breach["paper_pnl_usd"], -26)
        self.assertEqual(breach["verdict"], "FALSIFIED")
        sim.sync()
        b.advance()
        with self.assertRaises(PermissionError):
            sim.record("fill", b.now(), reference="977", side="buy", quantity=1)

        b.advance(139)  # recover ten seconds before cutoff, while still in the fill window
        worker = multiprocessing.get_context("spawn").Process(
            target=_resume_verifier, args=(self.state, self.ledger, b))
        worker.start()
        worker.join(30)
        if worker.is_alive():
            worker.terminate()
            worker.join()
            self.fail("restarted verifier timed out")
        self.assertEqual(worker.exitcode, 0)
        recovered = json.loads(edge.EDGE.read_bytes())
        self.assertEqual(recovered["previous_receipt_sha256"], breach["receipt_sha256"])
        self.assertEqual(recovered["paper_pnl_usd"], 97)
        self.assertEqual(recovered["current_drawdown_usd"], 0)
        self.assertGreater(recovered["excess_return_pct"], float(recovered["registration"]["BAR"]))
        self.assertEqual(self.simulator().snapshot()["fills"], filled["fills"])

        b.advance(10)
        _feed(b, sim.record("mark", b.now(), reference="1100"))
        at_cutoff = self.observe()
        sim.sync()
        closed = self.close()
        sim.sync()
        self.assertTrue(closed["cutoff_reached"])
        for observation in (breach, recovered, at_cutoff, closed):
            page = next(p for p in observation["pulls_this_cycle"] if p.startswith("alpaca_order_pages_"))
            self.assertEqual(json.loads(next(self.state.rglob(page)).read_bytes()), [b.orders])
            coverage = observation["coverage"]
            self.assertEqual((coverage["orders"], coverage["fill_events"],
                              coverage["filled_orders"], coverage["partial_fill_events"]), (2, 1, 1, 0))
            self.assertEqual(coverage["history"], breach["coverage"]["history"])
            self.assertEqual(observation["max_drawdown_usd_observed"], 26)
            self.assertEqual(observation["verdict"], "FALSIFIED")

        # Standalone review uses the setup key, checkout, fixed registration and
        # signed ledger tip. No expected value is taken from the redacted bundle.
        review = self.trust.parent / "review"
        review.mkdir()
        for path in (Path(receipt.__file__), self.bundle, Path(str(self.bundle) + ".sig")):
            shutil.copyfile(path, review / path.name)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=edge.REPO, text=True).strip()
        result = subprocess.check_output([
            sys.executable, "-I", "-B", "paper_receipt.py", "verify",
            "--key", str(self.trust / "verifier.pub"), "--revision", revision,
            "--registration", hashlib.sha256(self.registration.encode()).hexdigest(),
            "--tip", closed["receipt_sha256"], "receipt.json",
        ], cwd=review, env={}, text=True, timeout=20)
        self.assertIn("signed receipt consistent | FALSIFIED", result)

    def test_simulator_requires_frozen_costs_and_existing_book(self):
        for text in (REG, SIM_REG.replace(": 20\n", ": NaN\n"), SIM_REG.replace(": 1.00", ": -1"),
                     SIM_REG + "PAPER_FEE_USD_PER_FILL: 0\n", SIM_REG + "PAPER_OTHER: 1\n"):
            with self.subTest(registration=text), self.assertRaises(ValueError):
                PaperSimulator(self.state, edge.EDGE, text)
        sim = self.simulator(create=True)
        changed = SIM_REG.replace(": 20\n", ": 21\n")
        with self.assertRaises(ValueError):
            PaperSimulator(self.state, edge.EDGE, changed).snapshot()
        sim.costs = (0, 0, 0)
        with self.assertRaises(ValueError):
            sim.snapshot()
        with self.assertRaises(FileExistsError):
            self.simulator(create=True)
        sim.db.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.simulator().snapshot()

    def test_simulator_rejects_stale_and_interrupted_sources(self):
        sim = self.simulator(create=True)
        before = sim.snapshot()
        b = self.b
        b.advance()
        valid_time = b.now()
        b.advance(180)
        with self.assertRaises(ValueError):
            sim.record("fill", b.now(), reference="10", side="buy", quantity=1)
        b.advance(119)
        with self.assertRaises(PermissionError):
            sim.record("fill", b.now(), reference="10", side="buy", quantity=1)
        runtime = json.loads(edge.RUNTIME.read_bytes())
        next(iter(runtime["registrations"].values()))["incomplete"] = True
        edge.RUNTIME.write_bytes(receipt.canonical(runtime))
        with self.assertRaises(ValueError):
            sim.record("fill", valid_time, reference="10", side="buy", quantity=1)
        self.assertEqual(sim.snapshot(), before)

    def test_simulator_rejects_valid_earlier_signed_tip_after_stop(self):
        sim = self.simulator(create=True)
        runtime = edge.RUNTIME.read_bytes()
        old, signature = archive._pair(edge.EDGE)
        self.b.advance()
        _feed(self.b, sim.record("fill", self.b.now(), reference="1000", side="buy", quantity=1))
        self.b.advance()
        _feed(self.b, sim.record("mark", self.b.now(), reference="900"))
        self.assertEqual(self.observe()["verdict"], "FALSIFIED")
        self.b.advance()
        with self.assertRaises(ValueError):  # missed sync is never a permit
            sim.record("fill", self.b.now(), reference="900", side="buy", quantity=1)
        sim.sync()
        before = sim.snapshot()
        # Rewind the entire synthetic verifier to a genuine, signed PENDING.
        edge.RUNTIME.write_bytes(runtime)
        edge.EDGE.write_bytes(old)
        Path(str(edge.EDGE) + ".sig").write_bytes(signature)
        (self.history / "000000002").rename(self.root / "detached")
        with self.assertRaises(ValueError):
            self.simulator().sync()
        with self.assertRaises(ValueError):
            self.simulator().record("fill", self.b.now(), reference="900", side="buy", quantity=1)
        self.assertEqual(self.simulator().snapshot(), before)

    def test_simulator_early_last_mark_cannot_be_revised_after_close(self):
        sim = self.simulator(create=True)
        self.b.advance(150)
        _feed(self.b, sim.record("mark", self.b.now(), reference="100"))
        self.observe()
        sim.sync()
        self.b.advance()
        within_window = self.b.now()
        self.b.advance(149)
        self.close()
        sim.sync()
        with self.assertRaises(PermissionError):
            self.simulator().record("mark", within_window, reference="101")

    def test_simulator_will_not_fill_against_missing_evidence(self):
        sim = self.simulator(create=True)
        before = sim.snapshot()
        self.b.advance()
        next(self.state.rglob("alpaca_account_*.json")).unlink()
        with self.assertRaises(ValueError):
            sim.record("fill", self.b.now(), reference="100", side="sell", quantity=1)
        self.assertEqual(sim.snapshot(), before)

    def test_simulator_permit_renews_only_on_fresh_reconciled_pending(self):
        sim = self.simulator(create=True)
        self.b.advance()
        _feed(self.b, sim.record("fill", self.b.now(), reference="100", side="buy", quantity=2))
        self.assertEqual(self.observe()["verdict"], "PENDING")
        sim.sync()
        self.b.advance()
        view = self.simulator().record("fill", self.b.now(), reference="100", side="sell", quantity=2)
        self.assertEqual((view["fees"], view["slippage"], view["positions"]), ("2.00", "0.80", []))
        _feed(self.b, view)
        self.assertEqual(self.observe()["paper_pnl_usd"], -2.80)
        sim.sync()
        self.b.advance()
        self.b.equity = "100000"  # a mismatched fee-free mark cannot unlock another fill
        self.observe()
        with self.assertRaises(ValueError):
            sim.sync()
        with self.assertRaises(ValueError):
            self.simulator().record("fill", self.b.now(), reference="100", side="sell", quantity=1)
        self.assertEqual(sim.snapshot(), view)

    def test_automatic_private_history_and_redacted_closeout(self):
        start = archive._pair(edge.EDGE)
        final_observation = self.on_time()
        self.assertFalse(self.bundle.exists())
        self.assertEqual(receipt.review_status(final_observation), "PROVISIONAL")
        last = self.close()
        self.assertEqual(last["verdict"], "VERIFIED_POSITIVE_EV")
        self.assertEqual(receipt.review_status(last), "PROVISIONAL")
        # Only the current edge.json is left on the ledger. All earlier versions
        # must still be exportable without Git history or the signing key.
        self.assertEqual(archive._pair(self.history / "000000001" / "edge.json"), start)
        files = sorted(self.history.glob("*/edge.json"))
        self.assertEqual(len(files), 4)
        self.assertEqual(archive._pair(files[-1]), archive._pair(edge.EDGE))
        exported = receipt.canonical(receipt.export_records(files, self.public))
        self.assertEqual(self.bundle.read_bytes(), exported)
        for name in (b"PRIVATE-LABEL", b"FIXTURE", b"PRIVATE-TEXT", b"alpaca", b"account",
                     b"position", b"equity", b"test-only", b"signing_key"):
            self.assertNotIn(name, exported)
        self.assertEqual({p.name for p in self.bundle.parent.iterdir()},
                         {"receipt.json", "receipt.json.sig"})
        for path in self.root.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertFalse(list(self.ledger.rglob("receipt.json*")))
        self.pins(last)
        self.assertEqual(receipt.verify_bundle(self.bundle, self.public, **self.pinned), last["verdict"])
        self.assertTrue(receipt.review_status(last).startswith("VERIFIED"))
        self.assertNotIn("review_status", last)

    def test_closeout_retry_and_idempotent_replay(self):
        self.on_time()
        with patch.object(archive, "_sign", side_effect=OSError):
            closed = self.close()
        self.assertFalse(self.bundle.parent.exists())
        self.assertEqual(self.runtime()["last_observation"], closed)
        self.assertEqual(self.close(), closed)
        pair = archive._pair(self.bundle)
        with patch.object(archive, "_sign", side_effect=AssertionError("re-signed the bundle")):
            self.assertEqual(self.close(), closed)
        self.assertEqual(archive._pair(self.bundle), pair)
        self.assertEqual(len(list(self.history.glob("*/edge.json"))), 4)

    def test_release_checkpoint_interruption(self):
        self.on_time()
        original = edge._save_runtime
        def interrupted(sha, state):
            if "bundle_sha256" in state:
                raise OSError
            return original(sha, state)
        with patch.object(edge, "_save_runtime", interrupted):
            closed = self.close()
        self.assertNotIn("bundle_sha256", self.runtime())
        self.assertTrue(self.bundle.exists())
        self.assertEqual(self.close(), closed)
        self.assertIn("bundle_sha256", self.runtime())

    def test_retention_failure_is_not_a_review_delay(self):
        self.b.advance()
        with patch.object(archive, "_install", side_effect=OSError):
            self.observe(2)
        self.assertTrue(self.runtime()["incomplete"])
        self.assertEqual(self.runtime()["last_observation"], self.first)
        self.b.advance()
        self.observe(2)
        self.assertFalse(self.bundle.exists())

    def test_previous_pair_missing(self):
        (self.history / "000000001" / "edge.json.sig").unlink()
        self.b.advance()
        self.observe(2)
        self.assertTrue(self.runtime()["incomplete"])

    def test_earlier_record_changed_under_intact_latest(self):
        self.on_time()
        file = self.history / "000000001" / "edge.json"
        file.write_bytes(file.read_bytes() + b" ")
        self.close(2)
        self.assertFalse(self.bundle.exists())
        self.assertTrue(self.runtime()["incomplete"])

    def test_wrong_signer_cannot_continue(self):
        wrong = self.state / "other"
        # Replace both halves. The new signer works in isolation but does not
        # match the private continuity pin from this run's first observation.
        keypair(wrong).replace(self.public)
        wrong.replace(self.key)
        self.b.advance()
        self.observe(2)
        self.assertFalse((self.history / "000000002").exists())

    def test_missing_or_changed_release_is_not_silently_replaced(self):
        self.on_time()
        self.close()
        self.bundle.write_bytes(b"altered")
        self.close(2)
        self.assertEqual(self.bundle.read_bytes(), b"altered")

    def test_independent_review_of_failure_and_bad_pins(self):
        self.on_time(breach=True)
        result = self.close()
        self.assertEqual(result["verdict"], "FALSIFIED")
        before = edge.EDGE.read_bytes(), edge.RUNTIME.read_bytes()
        self.pins(result)
        self.assertTrue(receipt.review_status(result).startswith("VERIFIED"))
        self.assertEqual(receipt.review_status(self.first), "PROVISIONAL")
        path = self.trust / "pins.json"
        path.write_bytes(receipt.canonical(dict(self.pinned, tip="0" * 64)))
        self.assertTrue(receipt.review_status(result).startswith("REJECTED"))
        self.pins(result)
        key = self.trust / "verifier.pub"
        key.unlink()
        self.assertTrue(receipt.review_status(result).startswith("PROVISIONAL"))
        shutil.copyfile(keypair(self.state / "wrong"), key)
        self.assertTrue(receipt.review_status(result).startswith("REJECTED"))
        self.assertEqual(before, (edge.EDGE.read_bytes(), edge.RUNTIME.read_bytes()))

    def test_status_never_trusts_bundle_or_asserted_label(self):
        self.on_time()
        result = self.close()
        result["review_status"] = "VERIFIED"
        self.assertEqual(receipt.review_status(result), "PROVISIONAL")
        self.pins(result)
        os.environ["PAPER_REVIEW_TRUST_DIR"] = str(self.bundle.parent)
        self.assertTrue(receipt.review_status(result).startswith("REJECTED"))

        nested = self.bundle.parent / "keys"
        shutil.copytree(self.trust, nested)
        os.environ["PAPER_REVIEW_TRUST_DIR"] = str(nested)
        self.assertTrue(receipt.review_status(result).startswith("REJECTED"))

    def test_missing_earlier_signature_after_close(self):
        self.on_time()
        self.close()
        (self.history / "000000001" / "edge.json.sig").unlink()
        self.close(2)
        self.assertTrue(self.runtime()["incomplete"])

    def test_missing_detached_signature_is_rejected(self):
        self.on_time()
        closed = self.close()
        self.pins(closed)
        Path(str(self.bundle) + ".sig").unlink()
        self.assertTrue(receipt.review_status(closed).startswith("REJECTED"))

    def test_signer_unavailable_after_close_blocks_source(self):
        self.on_time()
        self.close()
        pair = archive._pair(self.bundle)
        self.key.unlink()
        self.close(2)
        self.assertEqual(archive._pair(self.bundle), pair)

    def test_status_command_checks_closed_tip_only(self):
        self.on_time()
        result = self.close()
        self.pins(result)
        def status(snapshot):
            return subprocess.check_output([sys.executable, "-I", "-B", receipt.__file__, "status"],
                                           input=receipt.canonical(snapshot)).decode().strip()
        self.assertEqual(status(self.first), "PROVISIONAL")
        self.assertTrue(status(result).startswith("VERIFIED"))
        self.assertTrue(status(dict(result, verdict="FALSIFIED")).startswith("REJECTED"))


class AlternateCosts(SignedFixture):
    registration = (REG + "PAPER_MODEL: offline-v1\nPAPER_FEE_USD_PER_FILL: 0.25\n"
                    "PAPER_SLIPPAGE_BPS: 1\nPAPER_BORROW_BPS_PER_YEAR: 1000\n")

    def test_configured_short_costs_survive_restart_without_double_charging(self):
        sim = self.simulator(create=True)
        b = self.b
        b.advance()
        sim.record("fill", b.now(), reference="1000", side="sell", quantity=100)
        for seconds, borrow, net in ((149, "0.05", -10.30), (150, "0.09", -10.34)):
            b.advance(seconds)
            sim = self.simulator()
            view = sim.record("mark", b.now(), reference="1000")
            self.assertEqual(view["fills"][0]["price"], "999.90")
            self.assertEqual((view["fees"], view["slippage"], view["borrow"]), ("0.25", "10.00", borrow))
            self.assertEqual(view, sim.snapshot())
            _feed(b, view)
            self.assertEqual(self.observe()["paper_pnl_usd"], net)
            sim.sync()


if __name__ == "__main__":
    unittest.main()
