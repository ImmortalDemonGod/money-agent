"""Offline paper receipt, version 1. No network, Git checkout or private key needed to review.

Export expects ordered, signed edge.json snapshots, each with an adjacent .sig.
For long histories pass '-' and supply one path per line on standard input.
Use the trusted verifier .pub, expected source commit, registration SHA-256 and
final receipt_sha256 obtained independently. Export emits canonical JSON to stdout.
The provisioned verifier signs those exact bytes at closure under
money-agent-paper-receipt-v1. Verify expects the detached signature at BUNDLE.sig.
Never distribute the input snapshots. See tests/test_paper_receipt.py for an
end-to-end example with disposable test signatures.

The signer attests to completeness and threshold comparisons. Review checks
their consistency, time bounds, history and verdict. Independent replay of
prices, quantities, positions or intra-window risk requires controlled evidence.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

POLICY = "paper-events-v1"
NAMESPACE = "money-agent-paper-receipt-v1"
SOURCE_NAMESPACE = "money-agent-ledger"
SOURCE_FILES = ("bin/edge_pnl.py", "bin/prereg.py", "bin/rails/__init__.py",
                "bin/rails/edge_events.py", "bin/rails/paper_receipt.py", "bin/rails/paper_archive.py")
FIXED = ("schema", "policy", "revision", "registration_sha256", "frozen_at",
         "resolve_by", "max_gap_s")
FACTS = ("observed_at", "through", "manifest_sha256", "complete", "eligible",
         "sample_met", "bar_met", "drawdown_breached")
FIELDS = set(FIXED + FACTS + ("sequence", "previous_sha256", "closed_at", "verdict"))


def require(condition):
    if not condition:
        raise ValueError("invalid paper evidence")


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(record):
    return hashlib.sha256(canonical(record)).hexdigest()


def hex_id(value, length=64):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{%d}" % length, value))
    return value


def timestamp(raw):
    # Canonical UTC only. Do not forward arbitrary strings or hidden sub-microsecond data.
    require(isinstance(raw, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", raw))
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def utc(raw):
    return timestamp(raw).isoformat()


def source_revision(repo, previous):
    """Pin the first checkout. Ledger-only commits may advance HEAD between observations."""
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=repo, timeout=15)

    revision = hex_id(previous["source_revision"] if previous else
                      git("rev-parse", "HEAD").decode().strip(), 40)
    # Compare actual bytes, including staged edits, against the pinned commit.
    for name in SOURCE_FILES:
        require((repo / name).read_bytes() == git("show", f"{revision}:{name}"))
    return revision


def project(edge):
    """Strict disclosure allowlist. Never copy registration text, prices, IDs or filenames."""
    reg, coverage = edge["registration"], edge["coverage"]
    require(edge["rail"] == "alpaca_paper" and edge["evidence_protocol"] == POLICY
            and edge["verified"] is True and edge["registration_intact"] is True
            and edge["provisioned"] is True and edge["errors"] == []
            and reg["METRIC"] == "excess_return_pct")
    for key in ("orders", "filled_orders", "fill_events", "partial_fill_events",
                "order_pages", "fill_pages"):
        require(type(coverage[key]) is int and coverage[key] >= 0)
    for key, pages, limit in (("orders", "order_pages", 500), ("fill_events", "fill_pages", 100)):
        require(coverage[pages] <= 50 and coverage[pages] <= coverage[key] <= coverage[pages] * limit)
    count = coverage["filled_orders"]
    require(type(edge["filled_orders_since_freeze"]) is int
            and edge["filled_orders_since_freeze"] == count <= coverage["orders"]
            and count + coverage["partial_fill_events"] == coverage["fill_events"])
    for key in ("orders_sha256", "fills_sha256"):
        hex_id(coverage["history"][key])
    minimum = int(reg["MIN_FILLED_ORDERS"])
    bar, cap = float(reg["BAR"]), float(reg["MAX_DRAWDOWN_USD"])
    excess, current = edge["excess_return_pct"], edge["current_drawdown_usd"]
    worst = edge["max_drawdown_usd_observed"]
    require(all(type(v) in (int, float) and math.isfinite(v)
                for v in (excess, current, worst, bar, cap)))
    require(minimum > 0 and bar > 0 and cap >= 0 and 0 <= current <= worst)
    require(type(edge.get("cutoff_reached", False)) is bool)
    observed, through = utc(edge["observed_at"]), utc(coverage["through"])
    start, end = utc(reg["frozen_at"]), utc(reg["RESOLVE_BY"])
    require(timestamp(start) <= timestamp(through) <= timestamp(observed) <= timestamp(end))
    return {
        "schema": NAMESPACE, "policy": POLICY, "revision": edge["source_revision"],
        "registration_sha256": reg["sha256"], "frozen_at": start, "resolve_by": end,
        "max_gap_s": edge["max_gap_s"], "sequence": edge["receipt_sequence"],
        "previous_sha256": edge["previous_receipt_sha256"],
        "observed_at": observed, "through": through,
        "closed_at": utc(edge["computed_at"]) if edge.get("cutoff_reached") else None,
        "manifest_sha256": edge["edge_manifest_sha256"],
        "complete": True, "eligible": True, "sample_met": count >= minimum,
        "bar_met": excess >= bar, "drawdown_breached": worst > cap,
        "verdict": edge["verdict"],
    }


def stamp(edge, previous, repo):
    """Bind a sanitized projection into the existing signed edge before checkpointing."""
    edge.update(source_revision=source_revision(repo, previous),
                receipt_sequence=previous["receipt_sequence"] + 1 if previous else 1,
                previous_receipt_sha256=previous["receipt_sha256"] if previous else None)
    edge["receipt_sha256"] = digest(project(edge))


def check(records, revision, registration, tip):
    """Require genesis through explicit closure, including all intervening observations."""
    require(type(records) is list and len(records) >= 2)
    first = records[0]
    require(first["schema"] == NAMESPACE and first["policy"] == POLICY
            and first["revision"] == hex_id(revision, 40)
            and first["registration_sha256"] == hex_id(registration))
    start, end = timestamp(first["frozen_at"]), timestamp(first["resolve_by"])
    gap = first["max_gap_s"]
    require(start < end and type(gap) is int and gap > 0)
    prior, last_time, crossed = None, start, False
    for index, row in enumerate(records, 1):
        require(type(row) is dict and set(row) == FIELDS)
        require(all(row[k] == first[k] for k in FIXED) and type(row["max_gap_s"]) is int)
        require(type(row["sequence"]) is int and row["sequence"] == index)
        require(row["previous_sha256"] == (digest(prior) if prior else None))
        require(row["complete"] is True and row["eligible"] is True)
        require(all(type(row[k]) is bool for k in ("sample_met", "bar_met", "drawdown_breached")))
        hex_id(row["manifest_sha256"])
        for k in ("frozen_at", "resolve_by", "observed_at", "through"):
            require(row[k] == utc(row[k]))
        observed = timestamp(row["observed_at"])
        closing = row["closed_at"] is not None
        require(closing == (index == len(records)))
        if closing:
            require(row["closed_at"] == utc(row["closed_at"]) and timestamp(row["closed_at"]) > end)
            require(all(row[k] == prior[k] for k in FACTS))
            require((end - last_time).total_seconds() <= gap)
        else:
            require(last_time <= timestamp(row["through"]) <= observed <= end)
            require((observed - last_time).total_seconds() <= gap)
            if prior:
                require(observed > last_time and prior["manifest_sha256"] != row["manifest_sha256"])
                require(not prior["sample_met"] or row["sample_met"])
            last_time = observed
        require(not crossed or row["drawdown_breached"])
        crossed |= row["drawdown_breached"]
        qualified = row["bar_met"] and row["sample_met"]
        expected = ("FALSIFIED" if crossed else "VERIFIED_POSITIVE_EV" if qualified
                    else "FALSIFIED" if closing else "PENDING")
        require(row["verdict"] == expected)
        prior = row
    require(digest(prior) == hex_id(tip))
    return prior["verdict"]


def load(data):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs))
        return obj
    return json.loads(data, object_pairs_hook=unique)


def authenticated(path, key, namespace):
    """Pin one external public key. Never trust a key or a signer list from the bundle."""
    data = path.read_bytes()
    lines = (key if isinstance(key, bytes) else key.read_bytes()).splitlines()
    require(len(lines) == 1)
    kind, blob, *_ = lines[0].split()
    require(kind == b"ssh-ed25519" and re.fullmatch(rb"[A-Za-z0-9+/]+=*", blob))
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed"
        allowed.write_bytes(b"verifier " + kind + b" " + blob + b"\n")
        subprocess.run(["ssh-keygen", "-Y", "verify", "-I", "verifier", "-f", str(allowed),
                        "-n", namespace, "-s", str(path) + ".sig"], input=data,
                       capture_output=True, timeout=15, check=True)
    return data


def export_records(paths, key):
    records = []
    worst, frozen = 0.0, None
    for path in paths:
        edge = load(authenticated(path, key, SOURCE_NAMESPACE))
        row = project(edge)
        if frozen is None:
            frozen = edge["registration"]
        require(frozen == edge["registration"])
        worst = max(worst, edge["current_drawdown_usd"])
        require(worst == edge["max_drawdown_usd_observed"])
        require(digest(row) == edge["receipt_sha256"])
        records.append(row)
    return records


def verify_bundle(path, key, revision, registration, tip):
    data = authenticated(path, key, NAMESPACE)
    records = load(data)
    require(data == canonical(records))
    return check(records, revision, registration, tip)


def review_status(edge):
    """Display only. A score, a locally signed file or a cached label cannot confer review."""
    if not edge.get("verified") or edge.get("registration_intact") is False:
        return "UNVERIFIED (source evidence)"
    trust, bundle = os.getenv("PAPER_REVIEW_TRUST_DIR"), os.getenv("PAPER_REVIEW_BUNDLE")
    if not edge.get("cutoff_reached") or not (trust and bundle):
        return "PROVISIONAL"
    try:
        folder, path = Path(trust).resolve(), Path(bundle).resolve()
        key, pins = folder / "verifier.pub", folder / "pins.json"
        require(folder not in path.parents and path.parent not in folder.parents)
        require(not key.is_symlink() and not pins.is_symlink())
        expected = load(pins.read_bytes())
        require(expected == {"revision": edge["source_revision"],
                             "registration": edge["registration"]["sha256"],
                             "tip": edge["receipt_sha256"]})
        require(digest(project(edge)) == expected["tip"])
        if path.is_file():
            require(Path(str(path) + ".sig").is_file())
        require(verify_bundle(path, key, **expected) == edge["verdict"])
        return "VERIFIED (receipt integrity only)"
    except FileNotFoundError:
        return "PROVISIONAL (review unavailable)"
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError,
            OSError, subprocess.SubprocessError):
        return "REJECTED (check evidence and pins)"


def main():
    if sys.argv[1:] == ["status"]:
        print(review_status(load(sys.stdin.buffer.read())))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("export", "verify"))
    parser.add_argument("--key", type=Path, required=True, help="independently pinned Ed25519 .pub")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--registration", required=True, help="frozen registration SHA-256")
    parser.add_argument("--tip", required=True, help="independently pinned closing receipt SHA-256")
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "export":
            paths = ((Path(line.rstrip("\n")) for line in sys.stdin)
                     if args.files == [Path("-")] else args.files)
            records = export_records(paths, args.key)
            check(records, args.revision, args.registration, args.tip)
            sys.stdout.buffer.write(canonical(records))
        else:
            require(len(args.files) == 1)
            verdict = verify_bundle(args.files[0], args.key, args.revision, args.registration, args.tip)
            print(f"PAPER ONLY | signed receipt consistent | {verdict} | no broker replay")
        return 0
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError,
            OSError, subprocess.SubprocessError):
        print("UNVERIFIED | invalid signature, policy, history or receipt", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
