#!/usr/bin/env python3
"""End-to-end test-only signing/receiver check for a real live Mempool snapshot.

Generates ephemeral P-256 keys in memory only. It does not create production
trust, persist private keys, access wallets, or contact any signing service.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tools.snapshot_auth import SnapshotAuthError, build_envelope, verify_delivery

DESTINATION = "paradox-vm-mainnet-verifier"


def public_pem(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    snapshot_path = Path(args.snapshot)
    snapshot_bytes = snapshot_path.read_bytes()
    snapshot = json.loads(snapshot_bytes)
    if snapshot.get("format") != "paradox-mempool-snapshot-v1":
        raise SystemExit("unexpected live snapshot format")
    if len(snapshot.get("records", [])) != 6:
        raise SystemExit("expected six live read-only Mempool records")
    if any(record.get("method") != "GET" for record in snapshot["records"]):
        raise SystemExit("non-GET record found in live snapshot")

    keys = {
        "ci-ephemeral-a": ec.generate_private_key(ec.SECP256R1()),
        "ci-ephemeral-b": ec.generate_private_key(ec.SECP256R1()),
    }
    trust = {
        "format": "paradox-snapshot-trust-v1",
        "environment": "test",
        "threshold": 2,
        "signers": [
            {"id": signer_id, "public_key_pem": public_pem(key)}
            for signer_id, key in keys.items()
        ],
    }
    now = datetime.now(timezone.utc)
    nonce = secrets.token_hex(32)
    envelope = build_envelope(
        snapshot_bytes,
        trust,
        keys,
        destination_id=DESTINATION,
        now=now,
        ttl_seconds=180,
        nonce=nonce,
        allow_test_trust=True,
    )

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    ledger_path = output_dir / "nonce-ledger.json"
    receipt = verify_delivery(
        snapshot_bytes,
        envelope,
        trust,
        expected_destination_id=DESTINATION,
        nonce_ledger_path=ledger_path,
        now=now + timedelta(milliseconds=1),
        allow_test_trust=True,
    )
    try:
        verify_delivery(
            snapshot_bytes,
            envelope,
            trust,
            expected_destination_id=DESTINATION,
            nonce_ledger_path=ledger_path,
            now=now + timedelta(milliseconds=2),
            allow_test_trust=True,
        )
    except SnapshotAuthError as exc:
        if "replayed delivery nonce" not in str(exc):
            raise
        replay_rejected = True
    else:
        raise SystemExit("replayed envelope was accepted")

    receipt = {
        **receipt,
        "test_only": True,
        "ephemeral_keys": True,
        "private_keys_written": False,
        "replay_rejected": replay_rejected,
    }
    (output_dir / "public-test-trust.json").write_text(
        json.dumps(trust, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (output_dir / "delivery-envelope.json").write_text(
        json.dumps(envelope, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (output_dir / "receiver-receipt.json").write_text(
        json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
