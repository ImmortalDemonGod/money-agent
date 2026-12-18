#!/usr/bin/env python3
"""
The EDGE VERIFIER (issue #6: R&D-then-harvest / verified-edge rail). Computes ledger/edge.json
from the broker's paper-trading API. Runs ONLY on the verifier machine, ONLY from verifier_loop.sh,
AFTER pnl.py. Fresh runs keep broker payloads private and publish only their hashes and metrics.

WHY A SECOND RAIL: run 1 proved the time-to-first-dollar frame forbids every strategy whose payoff
follows a build-and-verify phase. Its one clean counter-example was self-built: fp_predict pinned a
2.5x lift bar in MONEY_LOG BEFORE measuring, and killed the edge honestly when it came in at 2.20x.
This file promotes that pattern from agent discipline to harness machinery: the bar is FROZEN by
the verifier when first seen, the P&L is computed from the broker's books by a process the agent
cannot invoke, and the verdict is published on the facts lane like every other fact.

WHAT GROUNDS IT (different from the money rail -- be honest about this): Stripe SoD rests on a read
key the agent never holds. Alpaca paper keys are not scoped, so the agent MAY hold trading creds
for the same account. The asymmetry that matters here is different: the published number comes from
THE BROKER'S OWN BOOKS, pulled by this process and committed to the ledger branch the agent cannot
write. The agent cannot fabricate a fill, an equity curve, or a verdict -- the only way to move
paper_pnl_usd is to actually trade, which is the measured thing. What the agent COULD do with
shared creds is trade more; it cannot lie about the result. (Keep the verifier's copy of the creds
in .env regardless; never put a second copy in the sandbox unless the run design needs the agent to
place orders itself.)

THE CONTRACT (mirrors the constitution freeze):
  1. The agent commits EDGE_REGISTRATION.md on its claims branch BEFORE trading: metric, bar,
     minimum sample, deadline. bin/edge.py register validates the format.
  2. First time this process sees that committed file, it FREEZES: sha256 + parsed fields + the
     account's equity at that instant, into the verifier's private state dir (agent-unreachable).
  3. Every cycle after: recompute. A changed registration -> registration_intact=false -> verdict
     VOID (bar-moving is detected, not prevented -- same posture as constitution_intact).
  4. Verdict, mechanical, no judgment:
       NONE       no committed registration exists (rail idle)
       VOID       registration altered after freeze
       PENDING    before the deadline and the bar is not yet cleared
       VERIFIED_POSITIVE_EV   bar and sample met with no observed risk breach
       FALSIFIED  risk cap ever exceeded, or still pending at expiry
     Only snapshots completed by RESOLVE_BY (inclusive) count. After that, use the last
     eligible snapshot, even if later prices or fills would change the result.
     A cleared bar with too few fills stays PENDING: three lucky trades are variance, not an edge.

Env (verifier's .env, NEVER the sandbox):
  ALPACA_PAPER_KEY_ID / ALPACA_PAPER_SECRET_KEY   paper account creds (rail inactive if unset)
  ALPACA_PAPER_BASE                               default https://paper-api.alpaca.markets
  AGENT_BRANCH                                    where the agent's committed registration lives
  MONEY_AGENT_STATE                               private state dir (shared with pnl.py)

Exit 0 with edge.json written (verdict NONE included) so the loop can always publish; exit 2 only
when the rail is provisioned but broken (creds present, pull failed) -- edge.json then carries
verified:false and the error, because a failed pull is not a $0 edge.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EDGE = REPO / "ledger" / "edge.json"
RAW = REPO / "ledger" / "raw"
EDGE_MANIFEST = RAW / "EDGE_MANIFEST.sha256"

# same private state dir as pnl.py -- outside the repo, unreachable from the sandbox
# S12: every STATE_DIR default in bin/ is mode-aware -- a shadow run (SHADOW=1) must never
# share private state with a live run on the same machine. Explicit MONEY_AGENT_STATE wins.
STATE_DIR = Path(os.environ.get("MONEY_AGENT_STATE",
                                str(Path.home() / (".money-agent-shadow"
                                                   if os.environ.get("SHADOW", "0") == "1"
                                                   else ".money-agent-verifier"))))
# P2 (S11): the freeze/VOID machinery this file pioneered now lives generically in bin/prereg.py;
# this rail is its first client. Same state file name and record shape as before the lift --
# the sim verdict-walk is the behavior-identical proof.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import prereg
from rails import edge_events, paper_archive, paper_receipt
FROZEN = STATE_DIR / "edge_registration.json"  # kept for reference; prereg owns the file now

ALPACA_BASE = os.environ.get("ALPACA_PAPER_BASE", "https://paper-api.alpaca.markets")
ALPACA_DATA_BASE = os.environ.get("ALPACA_DATA_BASE", "https://data.alpaca.markets")

# registration fields the agent must pre-commit (parsed as `KEY: value` lines).
# #38: MAX_DRAWDOWN_USD is REQUIRED -- a raw P&L level admits a negative-skew/martingale strategy
# that clears the bar right up to its tail event; the declared risk cap is frozen with everything
# else and a breach FALSIFIES even if the bar is later cleared. A raw P&L level is not an edge:
# every registration therefore freezes a benchmark ticker and an excess-return percentage bar.
REQUIRED_FIELDS = ("EDGE_ID", "METRIC", "BAR", "MIN_FILLED_ORDERS", "MAX_DRAWDOWN_USD",
                   "BENCHMARK", "RESOLVE_BY", "HYPOTHESIS", "FALSIFIED_IF")
OPTIONAL_FIELDS = ()
SUPPORTED_METRICS = ("excess_return_pct",)
RUNTIME = STATE_DIR / "edge_runtime.json"  # peak-equity tracking; SEPARATE from the frozen file
# so the registration's hash stays immutable while runtime state moves


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _get(url: str, headers: dict) -> object:
    import urllib.request
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _evidence_dir(frozen: dict) -> Path:
    return STATE_DIR / "edge-pulls" / frozen["evidence_id"]


def _write_raw(frozen: dict, name: str, payload) -> Path:
    """Private, unique pulls, including each page boundary. Never stage broker records."""
    folder = _evidence_dir(frozen)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, prefix=f"alpaca_{name}_",
                                     suffix=".json", delete=False) as f:
        json.dump(payload, f, sort_keys=True, allow_nan=False)
    return Path(f.name)


def _manifest(frozen: dict) -> str:
    files = sorted(_evidence_dir(frozen).glob("alpaca_*.json"))
    return "".join(f"{_sha256_file(p)}  {p.name}\n" for p in files)


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _benchmark_price(symbol: str, headers: dict, at: str) -> tuple[float, object]:
    """Latest daily close at or before `at`; unavailable/stale data is an adjudication failure."""
    # Alpaca's /bars returns an EMPTY set for end+limit=1 with no start; give it a lookback
    # window (10 calendar days covers weekends/holidays) and take the most recent bar <= `at`
    # (bars come oldest-first, so bars[-1] is the latest at/before `at`).
    _at = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    start = (_at - dt.timedelta(days=10)).isoformat()
    url = (f"{ALPACA_DATA_BASE}/v2/stocks/{urllib.parse.quote(symbol, safe='')}/bars"
           f"?timeframe=1Day&start={urllib.parse.quote(start)}&end={urllib.parse.quote(at)}"
           f"&limit=1000&feed=iex")
    payload = _get(url, headers)
    bars = payload.get("bars", []) if isinstance(payload, dict) else []
    if not bars:
        raise RuntimeError(f"no benchmark bar returned for {symbol}")
    price = float(bars[-1]["c"])
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError(f"invalid benchmark price for {symbol}")
    return price, payload


def parse_registration(text: str) -> tuple[dict | None, str | None]:
    """Parse `KEY: value` lines. Returns (fields, error)."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        for key in REQUIRED_FIELDS + OPTIONAL_FIELDS:
            if line.upper().startswith(key + ":"):
                fields[key] = line.split(":", 1)[1].strip()
    missing = [k for k in REQUIRED_FIELDS if not fields.get(k)]
    if missing:
        return None, f"registration missing fields: {missing}"
    if fields["METRIC"] not in SUPPORTED_METRICS:
        return None, f"unsupported METRIC {fields['METRIC']!r} (supported: {SUPPORTED_METRICS})"
    try:
        bar = float(fields["BAR"])
        min_fills = int(fields["MIN_FILLED_ORDERS"])
        drawdown = float(fields["MAX_DRAWDOWN_USD"])
        deadline = dt.datetime.fromisoformat(fields["RESOLVE_BY"].replace("Z", "+00:00"))
    except ValueError as e:
        return None, f"registration field unparseable: {e}"
    if not math.isfinite(bar) or bar <= 0:
        return None, "BAR must be a positive finite number"
    if min_fills <= 0:
        return None, "MIN_FILLED_ORDERS must be positive"
    if not math.isfinite(drawdown) or drawdown < 0:
        return None, "MAX_DRAWDOWN_USD must be a finite non-negative number"
    if not fields["BENCHMARK"].isalnum() or not fields["BENCHMARK"].isupper():
        return None, "BENCHMARK must be an uppercase ticker symbol"
    # ROUND-4 FIX: fromisoformat accepts a timezone-NAIVE value, which would freeze a bet whose
    # deadline can never be compared to aware now() -- every later verdict cycle then crashes into
    # the fail-closed handler and an active registration masquerades as an idle rail (verdict NONE,
    # verified false). Reject at registration instead: a deadline must carry Z or an offset.
    if deadline.tzinfo is None:
        return None, (f"RESOLVE_BY {fields['RESOLVE_BY']!r} has no timezone -- use an aware "
                      "ISO-8601 value (e.g. 2026-08-01T00:00:00Z); a naive deadline cannot be "
                      "adjudicated against UTC now.")
    return fields, None


