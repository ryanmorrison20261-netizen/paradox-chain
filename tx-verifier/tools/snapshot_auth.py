#!/usr/bin/env python3
"""Authenticated, replay-resistant consumer verification for PARADOX snapshots.

This module verifies an externally signed Mempool snapshot at the receiving
side. It never generates keys, changes network policy, or sends data. Private
keys must be supplied from an approved offline/Guardian-controlled process.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tools.mempool_adapter import canonical_json, verify_snapshot

TRUST_FORMAT = "paradox-snapshot-trust-v1"
ENVELOPE_FORMAT = "paradox-snapshot-delivery-v1"
LEDGER_FORMAT = "paradox-snapshot-nonce-ledger-v1"
NONCE_RE = re.compile(r"^[0-9a-f]{64}$")
SIGNER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024
TRUST_MAX_BYTES = 1024 * 1024
ENVELOPE_MAX_BYTES = 1024 * 1024
LEDGER_MAX_BYTES = 8 * 1024 * 1024
BODY_FIELDS = (
    "format",
    "snapshot_sha256",
    "issued_at_utc",
    "expires_at_utc",
    "nonce",
    "destination_id",
)


class SnapshotAuthError(RuntimeError):
    """A fail-closed snapshot trust, signature, freshness, or replay error."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise SnapshotAuthError("clock value must be timezone-aware")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return _utc(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise SnapshotAuthError(f"{field} must be an ISO-8601 UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise SnapshotAuthError(f"{field} is not a valid timestamp") from exc
    if parsed.utcoffset() != timedelta(0):
        raise SnapshotAuthError(f"{field} must use UTC")
    return parsed.astimezone(timezone.utc)


