# Run 3 operator handoff

**Paper only.** Run 3 has not started. No customer acquisition, real capital or live orders.

**Pin once at setup. Review at closeout.** The same operator can do both.
No fill requires a reviewer, manual approval, public-key handoff or network
call to a verification service.

## What happens when

1. **Setup.** Keep the private signing key with the verifier. Save its Ed25519
   public key on the review side through an existing, separately trusted channel.
   Never accept a key supplied by the evidence bundle as its own authority.
   Reconfirm through that channel if the key changes.
2. **During the run.** The [verifier loop](../../bin/verifier_loop.sh#L178-L197)
   records observations. With signing provisioned,
   [the verifier signs them automatically](../../bin/edge_pnl.py#L523-L540).
   Retain each `edge.json` and its `.sig` privately through closure. [Ledger rotation](../../bin/verifier_loop.sh#L249-L267)
   can remove earlier versions. Keep existing [ledger checks](../../bin/truth.py#L69-L107)
   active. Independent receipt review is outside order execution.
3. **Closeout.** Obtain the expected source revision, frozen registration hash
   and closing `receipt_sha256` separately from the bundle. These are run-specific
   checks. On the verifier side, [export](../../bin/rails/paper_receipt.py#L204-L243)
   the ordered signed history. A separate step must sign the exact output under
   `money-agent-paper-receipt-v1`. The reviewer runs `verify` offline on the
   scrubbed bundle and its `.sig` with the pinned key and those three values.

## How to report a result

| Situation | Operator action |
|---|---|
| Only review or public-key handoff is unavailable | Keep paper logs and signed records. Report **provisional — independently unverified**. This delay alone does not halt paper operation. |
| A signature fails, the key conflicts, or broker history is incomplete, stale or inconsistent | Reject the affected evidence and investigate. Preserve the records and all existing operational halts. Never substitute a new key or bypass a failed check. |
| The risk cap was breached | Keep [`FALSIFIED`](../../bin/edge_pnl.py#L495-L504) even after recovery. A signed receipt can confirm a failed evaluation. |
| Receipt checks pass | Report the paper verdict and receipt integrity separately. Recalculating performance requires controlled access to the underlying evidence. |

## Implementation limits

Checked at [993464de](https://github.com/ImmortalDemonGod/money-agent/commit/993464de550d7eb65521c532e3f1d8dfe135d446).
The code allows an unsigned start. Losing an active signer or a signing
failure [blocks checkpoint advancement](../../bin/edge_pnl.py#L248-L261).
Unsigned history cannot pass export. The loop does not automate final bundle
signing or track independent review status.

[The guard](../../bin/guard.py#L339-L372) can stop at a positive paper score
before closure. It reports `FALSIFIED` without itself enforcing a trading stop.
[The status display](../../bin/supervise.sh#L144-L149) can show a positive score
before receipt review. Keep the review label separate from `edge.json`.
Setting `verified` to false solely for a review delay would trigger the
[operational integrity halt](../../bin/guard.py#L32-L47).

**Proposed follow-up.** Automate snapshot retention and closeout signing.
Display independent review separately, defaulting to provisional. Keep guard
and execution decisions unchanged.
