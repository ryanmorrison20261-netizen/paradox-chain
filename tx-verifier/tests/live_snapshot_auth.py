#!/usr/bin/env python3
"""Live GET-only Mempool/Blockstream cross-check plus test-only receiver test.

Generates ephemeral P-256 keys in memory only. It does not create production
trust, persist private keys, access wallets, or contact any signing service.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tools.snapshot_auth import SnapshotAuthError, build_envelope, verify_delivery

DESTINATION = "paradox-vm-mainnet-verifier"
BLOCKSTREAM_BASE = "https://blockstream.info/api"
MAX_BLOCK_RESPONSE = 2 * 1024 * 1024


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def public_pem(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def get_blockstream(url, body_kind):
    for attempt in range(3):
        request = Request(
            url,
            headers={
                "Accept": "application/json, text/plain",
                "User-Agent": "PARADOX-MESH-001-readonly-verifier/1.0",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=10) as response:
                final = urlsplit(response.geturl())
                if final.scheme != "https" or final.hostname != "blockstream.info":
                    raise SystemExit("Blockstream redirected outside the pinned HTTPS host")
                if response.status != 200:
                    raise SystemExit(f"Blockstream returned HTTP {response.status}")
                raw = response.read(MAX_BLOCK_RESPONSE + 1)
                if len(raw) > MAX_BLOCK_RESPONSE:
                    raise SystemExit("Blockstream response exceeds size limit")
                content_type = response.headers.get_content_type()
                if body_kind == "json":
                    if content_type != "application/json":
                        raise SystemExit(f"unexpected Blockstream content type: {content_type}")
                    data = json.loads(raw.decode("utf-8"))
                else:
                    if content_type not in ("text/plain", "application/octet-stream"):
                        raise SystemExit(f"unexpected Blockstream content type: {content_type}")
                    data = raw.decode("utf-8").strip()
                return {
                    "source": "blockstream.info",
                    "url": url,
                    "method": "GET",
                    "http_status": response.status,
                    "content_type": content_type,
                    "body_kind": body_kind,
                    "retrieved_at_utc": utc_now(),
                    "attempts": attempt + 1,
                    "raw_body_sha256": hashlib.sha256(raw).hexdigest(),
                    "raw_body_base64": base64.b64encode(raw).decode("ascii"),
                    "data": data,
                }
        except HTTPError as exc:
            if attempt == 2 or (exc.code != 429 and exc.code < 500):
                raise
            retry_after = exc.headers.get("Retry-After", "")
            try:
                delay = min(max(float(retry_after), 0.0), 3.0)
            except ValueError:
                delay = 0.25 * (2 ** attempt)
            time.sleep(delay)
        except (URLError, TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(0.25 * (2 ** attempt))
    raise SystemExit("Blockstream retry budget exhausted")


def verify_live_block(snapshot, snapshot_bytes):
    records = snapshot["records"]
    by_endpoint = {record["endpoint"]: record["data"] for record in records}
    height = by_endpoint["/blocks/tip/height"]
    tip_hash = by_endpoint["/blocks/tip/hash"]
    blocks = by_endpoint["/v1/blocks"]
    if not blocks:
        raise SystemExit("Mempool returned no recent blocks")
    block = blocks[0]
    if block["height"] != height or block["id"] != tip_hash:
        raise SystemExit("Mempool tip height/hash do not match first recent-block record")
    if len(blocks) > 1 and block["previousblockhash"] != blocks[1]["id"]:
        raise SystemExit("Mempool adjacent previous-block linkage failed")

    header_hex = block.get("extras", {}).get("header")
    if not isinstance(header_hex, str):
        raise SystemExit("Mempool recent-block record has no raw header")
    try:
        header = bytes.fromhex(header_hex)
    except ValueError as exc:
        raise SystemExit("Mempool header is not hex") from exc
    if len(header) != 80:
        raise SystemExit("Bitcoin block header must be exactly 80 bytes")

    version = int.from_bytes(header[0:4], "little")
    previous_hash = header[4:36][::-1].hex()
    merkle_root = header[36:68][::-1].hex()
    timestamp = int.from_bytes(header[68:72], "little")
    bits = int.from_bytes(header[72:76], "little")
    nonce = int.from_bytes(header[76:80], "little")
    digest = hashlib.sha256(hashlib.sha256(header).digest()).digest()
    computed_hash = digest[::-1].hex()
    exponent = (bits >> 24) & 0xFF
    mantissa = bits & 0x007FFFFF
    if mantissa == 0 or (mantissa & 0x00800000) or exponent < 3 or exponent > 32:
        raise SystemExit("invalid compact target in live block header")
    target = mantissa << (8 * (exponent - 3))
    pow_valid = int.from_bytes(digest, "little") <= target

    header_fields = {
        "version": version == block["version"],
        "previousblockhash": previous_hash == block["previousblockhash"],
        "merkle_root": merkle_root == block["merkle_root"],
        "timestamp": timestamp == block["timestamp"],
        "bits": bits == block["bits"],
        "nonce": nonce == block["nonce"],
        "block_hash": computed_hash == block["id"],
        "proof_of_work": pow_valid,
    }
    if not all(header_fields.values()):
        raise SystemExit(f"live header verification failed: {header_fields}")

    blockstream_hash = get_blockstream(
        f"{BLOCKSTREAM_BASE}/block-height/{height}", "text"
    )
    if blockstream_hash["data"] != block["id"]:
        raise SystemExit("Blockstream block-height hash disagrees with Mempool")
    blockstream_block = get_blockstream(
        f"{BLOCKSTREAM_BASE}/block/{block['id']}", "json"
    )
    other = blockstream_block["data"]
    fields = (
        "id", "height", "version", "timestamp", "mediantime", "bits", "nonce",
        "merkle_root", "previousblockhash", "tx_count", "size", "weight",
    )
    comparison = {
        field: {"mempool": block[field], "blockstream": other.get(field), "match": block[field] == other.get(field)}
        for field in fields
    }
    if not all(item["match"] for item in comparison.values()):
        raise SystemExit(f"live provider disagreement: {comparison}")

    return {
        "format": "paradox-mempool-block-crosscheck-v1",
        "checked_at_utc": utc_now(),
        "height": height,
        "block_hash": block["id"],
        "mempool_snapshot_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
        "blockstream_responses": [blockstream_hash, blockstream_block],
        "field_comparison": comparison,
        "header": {
            "header_hex": header_hex,
            "header_sha256": hashlib.sha256(header).hexdigest(),
            "computed_block_hash": computed_hash,
            "proof_of_work_valid": pow_valid,
            "field_checks": header_fields,
            "adjacent_previous_link_valid": len(blocks) > 1 and block["previousblockhash"] == blocks[1]["id"],
        },
        "verified": True,
    }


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

    crosscheck = verify_live_block(snapshot, snapshot_bytes)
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
        "cross_source_verified": True,
        "block_height": crosscheck["height"],
        "block_hash": crosscheck["block_hash"],
        "proof_of_work_valid": crosscheck["header"]["proof_of_work_valid"],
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
    (output_dir / "blockstream-crosscheck.json").write_text(
        json.dumps(crosscheck, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"receipt": receipt, "crosscheck": {
        "verified": crosscheck["verified"],
        "height": crosscheck["height"],
        "block_hash": crosscheck["block_hash"],
        "header_sha256": crosscheck["header"]["header_sha256"],
        "field_matches": all(v["match"] for v in crosscheck["field_comparison"].values()),
    }}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
