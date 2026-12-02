import base64
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tools.mempool_adapter import canonical_json, sha256_hex
from tools.snapshot_auth import (
    LEDGER_FORMAT,
    SnapshotAuthError,
    build_envelope,
    verify_delivery,
)

NOW = datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)
DESTINATION = "paradox-vm-mainnet-verifier"


def public_pem(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def make_snapshot_bytes():
    raw = b'{"count":1,"total_fee":3,"vsize":2}'
    record = {
        "source": "mempool.space",
        "endpoint": "/mempool",
        "url": "https://mempool.space/api/mempool",
        "method": "GET",
        "http_status": 200,
        "content_type": "application/json",
        "body_kind": "json",
        "retrieved_at_utc": "2026-12-02T02:29:00.000Z",
        "attempts": 1,
        "raw_body_sha256": sha256_hex(raw),
        "raw_body_base64": base64.b64encode(raw).decode("ascii"),
        "data": {"count": 1, "total_fee": 3, "vsize": 2},
    }
    snapshot = {
        "format": "paradox-mempool-snapshot-v1",
        "provider": "mempool.space",
        "created_at_utc": "2026-12-02T02:29:00.000Z",
        "request_policy": {"method": "GET-only"},
        "records": [record],
    }
    snapshot["manifest_sha256"] = sha256_hex(canonical_json(snapshot))
    return json.dumps(snapshot, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def make_trust():
    keys = {
        "guardian-a": ec.generate_private_key(ec.SECP256R1()),
        "guardian-b": ec.generate_private_key(ec.SECP256R1()),
        "guardian-c": ec.generate_private_key(ec.SECP256R1()),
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
    return trust, keys


def sign_body(body, keys):
    payload = canonical_json({key: body[key] for key in (
        "format", "snapshot_sha256", "issued_at_utc",
        "expires_at_utc", "nonce", "destination_id"
    )})
    signatures = []
    for signer_id, key in keys.items():
        signatures.append({
            "signer_id": signer_id,
            "alg": "ES256",
            "signature_b64": base64.b64encode(
                key.sign(payload, ec.ECDSA(hashes.SHA256()))
            ).decode("ascii"),
        })
    return {**body, "signatures": signatures}


class SnapshotAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "used-nonces.json"
        self.snapshot = make_snapshot_bytes()
        self.trust, self.keys = make_trust()
        self.envelope = build_envelope(
            self.snapshot,
            self.trust,
            {"guardian-a": self.keys["guardian-a"], "guardian-b": self.keys["guardian-b"]},
            destination_id=DESTINATION,
            now=NOW,
            ttl_seconds=120,
            nonce="a" * 64,
            allow_test_trust=True,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, snapshot=None, envelope=None, trust=None, now=NOW):
        return verify_delivery(
            self.snapshot if snapshot is None else snapshot,
            self.envelope if envelope is None else envelope,
            self.trust if trust is None else trust,
            expected_destination_id=DESTINATION,
            nonce_ledger_path=self.ledger,
            now=now,
            allow_test_trust=True,
        )

    def test_threshold_signature_verifies_and_consumes_nonce(self):
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["threshold"], 2)
        self.assertEqual(result["signers"], ["guardian-a", "guardian-b"])
        self.assertTrue(self.ledger.exists())
        ledger = json.loads(self.ledger.read_text())
        self.assertEqual(ledger["format"], LEDGER_FORMAT)
        self.assertEqual(len(ledger["nonces"]), 1)

    def test_replay_is_rejected(self):
        self.verify()
        with self.assertRaisesRegex(SnapshotAuthError, "replayed"):
            self.verify()

    def test_snapshot_byte_tamper_is_rejected(self):
        with self.assertRaisesRegex(SnapshotAuthError, "SHA-256"):
            self.verify(snapshot=self.snapshot + b" ")

    def test_snapshot_raw_body_tamper_is_rejected_even_if_outer_manifest_is_recomputed(self):
        value = json.loads(self.snapshot)
        raw = base64.b64decode(value["records"][0]["raw_body_base64"])
        value["records"][0]["raw_body_base64"] = base64.b64encode(raw + b" ").decode()
        unsigned = dict(value)
        unsigned.pop("manifest_sha256", None)
        value["manifest_sha256"] = sha256_hex(canonical_json(unsigned))
        tampered = json.dumps(value, sort_keys=True).encode()
        with self.assertRaisesRegex(SnapshotAuthError, "snapshot integrity"):
            self.verify(snapshot=tampered)

    def test_wrong_destination_is_rejected(self):
        with self.assertRaisesRegex(SnapshotAuthError, "destination mismatch"):
            verify_delivery(
                self.snapshot, self.envelope, self.trust,
                expected_destination_id="different-vm",
                nonce_ledger_path=self.ledger, now=NOW, allow_test_trust=True,
            )

    def test_expired_envelope_is_rejected(self):
        with self.assertRaisesRegex(SnapshotAuthError, "expired"):
            self.verify(now=NOW + timedelta(seconds=121))

    def test_future_envelope_is_rejected(self):
        future = build_envelope(
            self.snapshot, self.trust,
            {"guardian-a": self.keys["guardian-a"], "guardian-b": self.keys["guardian-b"]},
            destination_id=DESTINATION,
            now=NOW + timedelta(seconds=60),
            nonce="b" * 64,
            allow_test_trust=True,
        )
        with self.assertRaisesRegex(SnapshotAuthError, "future"):
            self.verify(envelope=future)

    def test_invalid_signature_is_rejected(self):
        changed = json.loads(json.dumps(self.envelope))
        sig = bytearray(base64.b64decode(changed["signatures"][0]["signature_b64"]))
        sig[-1] ^= 1
        changed["signatures"][0]["signature_b64"] = base64.b64encode(sig).decode()
        with self.assertRaisesRegex(SnapshotAuthError, "signature verification failed"):
            self.verify(envelope=changed)

    def test_untrusted_signer_is_rejected(self):
        changed = json.loads(json.dumps(self.envelope))
        changed["signatures"][0]["signer_id"] = "not-trusted"
        with self.assertRaisesRegex(SnapshotAuthError, "untrusted signer"):
            self.verify(envelope=changed)

    def test_duplicate_signer_is_rejected(self):
        changed = json.loads(json.dumps(self.envelope))
        changed["signatures"][1] = dict(changed["signatures"][0])
        with self.assertRaisesRegex(SnapshotAuthError, "duplicate signer"):
            self.verify(envelope=changed)

    def test_signature_threshold_is_enforced(self):
        body = {key: self.envelope[key] for key in (
            "format", "snapshot_sha256", "issued_at_utc",
            "expires_at_utc", "nonce", "destination_id"
        )}
        under_signed = sign_body(body, {"guardian-a": self.keys["guardian-a"]})
        with self.assertRaisesRegex(SnapshotAuthError, "threshold not met"):
            self.verify(envelope=under_signed)

    def test_demo_trust_is_rejected(self):
        demo = dict(self.trust, demo=True)
        with self.assertRaisesRegex(SnapshotAuthError, "demo trust"):
            self.verify(trust=demo)

    def test_test_trust_is_rejected_by_default(self):
        with self.assertRaisesRegex(SnapshotAuthError, "test trust"):
            verify_delivery(
                self.snapshot, self.envelope, self.trust,
                expected_destination_id=DESTINATION,
                nonce_ledger_path=self.ledger, now=NOW,
            )

    def test_missing_production_approval_reference_is_rejected(self):
        prod = dict(self.trust, environment="production")
        with self.assertRaisesRegex(SnapshotAuthError, "approval_reference"):
            self.verify(trust=prod)

    def test_build_requires_threshold(self):
        with self.assertRaisesRegex(SnapshotAuthError, "threshold not met"):
            build_envelope(
                self.snapshot, self.trust,
                {"guardian-a": self.keys["guardian-a"]},
                destination_id=DESTINATION, now=NOW, allow_test_trust=True,
            )

    def test_build_rejects_private_key_not_matching_trust(self):
        rogue = ec.generate_private_key(ec.SECP256R1())
        with self.assertRaisesRegex(SnapshotAuthError, "does not match"):
            build_envelope(
                self.snapshot, self.trust,
                {"guardian-a": rogue, "guardian-b": self.keys["guardian-b"]},
                destination_id=DESTINATION, now=NOW, allow_test_trust=True,
            )

    def test_build_rejects_invalid_ttl(self):
        with self.assertRaisesRegex(SnapshotAuthError, "ttl_seconds"):
            build_envelope(
                self.snapshot, self.trust,
                {"guardian-a": self.keys["guardian-a"], "guardian-b": self.keys["guardian-b"]},
                destination_id=DESTINATION, now=NOW, ttl_seconds=301, allow_test_trust=True,
            )

    def test_corrupt_nonce_ledger_fails_closed(self):
        self.ledger.write_text("{not-json", encoding="utf-8")
        with self.assertRaisesRegex(SnapshotAuthError, "not valid UTF-8 JSON"):
            self.verify()

    def test_concurrent_replay_allows_exactly_one_consumer(self):
        barrier = threading.Barrier(2)

        def attempt():
            barrier.wait()
            try:
                verify_delivery(
                    self.snapshot, self.envelope, self.trust,
                    expected_destination_id=DESTINATION,
                    nonce_ledger_path=self.ledger,
                    now=NOW,
                    allow_test_trust=True,
                )
                return "PASS"
            except SnapshotAuthError as exc:
                if "replayed" in str(exc):
                    return "REPLAY"
                return f"ERROR:{exc}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(results), ["PASS", "REPLAY"])

    def test_envelope_unknown_field_is_rejected(self):
        changed = dict(self.envelope, extra="not-signed")
        with self.assertRaisesRegex(SnapshotAuthError, "unexpected fields"):
            self.verify(envelope=changed)

    def test_malformed_nonce_is_rejected(self):
        changed = dict(self.envelope, nonce="not-a-nonce")
        with self.assertRaisesRegex(SnapshotAuthError, "nonce is invalid"):
            self.verify(envelope=changed)

    def test_expiry_beyond_maximum_lifetime_is_rejected(self):
        changed = dict(self.envelope, expires_at_utc="2026-12-02T02:40:00.000Z")
        with self.assertRaisesRegex(SnapshotAuthError, "lifetime is invalid"):
            self.verify(envelope=changed)

    def test_non_utc_timestamp_is_rejected(self):
        changed = dict(self.envelope, issued_at_utc="2026-12-02T02:30:00+01:00")
        with self.assertRaisesRegex(SnapshotAuthError, "ending in Z"):
            self.verify(envelope=changed)

    def test_signing_rejects_invalid_snapshot(self):
        changed = json.loads(self.snapshot)
        changed["records"][0]["raw_body_base64"] += " "
        invalid = json.dumps(changed, sort_keys=True).encode()
        with self.assertRaisesRegex(SnapshotAuthError, "refusing to sign an invalid snapshot"):
            build_envelope(
                invalid,
                self.trust,
                {"guardian-a": self.keys["guardian-a"], "guardian-b": self.keys["guardian-b"]},
                destination_id=DESTINATION,
                now=NOW,
                allow_test_trust=True,
            )

    def test_symlink_nonce_ledger_is_rejected(self):
        target = self.root / "target.json"
        target.write_text(json.dumps({"format": LEDGER_FORMAT, "nonces": []}), encoding="utf-8")
        link = self.root / "symlink-ledger.json"
        link.symlink_to(target)
        with self.assertRaises(SnapshotAuthError):
            verify_delivery(
                self.snapshot, self.envelope, self.trust,
                expected_destination_id=DESTINATION,
                nonce_ledger_path=link,
                now=NOW,
                allow_test_trust=True,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