def _read_regular_file(path: str | Path, max_bytes: int) -> bytes:
    file_path = os.fspath(path)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        raise SnapshotAuthError(f"cannot safely open {file_path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotAuthError(f"{file_path} is not a regular file")
        if info.st_size > max_bytes:
            raise SnapshotAuthError(f"{file_path} exceeds the {max_bytes}-byte limit")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise SnapshotAuthError(f"{file_path} exceeds the {max_bytes}-byte limit")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _load_json_bytes(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotAuthError(f"{label} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise SnapshotAuthError(f"{label} must contain a JSON object")
    return value


def load_json_file(path: str | Path, max_bytes: int) -> dict[str, Any]:
    return _load_json_bytes(_read_regular_file(path, max_bytes), os.fspath(path))


def _public_key_from_pem(pem: Any, signer_id: str):
    if not isinstance(pem, str):
        raise SnapshotAuthError(f"trusted signer {signer_id} has no public_key_pem")
    try:
        key = serialization.load_pem_public_key(pem.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise SnapshotAuthError(f"trusted signer {signer_id} has an invalid public key") from exc
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
        raise SnapshotAuthError(f"trusted signer {signer_id} must use ECDSA P-256")
    return key


def validate_trust(
    trust: dict[str, Any], *, allow_test_trust: bool = False
) -> tuple[int, dict[str, Any]]:
    if not isinstance(trust, dict) or trust.get("format") != TRUST_FORMAT:
        raise SnapshotAuthError("unsupported trust configuration format")
    if trust.get("demo") is True:
        raise SnapshotAuthError("demo trust configuration is forbidden")
    environment = trust.get("environment")
    if environment == "test":
        if not allow_test_trust:
            raise SnapshotAuthError("test trust is forbidden outside test execution")
    elif environment == "production":
        if not isinstance(trust.get("approval_reference"), str) or not trust["approval_reference"].strip():
            raise SnapshotAuthError("production trust requires a Guardian approval_reference")
    else:
        raise SnapshotAuthError("trust environment must be production or test")

    signers = trust.get("signers")
    threshold = trust.get("threshold")
    if (
        not isinstance(signers, list)
        or not signers
        or isinstance(threshold, bool)
        or not isinstance(threshold, int)
        or threshold < 1
        or threshold > len(signers)
    ):
        raise SnapshotAuthError("invalid signer list or threshold")

    trusted: dict[str, Any] = {}
    fingerprints: set[str] = set()
    for entry in signers:
        if not isinstance(entry, dict):
            raise SnapshotAuthError("each trusted signer must be an object")
        signer_id = entry.get("id")
        if not isinstance(signer_id, str) or not SIGNER_ID_RE.fullmatch(signer_id):
            raise SnapshotAuthError("trusted signer id has an invalid format")
        if signer_id in trusted:
            raise SnapshotAuthError(f"duplicate trusted signer id: {signer_id}")
        if entry.get("demo") is True:
            raise SnapshotAuthError(f"demo key is forbidden: {signer_id}")
        public_key = _public_key_from_pem(entry.get("public_key_pem"), signer_id)
        der = public_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        fingerprint = sha256_hex(der)
        if fingerprint in fingerprints:
            raise SnapshotAuthError("the same public key is assigned to multiple signer ids")
        fingerprints.add(fingerprint)
        trusted[signer_id] = public_key
    return threshold, trusted


def _body_from_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    return {field: envelope[field] for field in BODY_FIELDS}


def build_envelope(
    snapshot_bytes: bytes,
    trust: dict[str, Any],
    private_keys: Mapping[str, Any],
    *,
    destination_id: str,
    now: datetime | None = None,
    ttl_seconds: int = 180,
    nonce: str | None = None,
    allow_test_trust: bool = False,
) -> dict[str, Any]:
    threshold, trusted = validate_trust(trust, allow_test_trust=allow_test_trust)
    if not isinstance(snapshot_bytes, bytes) or not snapshot_bytes:
        raise SnapshotAuthError("snapshot bytes are required")
    if len(snapshot_bytes) > SNAPSHOT_MAX_BYTES:
        raise SnapshotAuthError("snapshot exceeds size limit")
    snapshot = _load_json_bytes(snapshot_bytes, "snapshot")
    valid, errors = verify_snapshot(snapshot)
    if not valid:
        raise SnapshotAuthError("refusing to sign an invalid snapshot: " + "; ".join(errors))
    if not isinstance(destination_id, str) or not destination_id or len(destination_id) > 128:
        raise SnapshotAuthError("destination_id must be 1–128 characters")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 300:
        raise SnapshotAuthError("ttl_seconds must be an integer from 1 to 300")
    issued = _utc(now or datetime.now(timezone.utc))
    expires = issued + timedelta(seconds=ttl_seconds)
    nonce = nonce or secrets.token_hex(32)
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise SnapshotAuthError("nonce must be 32 random bytes encoded as 64 lowercase hex characters")

    body = {
        "format": ENVELOPE_FORMAT,
        "snapshot_sha256": sha256_hex(snapshot_bytes),
        "issued_at_utc": _format_utc(issued),
        "expires_at_utc": _format_utc(expires),
        "nonce": nonce,
        "destination_id": destination_id,
    }
    payload = canonical_json(body)
    signatures = []
    for signer_id, private_key in sorted(private_keys.items()):
        if signer_id not in trusted:
            raise SnapshotAuthError(f"private key supplied for untrusted signer: {signer_id}")
        if not isinstance(private_key, ec.EllipticCurvePrivateKey) or private_key.curve.name != "secp256r1":
            raise SnapshotAuthError(f"private key for {signer_id} must be ECDSA P-256")
        if private_key.public_key().public_numbers() != trusted[signer_id].public_numbers():
            raise SnapshotAuthError(f"private key does not match trusted public key: {signer_id}")
        signature = private_key.sign(payload, ec.ECDSA(hashes.SHA256()))
        signatures.append({
            "signer_id": signer_id,
            "alg": "ES256",
            "signature_b64": base64.b64encode(signature).decode("ascii"),
        })
    if len(signatures) < threshold:
        raise SnapshotAuthError(f"signer threshold not met: {len(signatures)} of {threshold}")
    return {**body, "signatures": signatures}


def _consume_nonce(
    ledger_path: str | Path,
    nonce: str,
    expires_at: datetime,
    now: datetime,
) -> None:
    """Atomically record a nonce under an advisory lock; fail closed on corruption."""
    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(str(path) + ".lock")
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        lock_fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise SnapshotAuthError(f"cannot safely open nonce lock: {exc}") from exc

    try:
        lock_info = os.fstat(lock_fd)
        if not stat.S_ISREG(lock_info.st_mode):
            raise SnapshotAuthError("nonce lock path is not a regular file")
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        entries: list[dict[str, str]] = []
        if path.exists() or path.is_symlink():
            raw = _read_regular_file(path, LEDGER_MAX_BYTES)
            ledger = _load_json_bytes(raw, "nonce ledger")
            if ledger.get("format") != LEDGER_FORMAT or not isinstance(ledger.get("nonces"), list):
                raise SnapshotAuthError("nonce ledger format is invalid")
            if len(ledger["nonces"]) > 100000:
                raise SnapshotAuthError("nonce ledger exceeds entry limit")
            for entry in ledger["nonces"]:
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("nonce"), str)
                    or not NONCE_RE.fullmatch(entry["nonce"])
                ):
                    raise SnapshotAuthError("nonce ledger contains an invalid entry")
                expiry = _parse_utc(entry.get("expires_at_utc"), "nonce ledger expiry")
                if expiry > now:
                    entries.append({
                        "nonce": entry["nonce"],
                        "expires_at_utc": _format_utc(expiry),
                    })
        if any(entry["nonce"] == nonce for entry in entries):
            raise SnapshotAuthError("replayed delivery nonce")
        entries.append({"nonce": nonce, "expires_at_utc": _format_utc(expires_at)})
        payload = canonical_json({"format": LEDGER_FORMAT, "nonces": entries})
        if len(payload) > LEDGER_MAX_BYTES:
            raise SnapshotAuthError("nonce ledger would exceed size limit")

        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=True) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise
    except SnapshotAuthError:
        raise
    except OSError as exc:
        raise SnapshotAuthError(f"nonce ledger update failed: {exc}") from exc
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def verify_delivery(
    snapshot_bytes: bytes,
    envelope: dict[str, Any],
    trust: dict[str, Any],
    *,
    expected_destination_id: str,
    nonce_ledger_path: str | Path,
    now: datetime | None = None,
    max_ttl_seconds: int = 300,
    clock_skew_seconds: int = 30,
    allow_test_trust: bool = False,
) -> dict[str, Any]:
    threshold, trusted = validate_trust(trust, allow_test_trust=allow_test_trust)
    current = _utc(now or datetime.now(timezone.utc))
    if not isinstance(snapshot_bytes, bytes) or not snapshot_bytes:
        raise SnapshotAuthError("snapshot bytes are required")
    if len(snapshot_bytes) > SNAPSHOT_MAX_BYTES:
        raise SnapshotAuthError("snapshot exceeds size limit")
    snapshot = _load_json_bytes(snapshot_bytes, "snapshot")
    valid, errors = verify_snapshot(snapshot)
    if not valid:
        raise SnapshotAuthError("snapshot integrity check failed: " + "; ".join(errors))

    if not isinstance(envelope, dict):
        raise SnapshotAuthError("delivery envelope must be a JSON object")
    required = set(BODY_FIELDS) | {"signatures"}
    if set(envelope) != required:
        raise SnapshotAuthError("delivery envelope has missing or unexpected fields")
    if envelope.get("format") != ENVELOPE_FORMAT:
        raise SnapshotAuthError("unsupported delivery envelope format")
    if envelope.get("snapshot_sha256") != sha256_hex(snapshot_bytes):
        raise SnapshotAuthError("snapshot SHA-256 does not match signed envelope")
    if not isinstance(expected_destination_id, str) or not expected_destination_id:
        raise SnapshotAuthError("expected destination id is required")
    if envelope.get("destination_id") != expected_destination_id:
        raise SnapshotAuthError("delivery destination mismatch")

    nonce = envelope.get("nonce")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise SnapshotAuthError("delivery nonce is invalid")
    issued = _parse_utc(envelope.get("issued_at_utc"), "issued_at_utc")
    expires = _parse_utc(envelope.get("expires_at_utc"), "expires_at_utc")
    if isinstance(max_ttl_seconds, bool) or not 1 <= max_ttl_seconds <= 300:
        raise SnapshotAuthError("max_ttl_seconds must be from 1 to 300")
    if isinstance(clock_skew_seconds, bool) or not 0 <= clock_skew_seconds <= 120:
        raise SnapshotAuthError("clock_skew_seconds must be from 0 to 120")
    if expires <= issued or (expires - issued).total_seconds() > max_ttl_seconds:
        raise SnapshotAuthError("delivery envelope lifetime is invalid")
    if issued > current + timedelta(seconds=clock_skew_seconds):
        raise SnapshotAuthError("delivery envelope is from the future")
    if current >= expires:
        raise SnapshotAuthError("delivery envelope has expired")

    signatures = envelope.get("signatures")
    if not isinstance(signatures, list) or not signatures or len(signatures) > len(trusted):
        raise SnapshotAuthError("signature list is invalid")
    payload = canonical_json(_body_from_envelope(envelope))
    seen: set[str] = set()
    verified_signers = []
    for entry in signatures:
        if not isinstance(entry, dict) or set(entry) != {"signer_id", "alg", "signature_b64"}:
            raise SnapshotAuthError("signature entry has missing or unexpected fields")
        signer_id = entry.get("signer_id")
        if not isinstance(signer_id, str) or signer_id not in trusted:
            raise SnapshotAuthError("signature contains an untrusted signer")
        if signer_id in seen:
            raise SnapshotAuthError("duplicate signer in delivery envelope")
        seen.add(signer_id)
        if entry.get("alg") != "ES256":
            raise SnapshotAuthError("only ES256 signatures are accepted")
        try:
            signature = base64.b64decode(entry.get("signature_b64", ""), validate=True)
            if not 8 <= len(signature) <= 80:
                raise ValueError("signature length out of range")
            trusted[signer_id].verify(signature, payload, ec.ECDSA(hashes.SHA256()))
        except (binascii.Error, ValueError, InvalidSignature, TypeError) as exc:
            raise SnapshotAuthError(f"signature verification failed for {signer_id}") from exc
        verified_signers.append(signer_id)

    if len(verified_signers) < threshold:
        raise SnapshotAuthError(
            f"signature threshold not met: {len(verified_signers)} of {threshold}"
        )

    _consume_nonce(nonce_ledger_path, nonce, expires, current)
    return {
        "verified": True,
        "snapshot_sha256": sha256_hex(snapshot_bytes),
        "envelope_sha256": sha256_hex(canonical_json(envelope)),
        "destination_id": expected_destination_id,
        "issued_at_utc": _format_utc(issued),
        "expires_at_utc": _format_utc(expires),
        "signers": sorted(verified_signers),
        "threshold": threshold,
        "nonce_consumed": True,
    }


def _write_exclusive(path: str | Path, content: bytes) -> None:
    target = os.fspath(path)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        raise SnapshotAuthError(f"refusing to overwrite or unsafe output path {target}: {exc}") from exc
    try:
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sign or verify a Mempool snapshot delivery envelope; no network or wallet operations."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sign_parser = sub.add_parser("sign", help="sign a snapshot using explicitly supplied offline private keys")
    sign_parser.add_argument("--snapshot", required=True)
    sign_parser.add_argument("--trust", required=True)
    sign_parser.add_argument("--destination-id", required=True)
    sign_parser.add_argument("--key", action="append", default=[], metavar="SIGNER_ID=PRIVATE_KEY_PEM")
    sign_parser.add_argument("--ttl-seconds", type=int, default=180)
    sign_parser.add_argument("--output", required=True)

    verify_parser = sub.add_parser("verify", help="verify a snapshot at its receiving destination")
    verify_parser.add_argument("--snapshot", required=True)
    verify_parser.add_argument("--envelope", required=True)
    verify_parser.add_argument("--trust", required=True)
    verify_parser.add_argument("--destination-id", required=True)
    verify_parser.add_argument("--nonce-ledger", required=True)

    args = parser.parse_args(argv)
    try:
        trust = load_json_file(args.trust, TRUST_MAX_BYTES)
        if args.command == "sign":
            snapshot_bytes = _read_regular_file(args.snapshot, SNAPSHOT_MAX_BYTES)
            private_keys = {}
            for item in args.key:
                if "=" not in item:
                    raise SnapshotAuthError("--key must be SIGNER_ID=PRIVATE_KEY_PEM")
                signer_id, key_path = item.split("=", 1)
                if signer_id in private_keys:
                    raise SnapshotAuthError(f"duplicate --key signer id: {signer_id}")
                key_bytes = _read_regular_file(key_path, 64 * 1024)
                try:
                    private_key = serialization.load_pem_private_key(key_bytes, password=None)
                except (ValueError, TypeError) as exc:
                    raise SnapshotAuthError(f"invalid private key for {signer_id}") from exc
                private_keys[signer_id] = private_key
            envelope = build_envelope(
                snapshot_bytes,
                trust,
                private_keys,
                destination_id=args.destination_id,
                ttl_seconds=args.ttl_seconds,
            )
            _write_exclusive(args.output, json.dumps(envelope, sort_keys=True, indent=2).encode("utf-8") + b"\n")
            print(json.dumps({"signed": True, "output": args.output, "snapshot_sha256": envelope["snapshot_sha256"], "signers": [s["signer_id"] for s in envelope["signatures"]]}))
            return 0

        snapshot_bytes = _read_regular_file(args.snapshot, SNAPSHOT_MAX_BYTES)
        envelope = load_json_file(args.envelope, ENVELOPE_MAX_BYTES)
        result = verify_delivery(
            snapshot_bytes,
            envelope,
            trust,
            expected_destination_id=args.destination_id,
            nonce_ledger_path=args.nonce_ledger,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (SnapshotAuthError, OSError) as exc:
        print(json.dumps({"verified": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
