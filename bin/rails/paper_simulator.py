"""Single-instrument offline paper prototype for a serialized, verifier-owned simulation.

No broker transport, account configuration, strategy, or live mode. The input clock
and reference marks belong to the offline driver. Keep this book and the verifier
state private. The public receipt reviewer is never in the simulation path.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
from pathlib import Path
import re
import sqlite3

from . import edge_events, paper_archive, paper_receipt as receipt

CENT = Decimal("0.01")
BPS = Decimal(10000)


def _number(value, places=2):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,%d})?" % places, value):
        raise ValueError("expected an explicit nonnegative fixed-point string")
    return Decimal(value)


def _costs(registration):
    fields = {}
    for line in registration.splitlines():
        key, _, value = line.partition(":")
        key = key.strip().upper()
        if key.startswith("PAPER_"):
            if key in fields:
                raise ValueError("duplicate paper input")
            fields[key] = value.strip()
    if set(fields) != {"PAPER_MODEL", "PAPER_FEE_USD_PER_FILL", "PAPER_SLIPPAGE_BPS",
                       "PAPER_BORROW_BPS_PER_YEAR"} or fields["PAPER_MODEL"] != "offline-v1":
        raise ValueError("require offline-v1 and all three paper cost inputs")
    fee = _number(fields["PAPER_FEE_USD_PER_FILL"])
    slip = _number(fields["PAPER_SLIPPAGE_BPS"], 4)
    borrow = _number(fields["PAPER_BORROW_BPS_PER_YEAR"], 4)
    if slip >= BPS:
        raise ValueError("slippage must be below 10000 bps")
    return fee, slip, borrow


def _money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _replay(book, costs):
    """Recompute from immutable events so repeated marks and restarts never compound fees."""
    fee, slip, borrow_rate = costs
    cash = Decimal(book["baseline"])
    fees = slippage = borrow = Decimal(0)
    orders, fills = [], []
    held = 0
    prior, mark = None, None
    for event in book["events"]:
        kind, at, reference, side, quantity = event
        now = receipt.timestamp(at)
        if held < 0:
            elapsed = now - prior
            seconds = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds) / 10**6
            borrow += -held * mark * borrow_rate / BPS * seconds / (365 * 86400)
        prior = now
        if kind != "cancel":
            mark = _number(reference)
        if kind == "mark":
            continue
        oid = f"sim-{len(orders) + 1}"
        common = dict(symbol="SIMULATED", side=side, qty=str(quantity))
        canceled = kind == "cancel"
        orders.append(dict(common, id=oid, submitted_at=at,
                           status="canceled" if canceled else "filled",
                           filled_qty="0" if canceled else str(quantity)))
        if canceled:
            continue
        direction = 1 if side == "buy" else -1
        price = _money(mark * (1 + direction * slip / BPS))
        if price <= 0:
            raise ValueError("invalid rounded simulated price")
        held += direction * quantity
        cash -= direction * quantity * price + fee
        slippage += quantity * abs(price - mark)
        fees += fee
        fills.append(dict(common, id="event-" + oid, order_id=oid, price=str(price),
                          type="fill", activity_type="FILL", transaction_time=at,
                          cum_qty=str(quantity), leaves_qty="0"))
    value = held * mark if held else Decimal(0)
    positions = [dict(symbol="SIMULATED", qty=str(held), market_value=str(value))] if held else []
    return dict(orders=orders, fills=fills, positions=positions,
                equity=str(_money(cash + value - _money(borrow))),
                fees=str(_money(fees)), slippage=str(_money(slippage)), borrow=str(_money(borrow)))


class LatchedStop(PermissionError):
    """A terminal paper verdict prohibits further simulated actions."""


class PaperSimulator:
    """One private book per freeze. Only create() may initialize it, at signed genesis."""

    def __init__(self, state: Path, edge: Path, registration: str):
        freeze = receipt.load((state / "edge_registration.json").read_bytes())
        run = receipt.hex_id(freeze["evidence_id"], 32)
        self.db = state / ("paper-simulation-" + run) / "simulation.sqlite"
        self.state, self.edge = state, edge
        self.registration = hashlib.sha256(registration.encode()).hexdigest()
        self.costs = _costs(registration)

    @classmethod
    def create(cls, state, edge, registration):
        sim = cls(state, edge, registration)
        snapshot, _, _, _ = sim._source()
        if snapshot["receipt_sequence"] != 1:
            raise ValueError("can only create a simulator at genesis")
        sim.db.parent.mkdir(mode=0o700, exist_ok=False)
        with closing(sqlite3.connect(sim.db)) as db, db:
            db.execute("CREATE TABLE checkpoint(id INTEGER PRIMARY KEY, data BLOB, digest TEXT)")
            book = dict(registration=sim.registration, costs=list(map(str, sim.costs)),
                        sequence=0, tip=None, events=[], stopped=False)
            db.execute("INSERT INTO checkpoint VALUES(1, ?, ?)", (receipt.canonical(book), receipt.digest(book)))
        sim.sync()
        return sim

    @contextmanager
    def _transaction(self):
        # No implicit reset when a checkpoint is lost. Serialize writes and consume
        # a fill permit in the very same transaction as the event it authorizes.
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            data, digest = db.execute("SELECT data, digest FROM checkpoint WHERE id=1").fetchone()
            book = receipt.load(data)
            if (book["registration"] != self.registration or book["costs"] != list(map(str, self.costs))
                    or receipt.digest(book) != digest):
                raise ValueError("changed registration or damaged simulation checkpoint")
            with localcontext() as ctx:
                ctx.prec = 50
                yield book
            if receipt.digest(book) != digest:
                db.execute("UPDATE checkpoint SET data=?, digest=? WHERE id=1",
                           (receipt.canonical(book), receipt.digest(book)))

    def _source(self):
        # This runs on the verifier side. Never pass a caller-selected edge dict
        # or give a strategy access to private history. Reject interrupted cycles.
        runtime = receipt.load((self.state / "edge_runtime.json").read_bytes())
        state = runtime["registrations"][self.registration]
        run = receipt.hex_id(state["evidence_id"], 32)
        snapshot = state["last_observation"]
        n = snapshot["receipt_sequence"]
        if type(n) is not int or n < 1:
            raise ValueError("invalid receipt sequence")
        history = self.state / "paper-history" / run / "history"
        pair = paper_archive._pair(self.edge)
        freeze = (self.state / "edge_registration.json").read_bytes()
        chain = hashlib.sha256()
        for i in range(1, n + 1):
            archived = paper_archive._pair(history / f"{i:09d}" / "edge.json")
            chain.update(bytes.fromhex(paper_archive._fingerprint(archived)))
        raw = self.state / "edge-pulls" / run
        manifest = (self.edge.parent / "raw" / "EDGE_MANIFEST.sha256").read_bytes()
        expected = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                           for p in sorted(raw.glob("alpaca_*.json"))).encode()
        if (state.get("incomplete") or state["signed_receipts"] is not True
                or manifest != expected or hashlib.sha256(manifest).hexdigest() != snapshot["edge_manifest_sha256"]
                or hashlib.sha256(freeze).hexdigest() != state["freeze_sha256"]
                or state["archive_sha256"] != chain.hexdigest() or pair != archived
                or receipt.load(pair[0]) != snapshot
                or state["max_drawdown_usd_observed"] != snapshot["max_drawdown_usd_observed"]
                or {p.name for p in history.iterdir()} != {f"{i:09d}" for i in range(1, n + 1)}):
            raise ValueError("incomplete or inconsistent signed observation")
        return snapshot, run, state["archive_public"].encode("ascii"), paper_archive._fingerprint(pair)

    def sync(self):
        """Consume each new signed observation, including risk failures. Never clear a stop."""
        with self._transaction() as book:
            snapshot, run, public, fingerprint = self._source()
            if fingerprint == book.get("source"):
                return
            authenticated = receipt.authenticated(self.edge, public, receipt.SOURCE_NAMESPACE)
            row = receipt.project(snapshot)
            if (receipt.load(authenticated) != snapshot or receipt.digest(row) != snapshot["receipt_sha256"]
                    or row["registration_sha256"] != self.registration
                    or row["sequence"] != book["sequence"] + 1 or row["previous_sha256"] != book["tip"]):
                raise ValueError("unexpected signed paper history")
            identity = dict(run=run, signer=hashlib.sha256(public).hexdigest(),
                            revision=row["revision"], start=row["frozen_at"],
                            deadline=row["resolve_by"], max_gap_s=row["max_gap_s"])
            if book["sequence"] == 0:
                book.update(identity=identity, baseline=str(snapshot["baseline_equity_usd"]))
            if identity != book["identity"] or book.get("closed"):
                raise ValueError("paper run or signer changed")
            view = _replay(book, self.costs)
            through = receipt.timestamp(row["through"])
            history = edge_events._history({o["id"]: o for o in view["orders"]},
                                           {f["id"]: f for f in view["fills"]}, through)
            if book["events"]:
                last = receipt.timestamp(book["events"][-1][1])
                if last > through or (view["positions"] and last != through):
                    raise ValueError("mark open exposure through the observation boundary")
            if (snapshot["coverage"]["history"] != history
                    or snapshot["coverage"]["orders"] != len(view["orders"])
                    or snapshot["coverage"]["fill_events"] != len(view["fills"])
                    or Decimal(str(snapshot["equity_usd"])) != Decimal(view["equity"])):
                raise ValueError("signed observation disagrees with simulated events or net equity")
            book.update(sequence=row["sequence"], tip=snapshot["receipt_sha256"], source=fingerprint,
                        observed=row["observed_at"], consumed=False, marked=False,
                        closed=row["closed_at"] is not None,
                        stopped=book["stopped"] or row["drawdown_breached"]
                        or row["verdict"] != "PENDING" or row["closed_at"] is not None)

    def snapshot(self):
        with self._transaction() as book:
            return _replay(book, self.costs)

    def record(self, kind, at, *, reference=None, side=None, quantity=None):
        """Append a synthetic fill, a zero-fill cancellation, or a valuation mark."""
        if kind not in ("fill", "cancel", "mark"):
            raise ValueError("unsupported simulation event")
        if kind != "cancel" and _number(reference) <= 0:
            raise ValueError("positive reference price required")
        if kind == "cancel" and reference is not None:
            raise ValueError("cancellations have no price")
        if kind == "mark":
            if side is not None or quantity is not None:
                raise ValueError("a mark has no side or quantity")
        elif side not in ("buy", "sell") or type(quantity) is not int or not 0 < quantity <= 10**8:
            raise ValueError("expected a side and whole positive units")
        with self._transaction() as book:
            now = receipt.timestamp(at)
            observed = receipt.timestamp(book["observed"])
            deadline = receipt.timestamp(book["identity"]["deadline"])
            _, run, public, fingerprint = self._source()
            if (fingerprint != book["source"] or run != book["identity"]["run"]
                    or hashlib.sha256(public).hexdigest() != book["identity"]["signer"]):
                raise ValueError("new or rolled-back observation, sync required")
            if book["closed"] or book["marked"]:
                raise PermissionError("closed simulation or valuation awaiting a signed observation")
            if kind != "mark" and book["stopped"]:
                raise LatchedStop("paper simulation stopped")
            if kind != "mark" and (book["consumed"] or now >= deadline):
                raise PermissionError("observation consumed or at deadline")
            if (now <= observed or now > deadline
                    or (now - observed).total_seconds() > book["identity"]["max_gap_s"]
                    or (book["events"] and now < receipt.timestamp(book["events"][-1][1]))):
                raise ValueError("stale or out-of-window simulation event")
            book["events"].append([kind, at, reference, side, quantity])
            if kind == "fill":
                book["consumed"] = True
            if kind == "mark":
                book["marked"] = True
            return _replay(book, self.costs)
