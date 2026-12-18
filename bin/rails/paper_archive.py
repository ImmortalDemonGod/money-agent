"""Verifier-only retention and closeout. Nothing in this module performs independent review."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

from . import paper_receipt as receipt
from .paper_receipt import require


def _pair(path: Path):
    signature = Path(str(path) + ".sig")
    for item in (path, signature):
        require(item.is_file() and not item.is_symlink() and not item.parent.is_symlink())
    return path.read_bytes(), signature.read_bytes()


def _fingerprint(pair):
    return hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in pair)).hexdigest()


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _install(folder, name, data, signature, key, namespace):
    """Make both files visible together. Never replace a retained pair."""
    require(not folder.is_symlink() and not folder.exists())
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".pending-") as tmp:
        stage = Path(tmp)
        for filename, payload in ((name, data), (name + ".sig", signature)):
            with (stage / filename).open("xb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        require(receipt.authenticated(stage / name, key, namespace) == data)
        _sync(stage)
        stage.rename(folder)
        _sync(folder.parent)


def _sign(data, signer):
    return subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(signer), "-n", receipt.NAMESPACE],
                          input=data, capture_output=True, check=True, timeout=30).stdout


def retain(state_dir, source, edge, state):
    """Archive before releasing the interruption marker. Validate all records at closure."""
    run_id = receipt.hex_id(state["evidence_id"], 32)
    root = state_dir / "paper-history" / run_id
    require(source.parent.resolve() not in (root.resolve(), *root.resolve().parents))
    signer = state_dir / "verifier_signing_key"
    previous = state.get("last_observation")
    if previous:
        # This private continuity check cannot establish the reviewer's trust.
        require(state["signed_receipts"])
        public = state["archive_public"].encode("ascii")
    else:
        public = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(signer)],
                                stdin=subprocess.DEVNULL, capture_output=True,
                                check=True, timeout=15).stdout
        public = b" ".join(public.split()[:2])
    history = root / "history"
    for directory in (root.parent, root, history):
        directory.mkdir(mode=0o700, exist_ok=True)
        require(not directory.is_symlink() and directory.stat().st_mode & 0o077 == 0)

    def snapshot(n):
        return history / f"{n:09d}" / "edge.json"

    n = edge["receipt_sequence"]
    already_closed = previous and previous.get("cutoff_reached")
    prior_count = previous["receipt_sequence"] if previous else 0
    require(n == prior_count + (0 if already_closed else 1))
    require({p.name for p in history.iterdir() if not p.name.startswith(".pending-")}
            == {f"{i:09d}" for i in range(1, prior_count + 1)})
    # Check the exact bytes of the whole retained prefix, including detached
    # signatures, even after closure. No reviewer pin or SSH process per file.
    chain = hashlib.sha256()
    for i in range(1, prior_count + 1):
        chain.update(bytes.fromhex(_fingerprint(_pair(snapshot(i)))))
    if previous:
        require(chain.hexdigest() == state["archive_sha256"])
    pair = _pair(source)
    require(receipt.load(pair[0]) == edge)
    if already_closed:
        require(previous == edge and _pair(snapshot(n)) == pair)
    else:
        _install(snapshot(n).parent, "edge.json", *pair, public, receipt.SOURCE_NAMESPACE)
        chain.update(bytes.fromhex(_fingerprint(pair)))
    saved = dict(state, archive_public=public.decode("ascii"), archive_sha256=chain.hexdigest())
    if not edge.get("cutoff_reached"):
        return saved, None

    # A complete, privately retained source chain is mandatory. Only packaging
    # the already validated result is retryable without rescoring.
    target = root / "closeout" / "receipt.json"
    if "bundle_sha256" in state:
        require(_fingerprint(_pair(target)) == state["bundle_sha256"])
        return saved, None
    rows = receipt.export_records((snapshot(i) for i in range(1, n + 1)), public)
    receipt.check(rows, edge["source_revision"], edge["registration"]["sha256"], edge["receipt_sha256"])
    data = receipt.canonical(rows)
    if target.parent.exists():
        # A crash can follow atomic release but precede the final checkpoint.
        pair = _pair(target)
        require(receipt.authenticated(target, public, receipt.NAMESPACE) == data)
        require(_pair(target) == pair)
        saved["bundle_sha256"] = _fingerprint(pair)
        return saved, None
    return saved, (target, data, signer, public)


def release(target, data, signer, public):
    signature = _sign(data, signer)
    _install(target.parent, target.name, data, signature, public, receipt.NAMESPACE)
    return _fingerprint((data, signature))
