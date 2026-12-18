"""Exercise the real paper verifier against synthetic pages and disposable SSH signatures.

Run from a clean commit with python3 -B tests/test_paper_receipt.py -v.
The public reviewer needs only paper_receipt.py, the exported JSON and .sig,
ssh-keygen, and independently obtained public key, revision, registration and tip.
"""
from contextlib import ExitStack
import copy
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
from rails import paper_receipt as receipt

REG = ("EDGE_ID: PRIVATE-LABEL\nMETRIC: excess_return_pct\nBAR: 0.05\n"
       "MIN_FILLED_ORDERS: 1\nMAX_DRAWDOWN_USD: 25\nBENCHMARK: FIXTURE\n"
       "RESOLVE_BY: 2099-01-01T00:00:00Z\nHYPOTHESIS: PRIVATE-TEXT\nFALSIFIED_IF: synthetic\n")


def keypair(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test-only",
                    "-f", str(path)], check=True)
    return Path(str(path) + ".pub")


def signed(path, data, key, namespace=receipt.NAMESPACE):
    path.write_bytes(data)
    # Detached signing is external to the exporter. Only these disposable test
    # keys are used here. There is no signing or key lookup in the reviewer.
    sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", namespace],
                         input=data, capture_output=True, check=True)
    Path(str(path) + ".sig").write_bytes(sig.stdout)
    return path


class PaperReceipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        state = cls.root / "private"
        state.mkdir()
        cls.key = state / "verifier_signing_key"
        cls.pub = keypair(cls.key)
        cls.other = cls.root / "wrong"
        cls.other_pub = keypair(cls.other)
        cls.review = cls.root / "review"
        cls.review.mkdir()
        cls.tool = cls.review / "paper_receipt.py"
        shutil.copyfile(receipt.__file__, cls.tool)
        cls.files = []
        broker = Broker()
        ledger = cls.root / "synthetic-ledger"
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"ALPACA_PAPER_KEY_ID": "k",
                                                       "ALPACA_PAPER_SECRET_KEY": "s",
                                                       "LEDGER_MAX_AGE_S": "180"}, clear=True))
            stack.enter_context(patch.object(edge.prereg, "STATE_DIR", state))
            stack.enter_context(patch.multiple(
                edge, STATE_DIR=state, FROZEN=state / "edge_registration.json",
                RUNTIME=state / "edge_runtime.json", EDGE=ledger / "edge.json",
                RAW=ledger / "raw", EDGE_MANIFEST=ledger / "raw" / "EDGE_MANIFEST.sha256",
                _get=broker, _now=broker.now, committed_registration=lambda: (REG, None)))

            def capture():
                if edge.main() != 0:
                    raise AssertionError("synthetic observation failed")
                dest = cls.root / f"fact-{len(cls.files)}.json"
                shutil.copyfile(edge.EDGE, dest)
                shutil.copyfile(str(edge.EDGE) + ".sig", str(dest) + ".sig")
                cls.files.append(dest)
                return json.loads(dest.read_bytes())

            capture()
            broker.complete(1)
            broker.equity = "100100"
            broker.advance(148)
            capture()
            broker.advance(150)  # exactly the inclusive cutoff
            capture()
            broker.advance()
            last = capture()
            cls.revision = last["source_revision"]
            cls.registration = last["registration"]["sha256"]
            cls.tip = last["receipt_sha256"]
            cls.rows = [receipt.project(json.loads(path.read_bytes())) for path in cls.files]

    def run_tool(self, mode, paths, *, key=None, revision=None, registration=None, tip=None,
                 ok=False, stdin=None):
        args = [sys.executable, "-I", "-B", str(self.tool), mode, "--key", str(key or self.pub),
                "--revision", revision or self.revision, "--registration", registration or self.registration,
                "--tip", tip or self.tip, *map(str, paths)]
        proc = subprocess.run(args, cwd=self.review, input=stdin, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0 if ok else 2, proc.stderr)
        if not ok:
            self.assertEqual(proc.stdout, b"")
            self.assertIn(b"UNVERIFIED", proc.stderr)
        return proc.stdout

    def bundle(self, rows=None, *, signer=None, namespace=receipt.NAMESPACE):
        return signed(self.review / "receipt.json", receipt.canonical(rows or self.rows),
                      signer or self.key, namespace)

    def altered(self, change, *, ok=False):
        # Recompute every link, sign with the correct disposable key and even
        # provide the new tip. Policy errors must still fail independently.
        rows = copy.deepcopy(self.rows)
        change(rows)
        for index, row in enumerate(rows):
            row["previous_sha256"] = receipt.digest(rows[index - 1]) if index else None
        return self.run_tool("verify", [self.bundle(rows)], tip=receipt.digest(rows[-1]), ok=ok)

    def test_round_trip_without_checkout_or_account(self):
        data = self.run_tool("export", self.files, ok=True)
        self.assertEqual(data, receipt.canonical(self.rows))
        path = signed(self.review / "receipt.json", data, self.key)
        result = self.run_tool("verify", [path], ok=True)
        self.assertIn(b"PAPER ONLY", result)
        self.assertIn(b"VERIFIED_POSITIVE_EV", result)
        self.assertIn(b"no broker replay", result)
        for token in (b"PRIVATE-", b"FIXTURE", b"account", b"equity", b"position", b"order",
                      b"alpaca", b"pulls", b"price", b"test-only", b"synthetic", b"pnl"):
            self.assertNotIn(token, data)
        self.assertEqual(self.revision, subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=edge.REPO, text=True).strip())

    def test_wrong_signer_namespace_and_missing_signature(self):
        self.run_tool("verify", [self.bundle(signer=self.other)])
        self.run_tool("verify", [self.bundle(namespace=receipt.SOURCE_NAMESPACE)])
        path = self.bundle()
        Path(str(path) + ".sig").unlink()
        self.run_tool("verify", [path])
        self.run_tool("export", self.files, key=self.other_pub)

    def test_long_history_file_list(self):
        paths = "".join(f"{path}\n" for path in self.files).encode()
        self.assertEqual(self.run_tool("export", ["-"], ok=True, stdin=paths),
                         receipt.canonical(self.rows))

    def test_contradictory_historical_drawdown(self):
        edge_record = json.loads(self.files[1].read_bytes())
        edge_record["max_drawdown_usd_observed"] = 1.0  # still below cap, never observed
        path = signed(self.root / "bad-risk", receipt.canonical(edge_record), self.key,
                      receipt.SOURCE_NAMESPACE)
        self.run_tool("export", [self.files[0], path, *self.files[2:]])

    def test_missing_signer_blocks_checkpoint(self):
        with patch.object(edge, "STATE_DIR", self.review), patch.object(edge, "_publish") as publish, \
                patch.object(edge, "_save_runtime") as save:
            self.assertEqual(edge._complete({}, {"signed_receipts": True}), 2)
            self.assertFalse(publish.call_args.args[0]["verified"])
            save.assert_not_called()

    def test_failed_signature_blocks_checkpoint(self):
        with patch.object(edge, "_publish", return_value=False), patch.object(edge, "_save_runtime") as save:
            self.assertEqual(edge._complete({}, {}), 2)
            save.assert_not_called()

    def test_changed_bundle_or_source(self):
        path = self.bundle()
        path.write_bytes(path.read_bytes().replace(b"PENDING", b"FALSIFIED"))
        self.run_tool("verify", [path])
        change = self.root / "tampered"
        change.write_bytes(self.files[0].read_bytes() + b" ")
        shutil.copyfile(str(self.files[0]) + ".sig", str(change) + ".sig")
        self.run_tool("export", [change, *self.files[1:]])

    def test_untrusted_pins(self):
        for pin in ({"revision": "0" * 40}, {"registration": "1" * 64}, {"tip": "2" * 64}):
            with self.subTest(pin=pin):
                self.run_tool("verify", [self.bundle()], **pin)

    def test_missing_history_or_replay(self):
        for indices in ([0, 1, 2], [1, 2, 3], [0, 2, 3], [0, 1, 1, 2, 3], [0, 2, 1, 3]):
            with self.subTest(indices=indices):
                self.run_tool("export", [self.files[i] for i in indices])
                self.run_tool("verify", [self.bundle([self.rows[i] for i in indices])])

    def test_signed_incomplete_or_invalid_sources(self):
        for change in ({"verified": False}, {"registration_intact": False}, {"errors": ["private"]},
                       {"coverage": {}}, {"receipt_sha256": "0" * 64}, {"cutoff_reached": True}):
            source = json.loads(self.files[1].read_bytes())
            source.update(change)
            path = signed(self.root / "invalid", receipt.canonical(source), self.key,
                          receipt.SOURCE_NAMESPACE)
            self.run_tool("export", [self.files[0], path, *self.files[2:]])

    def test_broken_link_even_with_signed_bundle(self):
        rows = copy.deepcopy(self.rows)
        rows[1]["previous_sha256"] = "a" * 64
        self.run_tool("verify", [self.bundle(rows)])

    def test_signed_structural_or_eligibility_error(self):
        for change in ({"policy": "unknown"}, {"sequence": True}, {"eligible": False},
                       {"complete": False}, {"complete": 1}, {"bar_met": "false"},
                       {"observed_at": "2098-12-31T23:59:59+00:00"},
                       {"through": "2098-12-31T23:59:59+00:00"},
                       {"max_gap_s": 7200}, {"registration_sha256": "3" * 64},
                       {"private_label": "hidden"}, {"verdict": "FALSIFIED"}):
            with self.subTest(change=change):
                self.altered(lambda rows: rows[1].update(change))

    def test_late_or_invented_closure(self):
        self.altered(lambda rows: rows[-1].update(closed_at=rows[-1]["resolve_by"]))
        self.altered(lambda rows: rows[-1].update(sample_met=False, verdict="FALSIFIED"))
        self.altered(lambda rows: rows[-2].update(observed_at=rows[-1]["closed_at"]))
        self.altered(lambda rows: rows.pop())

    def test_recovery_cannot_erase_breach(self):
        def breach(rows):
            rows[1].update(drawdown_breached=True, verdict="FALSIFIED")
        self.altered(breach)
        def retained(rows):
            breach(rows)
            for row in rows[2:]:
                row.update(drawdown_breached=True, verdict="FALSIFIED")
        self.assertIn(b"FALSIFIED", self.altered(retained, ok=True))

    def test_pending_at_expiry_is_a_valid_failure(self):
        def pending(rows):
            for row in rows:
                row.update(bar_met=False, verdict="FALSIFIED" if row["closed_at"] else "PENDING")
        self.assertIn(b"FALSIFIED", self.altered(pending, ok=True))

    def test_source_drift(self):
        checkout = self.root / "empty-reviewer"
        checkout.mkdir()
        with self.assertRaises(OSError):
            receipt.source_revision(checkout, {"source_revision": self.revision})


if __name__ == "__main__":
    unittest.main()
