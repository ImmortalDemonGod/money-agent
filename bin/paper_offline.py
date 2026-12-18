"""One offline fixture event per process. No setup, transport, or strategy runner.

Use only inside a serialized, verifier-owned synthetic workspace. The driver
supplies fixture time and marks. The public reviewer is separate from this CLI.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rails.paper_receipt import load
from rails.paper_simulator import LatchedStop, PaperSimulator


_FIELDS = {
    "sync": {"kind"},
    "mark": {"kind", "at", "reference"},
    "cancel": {"kind", "at", "side", "quantity"},
    "fill": {"kind", "at", "side", "quantity", "reference"},
}


def main() -> int:
    try:
        if sys.argv[1:] != ["--offline-v1"]:
            raise ValueError
        data = sys.stdin.buffer.read(2049)
        if len(data) > 2048:
            raise ValueError
        event = load(data.decode("utf-8"))
        kind = event["kind"]
        if set(event) != _FIELDS[kind]:
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        print("OFFLINE REJECTED: expected --offline-v1 and one valid fixture event", file=sys.stderr)
        return 2

    try:
        root = Path.cwd()
        state, ledger, registration = root / "private", root / "ledger", root / "EDGE_REGISTRATION.md"
        if any(path.is_symlink() for path in (state, ledger, registration)):
            raise ValueError
        sim = PaperSimulator(state, ledger / "edge.json", registration.read_bytes().decode("utf-8"))
        if sim.db.parent.is_symlink() or sim.db.is_symlink() or not sim.db.is_file():
            raise ValueError
        # Never create or reset a book. Always reconcile the signed source first.
        sim.sync()
        if kind != "sync":
            sim.record(**event)
    except LatchedStop:
        print("OFFLINE REJECTED: stop latched", file=sys.stderr)
        return 3
    except Exception:
        # No fallback actions or private paths, event data or verification details on stderr.
        print("OFFLINE REJECTED: invalid evidence or ineligible event", file=sys.stderr)
        return 2
    print("OFFLINE ACCEPTED", kind)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
