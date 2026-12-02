#!/usr/bin/env python3
"""Read-only mempool.space adapter with byte-preserving evidence envelopes.

This module never broadcasts transactions and exposes only GET operations.
Python standard library only. Snapshots are integrity-checked, not authenticated:
a SHA-256 digest detects accidental/tampered changes but does not prove who
created a snapshot. Signatures and delivery authorization are a separate layer.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = "https://mempool.space/api"
TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")
ADDRESS_RE = re.compile(r"^[a-zA-Z0-9]{14,90}$")
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class MempoolAPIError(RuntimeError):
    """A bounded, classified API request or response failure."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _retry_after_seconds(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (dt - now).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


class MempoolSpaceClient:
    """Small GET-only client. Inject opener/sleep/clock for deterministic tests."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout_seconds: float = 10.0,
        retries: int = 2,
        max_response_bytes: int = 4 * 1024 * 1024,
        max_retry_delay_seconds: float = 5.0,
        opener: Callable[..., Any] = urlopen,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("base_url must be an HTTPS URL without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url must not contain a query or fragment")
        if timeout_seconds <= 0 or timeout_seconds > 120:
            raise ValueError("timeout_seconds must be in (0, 120]")
        if not isinstance(retries, int) or retries < 0 or retries > 5:
            raise ValueError("retries must be an integer from 0 to 5")
        if max_response_bytes < 1024:
            raise ValueError("max_response_bytes must be at least 1024")
        if max_retry_delay_seconds < 0 or max_retry_delay_seconds > 30:
            raise ValueError("max_retry_delay_seconds must be in [0, 30]")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self.max_response_bytes = max_response_bytes
        self.max_retry_delay_seconds = max_retry_delay_seconds
        self._opener = opener
        self._sleep = sleep
        self._clock = clock

    def _url(self, path: str) -> str:
        if not path.startswith("/") or path.startswith("//") or ".." in path.split("/"):
            raise ValueError("API path must be an absolute safe path")
        return self.base_url + path

    def _request(self, path: str, *, expect_json: bool) -> dict[str, Any]:
        url = self._url(path)
        last_error: Exception | None = None

        for attempt in range(self.retries + 1):
            request = Request(
                url,
                headers={
                    "Accept": "application/json" if expect_json else "text/plain",
                    "User-Agent": "PARADOX-MESH-001-mempool-adapter/1.0",
                },
                method="GET",
            )
            try:
                response = self._opener(request, timeout=self.timeout_seconds)
                with response:
                    status = getattr(response, "status", None) or response.getcode()
                    headers = response.headers
                    content_type = headers.get("Content-Type", "")
                    raw = response.read(self.max_response_bytes + 1)
                if status != 200:
                    raise MempoolAPIError(f"unexpected HTTP status {status}", status=status)
                if len(raw) > self.max_response_bytes:
                    raise MempoolAPIError(
                        f"response exceeds {self.max_response_bytes} byte limit"
                    )
                if expect_json:
                    if "json" not in content_type.lower():
                        raise MempoolAPIError(
                            f"expected JSON content type, received {content_type or 'missing'}"
                        )
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise MempoolAPIError(f"invalid JSON response: {exc}") from exc
                else:
                    try:
                        data = raw.decode("utf-8").strip()
                    except UnicodeDecodeError as exc:
                        raise MempoolAPIError("text response is not UTF-8") from exc

                return {
                    "source": "mempool.space",
                    "endpoint": path,
                    "url": url,
                    "method": "GET",
                    "http_status": status,
                    "content_type": content_type,
                    "body_kind": "json" if expect_json else "text",
                    "retrieved_at_utc": self._clock().astimezone(timezone.utc).isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                    "attempts": attempt + 1,
                    "raw_body_sha256": sha256_hex(raw),
                    "raw_body_base64": base64.b64encode(raw).decode("ascii"),
                    "data": data,
                }

            except HTTPError as exc:
                last_error = exc
                status = exc.code
                if status not in RETRYABLE_STATUS or attempt >= self.retries:
                    raise MempoolAPIError(
                        f"HTTP {status} from mempool.space", status=status
                    ) from exc
                retry_after = _retry_after_seconds(
                    exc.headers.get("Retry-After") if exc.headers else None,
                    self._clock(),
                )
                delay = min(
                    self.max_retry_delay_seconds,
                    retry_after if retry_after is not None else 0.25 * (2 ** attempt),
                )
                self._sleep(delay)

            except (URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                self._sleep(min(self.max_retry_delay_seconds, 0.25 * (2 ** attempt)))

        raise MempoolAPIError(
            f"request failed after {self.retries + 1} attempt(s): {last_error}"
        ) from last_error

    def mempool(self) -> dict[str, Any]:
        result = self._request("/mempool", expect_json=True)
        data = result["data"]
        if not isinstance(data, dict):
            raise MempoolAPIError("mempool response must be an object")
        for field in ("count", "vsize", "total_fee"):
            value = data.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise MempoolAPIError(f"invalid mempool field: {field}")
        return result

    def recommended_fees(self) -> dict[str, Any]:
        result = self._request("/v1/fees/recommended", expect_json=True)
        data = result["data"]
        if not isinstance(data, dict):
            raise MempoolAPIError("recommended fees response must be an object")
        for field in ("fastestFee", "halfHourFee", "hourFee", "economyFee", "minimumFee"):
            value = data.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise MempoolAPIError(f"invalid recommended fee field: {field}")
        return result

    def precise_fees(self) -> dict[str, Any]:
        result = self._request("/v1/fees/precise", expect_json=True)
        if not isinstance(result["data"], dict):
            raise MempoolAPIError("precise fees response must be an object")
        return result

    def tip_height(self) -> dict[str, Any]:
        result = self._request("/blocks/tip/height", expect_json=False)
        value = result["data"]
        if not value.isdecimal():
            raise MempoolAPIError("tip height is not a decimal integer")
        result["data"] = int(value)
        return result

    def tip_hash(self) -> dict[str, Any]:
        result = self._request("/blocks/tip/hash", expect_json=False)
        value = result["data"]
        if not TXID_RE.fullmatch(value):
            raise MempoolAPIError("tip hash is not a 64-character hexadecimal hash")
        result["data"] = value.lower()
        return result

    def recent_blocks(self) -> dict[str, Any]:
        result = self._request("/v1/blocks", expect_json=True)
        data = result["data"]
        if not isinstance(data, list):
            raise MempoolAPIError("recent blocks response must be an array")
        for block in data:
            if not isinstance(block, dict):
                raise MempoolAPIError("block entry must be an object")
            if not isinstance(block.get("height"), int) or isinstance(block.get("height"), bool) or block["height"] < 0:
                raise MempoolAPIError("block entry has invalid height")
            if not isinstance(block.get("id"), str) or not TXID_RE.fullmatch(block["id"]):
                raise MempoolAPIError("block entry has invalid hash")
        return result

    def transaction(self, txid: str) -> dict[str, Any]:
        txid = self._validate_txid(txid)
        result = self._request(f"/tx/{txid}", expect_json=True)
        if not isinstance(result["data"], dict) or result["data"].get("txid", "").lower() != txid:
            raise MempoolAPIError("transaction response ID mismatch")
        return result

    def transaction_status(self, txid: str) -> dict[str, Any]:
        txid = self._validate_txid(txid)
        result = self._request(f"/tx/{txid}/status", expect_json=True)
        if not isinstance(result["data"], dict) or not isinstance(result["data"].get("confirmed"), bool):
            raise MempoolAPIError("transaction status must include boolean confirmed")
        return result

    def validate_address(self, address: str) -> dict[str, Any]:
        address = self._validate_address_input(address)
        result = self._request(
            f"/v1/validate-address/{quote(address, safe='')}", expect_json=True
        )
        if not isinstance(result["data"], dict) or not isinstance(result["data"].get("isvalid"), bool):
            raise MempoolAPIError("address validation response must include boolean isvalid")
        return result

    def address_utxos(self, address: str) -> dict[str, Any]:
        address = self._validate_address_input(address)
        validation = self.validate_address(address)
        if not validation["data"]["isvalid"]:
            raise MempoolAPIError("address is not valid according to mempool.space")
        result = self._request(
            f"/address/{quote(address, safe='')}/utxo", expect_json=True
        )
        if not isinstance(result["data"], list):
            raise MempoolAPIError("address UTXO response must be an array")
        for item in result["data"]:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("txid"), str)
                or not TXID_RE.fullmatch(item["txid"])
                or not isinstance(item.get("vout"), int)
                or isinstance(item.get("vout"), bool)
                or item["vout"] < 0
                or not isinstance(item.get("value"), int)
                or isinstance(item.get("value"), bool)
                or item["value"] < 0
            ):
                raise MempoolAPIError("invalid address UTXO record")
        result["address_validation"] = validation
        return result

    @staticmethod
    def _validate_txid(txid: str) -> str:
        if not isinstance(txid, str) or not TXID_RE.fullmatch(txid):
            raise ValueError("txid must be exactly 64 hexadecimal characters")
        return txid.lower()

    @staticmethod
    def _validate_address_input(address: str) -> str:
        if not isinstance(address, str) or not ADDRESS_RE.fullmatch(address):
            raise ValueError("address input contains invalid characters or length")
        return address

    def capture_snapshot(
        self, *, txid: str | None = None, address: str | None = None
    ) -> dict[str, Any]:
        """Capture a deterministic set of read-only observations and raw bodies."""
        if txid is not None:
            self._validate_txid(txid)
        if address is not None:
            self._validate_address_input(address)
        records = [
            self.mempool(),
            self.recommended_fees(),
            self.precise_fees(),
            self.tip_height(),
            self.tip_hash(),
            self.recent_blocks(),
        ]
        if txid is not None:
            records.extend([self.transaction(txid), self.transaction_status(txid)])
        if address is not None:
            records.append(self.address_utxos(address))

        snapshot = {
            "format": "paradox-mempool-snapshot-v1",
            "provider": "mempool.space",
            "created_at_utc": utc_now(),
            "request_policy": {
                "method": "GET-only",
                "timeout_seconds": self.timeout_seconds,
                "max_retries": self.retries,
                "max_response_bytes": self.max_response_bytes,
            },
            "records": records,
        }
        snapshot["manifest_sha256"] = sha256_hex(canonical_json(snapshot))
        return snapshot


def _iter_evidence_envelopes(value: Any, label: str):
    """Yield top-level and nested raw-response envelopes for complete verification."""
    if isinstance(value, dict):
        if "raw_body_base64" in value or "raw_body_sha256" in value:
            yield label, value
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                yield from _iter_evidence_envelopes(child, f"{label}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            if isinstance(child, (dict, list)):
                yield from _iter_evidence_envelopes(child, f"{label}[{index}]")


def verify_snapshot(snapshot: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify every raw-response envelope and canonical manifest.

    This checks integrity and consistency only; it does not authenticate a
    provider, signer, or delivery destination.
    """
    errors: list[str] = []
    if not isinstance(snapshot, dict) or snapshot.get("format") != "paradox-mempool-snapshot-v1":
        return False, ["unsupported snapshot format"]
    records = snapshot.get("records")
    if not isinstance(records, list):
        return False, ["records must be an array"]
    for index, record in enumerate(records):
        if not isinstance(record, dict) or "raw_body_base64" not in record:
            errors.append(f"record {index}: missing top-level raw evidence envelope")
            continue
        for label, envelope in _iter_evidence_envelopes(record, f"record {index}"):
            try:
                raw = base64.b64decode(envelope["raw_body_base64"], validate=True)
                if sha256_hex(raw) != envelope["raw_body_sha256"]:
                    errors.append(f"{label}: raw body SHA-256 mismatch")
                if envelope.get("method") != "GET":
                    errors.append(f"{label}: non-GET method is forbidden")
                body_kind = envelope.get("body_kind")
                if body_kind == "json":
                    decoded = json.loads(raw.decode("utf-8"))
                    if canonical_json(decoded) != canonical_json(envelope.get("data")):
                        errors.append(f"{label}: parsed JSON does not match raw body")
                elif body_kind == "text":
                    decoded_text = raw.decode("utf-8").strip()
                    expected_data = (
                        int(decoded_text)
                        if envelope.get("endpoint") == "/blocks/tip/height" and decoded_text.isdecimal()
                        else decoded_text
                    )
                    if expected_data != envelope.get("data"):
                        errors.append(f"{label}: parsed text does not match raw body")
                else:
                    errors.append(f"{label}: unknown body kind")
            except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append(f"{label}: malformed evidence envelope ({exc})")
    expected = snapshot.get("manifest_sha256")
    unsigned = dict(snapshot)
    unsigned.pop("manifest_sha256", None)
    if not isinstance(expected, str) or sha256_hex(canonical_json(unsigned)) != expected:
        errors.append("snapshot manifest SHA-256 mismatch")
    return not errors, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture a read-only mempool.space evidence snapshot.")
    parser.add_argument("--base-url", default=os.environ.get("MEMPOOL_API_URL", DEFAULT_BASE_URL))
    parser.add_argument("--txid")
    parser.add_argument("--address")
    parser.add_argument("--output", default="mempool-snapshot.json")
    parser.add_argument("--verify-snapshot", help="verify an existing snapshot offline; performs no network requests")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--retries", type=int, default=2)
    args = parser.parse_args(argv)

    if args.verify_snapshot:
        with open(args.verify_snapshot, "r", encoding="utf-8") as handle:
            existing = json.load(handle)
        ok, errors = verify_snapshot(existing)
        print(json.dumps({"verified": ok, "errors": errors}, indent=2))
        return 0 if ok else 1

    client = MempoolSpaceClient(
        args.base_url, timeout_seconds=args.timeout, retries=args.retries
    )
    snapshot = client.capture_snapshot(txid=args.txid, address=args.address)
    ok, errors = verify_snapshot(snapshot)
    if not ok:
        print(json.dumps({"verified": False, "errors": errors}), file=sys.stderr)
        return 1
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(snapshot, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(json.dumps({
        "verified": True,
        "output": args.output,
        "records": len(snapshot["records"]),
        "manifest_sha256": snapshot["manifest_sha256"],
        "created_at_utc": snapshot["created_at_utc"],
        "note": "Integrity verified; snapshot is not cryptographically signed or source-authenticated."
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