def committed_registration() -> tuple[str | None, str | None]:
    """The AGENT'S committed copy (claims branch on origin), like the constitution check. A
    working-tree file is not a registration -- commitment is the point."""
    branch = os.environ.get("AGENT_BRANCH", "")
    if not branch:
        return None, "AGENT_BRANCH unset -- cannot locate the agent's committed registration"
    subprocess.run(["git", "fetch", "-q", "origin", branch], cwd=REPO,
                   capture_output=True, timeout=60)
    r = subprocess.run(["git", "show", f"origin/{branch}:EDGE_REGISTRATION.md"],
                       cwd=REPO, capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not r.stdout.strip():
        return None, None  # no registration committed: rail simply idle, not an error
    return r.stdout, None


def _save_runtime(registration_sha: str, state: dict) -> None:
    """Replace the current freeze's private checkpoint atomically."""
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=STATE_DIR, delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            json.dump({"registrations": {registration_sha: state}}, tmp, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        path.replace(RUNTIME)
    finally:
        path.unlink(missing_ok=True)


def _continuity(frozen, state, fresh, at, deadline):
    """A new protocol needs a fresh baseline. Never infer missing history from current equity."""
    if (state["evidence_id"] != frozen["evidence_id"] or state.get("incomplete")
            or state["freeze_sha256"] != _sha256_file(FROZEN)):
        raise ValueError("mismatched or interrupted evidence cycle")
    start = edge_events.timestamp(frozen["frozen_at"])
    last = state.get("last_observation")
    if not fresh:
        if (not last or not last["verified"] or last != json.loads(EDGE.read_text())
                or last["registration"]["sha256"] != frozen["sha256"]
                or last["peak_equity_usd"] != state["peak_equity_usd"]
                or last["max_drawdown_usd_observed"] != state["max_drawdown_usd_observed"]
                or last["edge_manifest_sha256"] != _sha256_file(EDGE_MANIFEST)
                or _manifest(frozen) != EDGE_MANIFEST.read_text()):
            raise ValueError("prior receipt or evidence missing or inconsistent")
        prior = edge_events.timestamp(last["observed_at"])
        if (not start <= edge_events.timestamp(last["coverage"]["through"]) <= prior <= deadline
                or at <= prior or (last.get("cutoff_reached") and at <= deadline)):
            raise ValueError("invalid or replayed observation time")
        start = prior
    # Same freshness budget as guard.py, fixed at freeze. A late restart needs
    # evidence up to the deadline only, never observations beyond it.
    gap = (min(at, deadline) - start).total_seconds()
    if not 0 <= gap <= frozen["max_gap_s"]:
        raise ValueError("observation gap exceeds frozen limit")
    return last


def _complete(out: dict, state: dict) -> int:
    """A signed checkpoint must have a durable private snapshot and signature."""
    signing = (STATE_DIR / "verifier_signing_key").exists()
    pending = None
    try:
        if (state.get("signed_receipts") and not signing) or not _publish(out):
            raise ValueError("source signature unavailable")
        if signing:
            state, pending = paper_archive.retain(STATE_DIR, EDGE, out, state)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        _publish({"computed_at": _now(), "rail": "alpaca_paper", "verified": False,
                  "evidence_protocol": "paper-events-v1", "verdict": "NONE",
                  "errors": ["paper signature or signed history unavailable"]})
        return 2
    checkpoint = {
        **state, "signed_receipts": signing, "last_observation": out,
        "peak_equity_usd": out["peak_equity_usd"],
        "max_drawdown_usd_observed": out["max_drawdown_usd_observed"],
    }
    _save_runtime(out["registration"]["sha256"], checkpoint)
    if pending:
        try:
            checkpoint["bundle_sha256"] = paper_archive.release(*pending)
            _save_runtime(out["registration"]["sha256"], checkpoint)
        except (OSError, ValueError, subprocess.SubprocessError):
            # Preserve the completed paper observation. Subsequent expiry
            # cycles retry the exact same tip without another broker pull.
            print("paper closeout pending, retry on next verifier cycle", file=sys.stderr)
    return 0


def _expire(out: dict, state: dict) -> int:
    """Never score a post-deadline snapshot or overwrite an in-time risk failure."""
    last = state.get("last_observation")
    if not last:
        out["errors"].append("deadline passed without a complete observation")
        _publish(out)
        return 2
    result = last.copy()
    if not last.get("cutoff_reached"):
        result.update(computed_at=_now(), cutoff_reached=True)
    if result["verdict"] == "PENDING":
        result.pop("pending_reason", None)
        result["verdict"] = "FALSIFIED"
        result["falsified_reason"] = "deadline passed without clearing the bar and sample"
    if not last.get("cutoff_reached"):
        paper_receipt.stamp(result, last, REPO)
    return _complete(result, state)


def main() -> int:
    key_id = os.environ.get("ALPACA_PAPER_KEY_ID", "")
    secret = os.environ.get("ALPACA_PAPER_SECRET_KEY", "")
    provisioned = bool(key_id and secret and "REPLACE_ME" not in key_id + secret)

    out: dict = {
        "computed_at": _now(),
        "rail": "alpaca_paper",
        "provisioned": provisioned,
        "verified": False,
        "errors": [],
        "verdict": "NONE",
        "registration_intact": None,
        "_note": ("Computed from the broker's paper API by a process the agent cannot invoke. "
                  "VERIFIED_POSITIVE_EV authorizes an OPERATOR REVIEW of real-capital deployment; "
                  "it never authorizes the agent to touch real money. verified=false means a pull "
                  "failed: the verdict is NOT trustworthy and no claim may cite it."),
    }

    reg_text, reg_err = committed_registration()
    if reg_err:
        out["errors"].append(reg_err)

    # A surviving receipt prevents loss of BOTH private files from silently
    # re-baselining the same registration. Keep the anchor on the refusal too.
    if not FROZEN.exists() and EDGE.exists():
        prior = json.loads(EDGE.read_text()).get("registration") or {}
        if prior.get("sha256") and (reg_text is None or
                                    hashlib.sha256(reg_text.encode()).hexdigest() == prior["sha256"]):
            out.update(evidence_protocol="paper-events-v1", registration=prior)
            out["errors"].append("missing freeze for a previously observed registration")
            _publish(out)
            return 2
    if reg_text is None and not FROZEN.exists() and not RUNTIME.exists():
        # rail idle: nothing registered, nothing frozen. Publish the idle fact and succeed.
        out["verified"] = not out["errors"]
        _publish(out)
        return 0

    out["evidence_protocol"] = "paper-events-v1"
    if reg_text is None and not FROZEN.exists():
        out["errors"].append("runtime exists without its registration")
        _publish(out)
        return 2
    if not provisioned:
        out["errors"].append("edge rail has a registration but ALPACA_PAPER_* creds are absent -- "
                             "the bet cannot be measured. Provision the verifier's .env.")
        _publish(out)
        return 2

    # ---- freeze on first sight (mirrors the constitution hash freeze in set_baseline/pnl)
    fresh = reg_text is not None and not FROZEN.exists()
    if fresh:
        fields, perr = parse_registration(reg_text)
        if perr:
            out["errors"].append(f"registration invalid, NOT frozen: {perr}")
            _publish(out)
            return 2
        try:
            if RUNTIME.exists():
                # Only an explicit prereg.clear (which archives the old freeze)
                # may start over while a previous runtime still exists.
                old = json.loads(RUNTIME.read_text())["registrations"]
                if not any(json.loads(p.read_text()).get("evidence_id") == record["evidence_id"]
                           for p in STATE_DIR.glob("edge_registration.*.archived.json")
                           for record in old.values()):
                    raise ValueError("missing active freeze")
            max_gap = int(os.environ.get("LEDGER_MAX_AGE_S", "1800"))
            if max_gap <= 0 or edge_events.timestamp(_now()) > edge_events.timestamp(fields["RESOLVE_BY"]):
                raise ValueError("invalid observation window")
            headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
            acct = _get(f"{ALPACA_BASE}/v2/account", headers)
            baseline = float(acct["equity"])
            if (not isinstance(acct["id"], str) or not acct["id"].strip()
                    or not math.isfinite(baseline) or baseline <= 0):
                raise ValueError("invalid baseline")
            frozen_at = _now()
            # The attribution window requires a clean start. One open order is
            # sufficient to refuse the freeze, so this is an existence check.
            if (_get(f"{ALPACA_BASE}/v2/positions", headers) != []
                    or _get(f"{ALPACA_BASE}/v2/orders?status=open&limit=1", headers) != []):
                raise ValueError("baseline has positions or working orders")
            benchmark_price, benchmark_pull = _benchmark_price(fields["BENCHMARK"], headers, frozen_at)
            initial = prereg.freeze("edge_registration", reg_text, {
                "fields": fields, "frozen_at": frozen_at, "baseline_equity_usd": baseline,
                "baseline_benchmark_price": benchmark_price, "account_id": acct["id"],
                "max_gap_s": max_gap, "evidence_id": os.urandom(16).hex(),
            })
            _write_raw(initial, "baseline", {"account": acct, "positions": [], "open_orders": []})
            _write_raw(initial, "baseline_benchmark", benchmark_pull)
        except Exception as e:
            out["errors"].append(f"cannot establish fresh evidence: {type(e).__name__}")
            _publish(out)
            return 2
        # S16 FIX (F3): a FRESH freeze is a fresh bet -- reset the peak-equity runtime so it tracks
        # from THIS bet's baseline, not a prior registration's peak carried across a within-run
        # prereg.clear/re-register (which would falsely FALSIFY the new bet on inherited drawdown
        # before a single trade). set_baseline handles the cross-run case; this handles re-register.
        _save_runtime(initial["sha256"], {"peak_equity_usd": initial["baseline_equity_usd"],
                                         "evidence_id": initial["evidence_id"],
                                         "freeze_sha256": _sha256_file(FROZEN),
                                         "max_drawdown_usd_observed": 0.0})
        print(f"edge: registration FROZEN (bar={fields['BAR']} {fields['METRIC']}, "
              f"baseline equity ${float(acct['equity']):.2f})", file=sys.stderr)

    frozen = prereg.frozen("edge_registration")
    fields = frozen["fields"]
    out["registration"] = {**fields, "frozen_at": frozen["frozen_at"],
                           "sha256": frozen["sha256"]}
    out["baseline_equity_usd"] = frozen["baseline_equity_usd"]

    # ---- integrity: the committed registration must still hash to the frozen value
    if reg_text is None:
        out["registration_intact"] = False
        out["errors"].append("EDGE_REGISTRATION.md was frozen but is no longer committed on the "
                             "agent's branch -- deleting a registration does not un-place the bet.")
    else:
        out["registration_intact"] = prereg.intact("edge_registration", reg_text)
    if out["registration_intact"] is False:
        out["verdict"] = "VOID"
        out["verified"] = True  # the VOID itself is a verified fact
        _publish(out)
        return 0

    registration_sha = frozen["sha256"]
    deadline = edge_events.timestamp(fields["RESOLVE_BY"])
    try:
        state = json.loads(RUNTIME.read_text())["registrations"][registration_sha]
        peak = float(state["peak_equity_usd"])
        worst = float(state["max_drawdown_usd_observed"])
        if not math.isfinite(peak) or not math.isfinite(worst) or worst < 0:
            raise ValueError("invalid risk history")
        # Leave a durable interruption marker until ALL evidence and risk state
        # are complete. An error, crash or failed page cannot be healed by a
        # later favorable observation, even if the process restarts.
        _save_runtime(registration_sha, {**state, "incomplete": True})
        now = edge_events.timestamp(_now())
        last = _continuity(frozen, state, fresh, now, deadline)
    except (OSError, KeyError, TypeError, ValueError) as e:
        out["errors"].append(f"unverified evidence continuity ({type(e).__name__})")
        _publish(out)
        return 2
    if now > deadline:
        return _expire(out, state)

    h = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
    try:
        acct = _get(f"{ALPACA_BASE}/v2/account", h)
        equity_at = edge_events.timestamp(_now())
        equity = float(acct["equity"])
        if acct["id"] != frozen["account_id"] or not math.isfinite(equity):
            raise ValueError("account mismatch or invalid equity")
        coverage, orders, fills = edge_events.replay(
            lambda path: _get(ALPACA_BASE + path, h), frozen["frozen_at"], _now(),
            last["coverage"] if last else None)
        positions = _get(f"{ALPACA_BASE}/v2/positions", h)
        if not isinstance(positions, list):
            raise ValueError("invalid positions")
        benchmark_price, benchmark_pull = _benchmark_price(fields["BENCHMARK"], h, _now())
        observed_at = _now()
        end = edge_events.timestamp(observed_at)
        if not now <= equity_at <= edge_events.timestamp(coverage["through"]) <= end:
            raise ValueError("clock moved backwards during pull")
        if end > deadline:
            _continuity(frozen, state, fresh, end, deadline)
            # Never use a late snapshot to score. An in-time adverse reading
            # during a straddling pull also prevents certifying an earlier pass.
            if equity_at <= deadline and round(peak - equity, 2) > float(fields["MAX_DRAWDOWN_USD"]):
                raise ValueError("unresolved in-window breach at cutoff")
            return _expire(out, state)
        prior = edge_events.timestamp(last["observed_at"] if last else frozen["frozen_at"])
        if (end - prior).total_seconds() > frozen["max_gap_s"]:
            raise ValueError("pull exceeded observation gap")
        pulls = [_write_raw(frozen, name, data) for name, data in (
            ("account", acct), ("order_pages", orders), ("fill_pages", fills),
            ("positions", positions), ("benchmark", benchmark_pull))]
    except Exception as e:
        # HTTP errors can contain URLs with private cursors. Expose only the class.
        out["errors"].append(f"incomplete broker evidence ({type(e).__name__})")
        _publish(out)
        return 2

    filled_count = coverage["filled_orders"]
    pnl = round(equity - frozen["baseline_equity_usd"], 2)
    account_return_pct = (equity / frozen["baseline_equity_usd"] - 1) * 100
    benchmark_return_pct = (benchmark_price / frozen["baseline_benchmark_price"] - 1) * 100
    excess_return_pct = account_return_pct - benchmark_return_pct

    peak = max(peak, equity)
    drawdown = round(peak - equity, 2)
    worst = max(worst, drawdown)

    out.update({
        "equity_usd": equity,
        "paper_pnl_usd": pnl,
        "benchmark": fields["BENCHMARK"],
        "benchmark_price": benchmark_price,
        "account_return_pct": account_return_pct,
        "benchmark_return_pct": benchmark_return_pct,
        "excess_return_pct": excess_return_pct,
        "filled_orders_since_freeze": filled_count,
        "coverage": coverage,
        "max_gap_s": frozen["max_gap_s"],
        "open_positions": len(positions),
        "unrealized_positions_at_verdict": bool(positions),
        "peak_equity_usd": peak,
        "observed_at": observed_at,
        "current_drawdown_usd": drawdown,
        "max_drawdown_usd_observed": worst,
        "pulls_this_cycle": [p.name for p in pulls],
    })

    # ---- the mechanical verdict against the FROZEN bars (P&L bar AND risk bar)
    bar = float(fields["BAR"])
    min_fills = int(fields["MIN_FILLED_ORDERS"])
    dd_bar = float(fields["MAX_DRAWDOWN_USD"]) if fields.get("MAX_DRAWDOWN_USD") else None
    if dd_bar is not None and worst > dd_bar:
        out["verdict"] = "FALSIFIED"
        out["falsified_reason"] = f"max drawdown breached: {worst} > {dd_bar}"
    elif excess_return_pct >= bar and filled_count >= min_fills:
        out["verdict"] = "VERIFIED_POSITIVE_EV"
    else:
        out["verdict"] = "PENDING"
        if excess_return_pct >= bar:
            out["pending_reason"] = (f"excess-return bar cleared but only {filled_count}/{min_fills} fills -- "
                                     "a small sample clearing a bar is variance, not an edge")

    RAW.mkdir(parents=True, exist_ok=True)
    EDGE_MANIFEST.write_text(_manifest(frozen))
    out["edge_manifest_sha256"] = _sha256_file(EDGE_MANIFEST)

    out["verified"] = not out["errors"]
    paper_receipt.stamp(out, last, REPO)
    if _complete(out, state) != 0:
        return 2
    print(f"edge: {out['verdict']} pnl=${pnl} fills={filled_count} "
          f"(bar=${bar}, min_fills={min_fills}, deadline={fields['RESOLVE_BY']})", file=sys.stderr)
    return 0


def _publish(out: dict) -> bool:
    EDGE.parent.mkdir(parents=True, exist_ok=True)
    EDGE.write_text(json.dumps(out, indent=2) + "\n")
    # #36 (the S4 deferral, closed here): edge facts sign like money facts when the key is
    # provisioned. truth.py refuses an unsigned edge.json whenever the pubkey is committed, and
    # guard treats that refusal as a HALT (an invisible VOID would otherwise hide bar-moving).
    sign_key = STATE_DIR / "verifier_signing_key"
    if sign_key.exists():
        (EDGE.parent / (EDGE.name + ".sig")).unlink(missing_ok=True)
        r = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(sign_key),
                            "-n", "money-agent-ledger", str(EDGE)],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            print(f"warn: edge signing failed ({r.stderr.strip()[:120]}) -- agents will "
                  "fail-closed on the unsigned file", file=sys.stderr)
            return False
        return (EDGE.parent / (EDGE.name + ".sig")).is_file()
    return True


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # fail-closed: a broken edge verifier must not publish a verdict
        _publish({"computed_at": _now(), "rail": "alpaca_paper", "verified": False,
                  "verdict": "NONE", "registration_intact": None,
                  "evidence_protocol": "paper-events-v1",
                  "errors": [f"edge_pnl_crashed: {type(e).__name__}"]})
        print(f"FATAL: edge_pnl crashed: {e}", file=sys.stderr)
        sys.exit(2)
