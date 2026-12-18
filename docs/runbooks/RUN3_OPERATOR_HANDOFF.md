# Run 3 operator handoff

**Paper only.** Run 3 has not started. No customer acquisition, real capital or live orders.

**Pin once at setup. Review at closeout.** The same operator can do both. No fill
waits for a reviewer, manual approval, key handoff or verification service.

## What the verifier does

1. **At setup**, keep the private Ed25519 signing key on the verifier. Pin the
   public key once on the review side through a separate, trusted channel.
   An unsigned start cannot produce a signed history retroactively.
2. **During the run**, the [verifier](../../bin/edge_pnl.py) signs observations
   when provisioned. Before each checkpoint, it [retains a private copy](../../bin/rails/paper_archive.py)
   of each signed snapshot and checks the retained history against the checkpoint.
   The archive survives ledger rotation. Never share source snapshots, private
   state, broker pulls or the signing key.
3. **After the deadline**, the first complete closeout checks the signed chain
   from the freeze through the explicit cutoff. The verifier signs the exact
   scrubbed export under `money-agent-paper-receipt-v1` and installs the two
   files together. No independent review key is needed on the verifier.

Under the verifier’s private `MONEY_AGENT_STATE/paper-history/<evidence_id>/`,
`history/` holds the numbered snapshots. Only `closeout/receipt.json` and
`closeout/receipt.json.sig` are intended for the reviewer. A packaging failure
leaves the closed score and history intact. The [loop](../../bin/verifier_loop.sh)
logs the delay and retries the same closing digest on a later cycle without
another broker pull. A rolled-back ledger or damaged archive requires reconciliation.

## Check a closed run offline

Use the [standalone reviewer](../../bin/rails/paper_receipt.py) with Python and
OpenSSH. Obtain the expected source revision, registration SHA-256 and **closing**
`receipt_sha256` through a trusted channel independent of the bundle. The closing
digest refers to the final record. The file digest is a different value.

```sh
python3 -I bin/rails/paper_receipt.py verify \
  --key "$TRUST/verifier.pub" --revision "$REVISION" \
  --registration "$REGISTRATION" --tip "$CLOSING_TIP" \
  "$BUNDLE/receipt.json"
```

For the optional review display, keep `verifier.pub` and `pins.json` in a
trusted directory separate from the bundle. The JSON object has three string
fields, `revision`, `registration` and `tip`, with the same values as above.
Point `PAPER_REVIEW_TRUST_DIR` there and `PAPER_REVIEW_BUNDLE` at the scrubbed
JSON file. Keep the directories separate with neither inside the other.
[Edge status](../../bin/edge.py) and [supervision](../../bin/supervise.sh)
recheck the exact closed receipt when displaying the score. No approval flag
or review result is written into the ledger. The standalone check works without
a repository checkout, broker account or network connection.

## Read the two results separately

| Situation | Meaning and action |
|---|---|
| Open run, missing reviewer, or delayed public-key handoff | **PROVISIONAL**. Keep the paper logs. A review delay alone does not halt paper operation. |
| Wrong signer, mismatched trusted values, or invalid bundle | **REJECTED**. Investigate the evidence. Never trust a replacement key offered in the bundle. |
| Valid signed receipt | **VERIFIED** applies to receipt integrity. A failed paper score stays `FALSIFIED`. Recalculating performance requires controlled access to the underlying evidence. |
| Operational signature loss, archive damage, incomplete or stale history | Preserve the evidence and existing [guard](../../bin/guard.py) halts. A review cannot clear an operational failure. |

The guard can stop at a positive paper score before closure. A drawdown breach
permanently falsifies the evaluation, even after recovery. The guard reports
`FALSIFIED` without itself enforcing a trading stop. Neither review nor a positive
paper score authorizes real capital.

## Offline simulator prototype

The [adapter](../../bin/rails/paper_simulator.py) has no broker transport, real
instrument input or live mode. The [fixture entrypoint](../../bin/paper_offline.py)
uses the existing private simulator book. The [tests](../../tests/test_paper_closeout.py)
supply a synthetic clock, benchmark and marks. From a clean checkout with
Python 3.11+ and OpenSSH, run the subprocess checks with

```sh
python3 -B tests/test_paper_closeout.py -v OfflineEntrypoint
```

The tests create disposable signed evidence. They do not start Run 3.
The verifier owns setup and creates the book once at signed genesis.
Inside that isolated fixture workspace, each new process runs
`python3 -I -B /path/to/bin/paper_offline.py --offline-v1` and reads one
UTF-8 JSON object from stdin, up to 2048 bytes. The workspace fixes the
paths `private/`, `ledger/edge.json` and `EDGE_REGISTRATION.md`.
The command has no reset, initialization, transport override or default mode.

| Fixture request | Required fields |
|---|---|
| Synchronize the latest signed checkpoint | `kind` set to `sync` |
| Valuation | `kind` set to `mark`, `at`, `reference` |
| Simulated cancellation | `kind` set to `cancel`, `at`, `side`, `quantity` |
| Simulated fill | `kind` set to `fill`, `at`, `side`, `quantity`, `reference` |

Each event first synchronizes the local signed observation. All mutations
go through the same persisted simulator checks. The fixture supplies `at`
as a synthetic UTC timestamp. Exit 0 acknowledges the fixture request only.
Exit 3 reports a latched stop. Exit 2 rejects other invalid requests, missing
evidence or ineligible events. A delayed independent review never grants
or revokes a fill. Acknowledging a checkpoint cannot clear a stop.

The full frozen registration text binds four required lines through its signed
SHA-256. Set `PAPER_MODEL` to `offline-v1` and explicitly supply each decimal
input below, including zeros. Test values are fixtures. No costs have been
selected for an operational evaluation.

| Registration field | Calculation |
|---|---|
| `PAPER_FEE_USD_PER_FILL` | One fixed USD fee for each complete simulated fill. Cancellations cost zero. |
| `PAPER_SLIPPAGE_BPS` | Adverse adjustment to the unadjusted reference price on each side. Round the resulting price to cents, half up. |
| `PAPER_BORROW_BPS_PER_YEAR` | Accrue on the previous marked short notional for elapsed seconds on a 365-day basis. Round cumulative borrow to cents, half up. |

Keep the simulator inside an isolated verifier-owned workspace. Serialize
observations and events. Create one private SQLite book at signed genesis.
Reopen that book on restart. Call `sync()` after every signed observation.
Only fresh, reconciled `PENDING` evidence permits a simulated fill, at most
one per observation. A new valuation must be observed before any further
event. After a risk stop only marks may continue until closure. A closed
book accepts no events. The simulator consumes locally authenticated
checkpoints without requesting an independent review for each fill.

The prototype replays whole units of a single synthetic instrument. It does
not model partial execution, market liquidity or intraperiod price paths.
The receipt authenticates the signed thresholds and result. Reproducing
the costs requires the private event history and frozen inputs. A coordinated
rollback of every local copy needs an independent checkpoint to detect.
Before any operational evaluation, validate the chosen inputs and benchmark,
time source, observation cadence, persistence and exclusive use of the stop
by the intended paper driver. The existing guard and operational verifier
loop have not been changed to run this prototype.
