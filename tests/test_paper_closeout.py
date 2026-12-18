"""Synthetic end-to-end tests for private retention, automatic release and offline review."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_edge_events import Broker, edge
from test_paper_receipt import REG, keypair, receipt
from rails import paper_archive as archive


class Closeout(unittest.TestCase):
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
                           _get=self.b, _now=self.b.now, committed_registration=lambda: (REG, None)),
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


if __name__ == "__main__":
    unittest.main()
