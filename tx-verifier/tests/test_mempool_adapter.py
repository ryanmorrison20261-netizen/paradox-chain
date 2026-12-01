import base64
import hashlib
import io
import json
import unittest
from datetime import datetime, timezone
from email.message import Message
from urllib.error import HTTPError

from tools.mempool_adapter import (
    MempoolAPIError,
    MempoolSpaceClient,
    verify_snapshot,
)


class FakeResponse:
    def __init__(self, body, *, status=200, content_type="application/json"):
        self._body = body if isinstance(body, bytes) else body.encode()
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getcode(self):
        return self.status

    def read(self, size=-1):
        return self._body if size < 0 else self._body[:size]


class QueueOpener:
    def __init__(self, *items):
        self.items = list(items)
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append((request, timeout))
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def response(value, content_type="application/json"):
    return FakeResponse(json.dumps(value), content_type=content_type)


class MempoolAdapterTests(unittest.TestCase):
    def client(self, opener, **kwargs):
        return MempoolSpaceClient(
            opener=opener,
            sleep=lambda _seconds: None,
            clock=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc),
            **kwargs,
        )

    def test_tip_height_is_plain_text_and_records_raw_hash(self):
        raw = b"978270\n"
        opener = QueueOpener(FakeResponse(raw, content_type="text/plain"))
        result = self.client(opener).tip_height()
        self.assertEqual(result["data"], 978270)
        self.assertEqual(result["raw_body_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(base64.b64decode(result["raw_body_base64"]), raw)
        self.assertEqual(opener.calls[0][0].get_method(), "GET")

    def test_recommended_fee_schema_is_checked(self):
        good = {
            "fastestFee": 4, "halfHourFee": 3, "hourFee": 2,
            "economyFee": 1, "minimumFee": 1
        }
        result = self.client(QueueOpener(response(good))).recommended_fees()
        self.assertEqual(result["data"]["fastestFee"], 4)

        bad = dict(good, fastestFee="fast")
        with self.assertRaisesRegex(MempoolAPIError, "fastestFee"):
            self.client(QueueOpener(response(bad))).recommended_fees()

    def test_mempool_stats_schema_is_checked(self):
        good = {"count": 12, "vsize": 1200, "total_fee": 99}
        self.assertEqual(
            self.client(QueueOpener(response(good))).mempool()["data"]["count"], 12
        )
        with self.assertRaisesRegex(MempoolAPIError, "count"):
            self.client(QueueOpener(response({"count": -1, "vsize": 1, "total_fee": 1}))).mempool()

    def test_retry_after_429_then_success(self):
        headers = Message()
        headers["Retry-After"] = "0"
        limited = HTTPError(
            "https://mempool.space/api/mempool", 429, "Too Many Requests", headers, io.BytesIO(b"")
        )
        opener = QueueOpener(limited, response({"count": 1, "vsize": 2, "total_fee": 3}))
        result = self.client(opener, retries=1).mempool()
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(len(opener.calls), 2)

    def test_non_retryable_404_fails_immediately(self):
        not_found = HTTPError(
            "https://mempool.space/api/tx/x", 404, "Not Found", Message(), io.BytesIO(b"")
        )
        opener = QueueOpener(not_found, response({"ignored": True}))
        with self.assertRaisesRegex(MempoolAPIError, "HTTP 404"):
            self.client(opener, retries=3).transaction_status("a" * 64)
        self.assertEqual(len(opener.calls), 1)

    def test_response_size_limit(self):
        opener = QueueOpener(FakeResponse(b"x" * 1025))
        with self.assertRaisesRegex(MempoolAPIError, "exceeds"):
            self.client(opener, max_response_bytes=1024).mempool()

    def test_json_content_type_required(self):
        opener = QueueOpener(FakeResponse('{"count":1,"vsize":1,"total_fee":1}', content_type="text/plain"))
        with self.assertRaisesRegex(MempoolAPIError, "content type"):
            self.client(opener).mempool()

    def test_transaction_id_mismatch_is_rejected(self):
        opener = QueueOpener(response({"txid": "b" * 64}))
        with self.assertRaisesRegex(MempoolAPIError, "mismatch"):
            self.client(opener).transaction("a" * 64)

    def test_transaction_status_requires_boolean(self):
        opener = QueueOpener(response({"confirmed": "false"}))
        with self.assertRaisesRegex(MempoolAPIError, "boolean confirmed"):
            self.client(opener).transaction_status("a" * 64)

    def test_invalid_txid_and_address_are_rejected_before_network(self):
        opener = QueueOpener()
        client = self.client(opener)
        with self.assertRaises(ValueError):
            client.transaction_status("../" + "a" * 64)
        with self.assertRaises(ValueError):
            client.validate_address("https://127.0.0.1/")
        self.assertEqual(opener.calls, [])

    def test_address_utxo_requires_positive_validation_result(self):
        valid_address = "bc1q" + "a" * 38
        opener = QueueOpener(
            response({"isvalid": True}),
            response([{"txid": "c" * 64, "vout": 0, "value": 1200, "status": {"confirmed": True}}]),
        )
        result = self.client(opener).address_utxos(valid_address)
        self.assertEqual(result["data"][0]["value"], 1200)
        self.assertEqual(result["address_validation"]["data"]["isvalid"], True)
        self.assertTrue(all(call[0].get_method() == "GET" for call in opener.calls))

    def test_invalid_utxo_record_is_rejected(self):
        valid_address = "bc1q" + "a" * 38
        opener = QueueOpener(
            response({"isvalid": True}),
            response([{"txid": "bad", "vout": -1, "value": "100"}]),
        )
        with self.assertRaisesRegex(MempoolAPIError, "UTXO"):
            self.client(opener).address_utxos(valid_address)

    def test_snapshot_manifest_and_raw_body_hashes(self):
        stats = {"count": 1, "vsize": 2, "total_fee": 3}
        fees = {"fastestFee": 4, "halfHourFee": 3, "hourFee": 2, "economyFee": 1, "minimumFee": 1}
        precise = {"a": 1}
        blocks = [{"id": "d" * 64, "height": 10}]
        opener = QueueOpener(
            response(stats),
            response(fees),
            response(precise),
            FakeResponse("10", content_type="text/plain"),
            FakeResponse("e" * 64, content_type="text/plain"),
            response(blocks),
        )
        snapshot = self.client(opener).capture_snapshot()
        ok, errors = verify_snapshot(snapshot)
        self.assertTrue(ok, errors)
        self.assertEqual(len(snapshot["records"]), 6)

        tampered = json.loads(json.dumps(snapshot))
        raw = base64.b64decode(tampered["records"][0]["raw_body_base64"])
        tampered["records"][0]["raw_body_base64"] = base64.b64encode(raw + b" ").decode()
        ok, errors = verify_snapshot(tampered)
        self.assertFalse(ok)
        self.assertTrue(any("raw body SHA-256 mismatch" in e for e in errors))
        self.assertTrue(any("manifest SHA-256 mismatch" in e for e in errors))

    def test_snapshot_rejects_non_get_record(self):
        snapshot = {
            "format": "paradox-mempool-snapshot-v1",
            "records": [{
                "raw_body_base64": base64.b64encode(b"x").decode(),
                "raw_body_sha256": hashlib.sha256(b"x").hexdigest(),
                "method": "POST",
            }],
        }
        import tools.mempool_adapter as adapter
        snapshot["manifest_sha256"] = adapter.sha256_hex(adapter.canonical_json(snapshot))
        ok, errors = verify_snapshot(snapshot)
        self.assertFalse(ok)
        self.assertIn("record 0: non-GET method is forbidden", errors)

    def test_tip_hash_validates_plain_text_hash(self):
        opener = QueueOpener(FakeResponse("f" * 64, content_type="text/plain"))
        result = self.client(opener).tip_hash()
        self.assertEqual(result["data"], "f" * 64)
        opener_bad = QueueOpener(FakeResponse("not-a-hash", content_type="text/plain"))
        with self.assertRaisesRegex(MempoolAPIError, "tip hash"):
            self.client(opener_bad).tip_hash()

    def test_snapshot_data_must_match_preserved_raw_body(self):
        stats = {"count": 1, "vsize": 2, "total_fee": 3}
        fees = {"fastestFee": 4, "halfHourFee": 3, "hourFee": 2, "economyFee": 1, "minimumFee": 1}
        opener = QueueOpener(
            response(stats), response(fees), response({"a": 1}),
            FakeResponse("10", content_type="text/plain"),
            FakeResponse("f" * 64, content_type="text/plain"),
            response([{"id": "d" * 64, "height": 10}]),
        )
        snapshot = self.client(opener).capture_snapshot()
        snapshot["records"][0]["data"]["count"] = 999
        import tools.mempool_adapter as adapter
        unsigned = dict(snapshot)
        unsigned.pop("manifest_sha256", None)
        snapshot["manifest_sha256"] = adapter.sha256_hex(adapter.canonical_json(unsigned))
        ok, errors = verify_snapshot(snapshot)
        self.assertFalse(ok)
        self.assertIn("record 0: parsed JSON does not match raw body", errors)

    def test_snapshot_verifies_nested_address_validation_evidence(self):
        valid_address = "bc1q" + "a" * 38
        opener = QueueOpener(
            response({"isvalid": True}),
            response([{"txid": "c" * 64, "vout": 0, "value": 1200}]),
        )
        nested_record = self.client(opener).address_utxos(valid_address)
        snapshot = {
            "format": "paradox-mempool-snapshot-v1",
            "provider": "mempool.space",
            "created_at_utc": "2026-12-01T00:00:00.000Z",
            "request_policy": {"method": "GET-only"},
            "records": [nested_record],
        }
        import tools.mempool_adapter as adapter
        snapshot["manifest_sha256"] = adapter.sha256_hex(adapter.canonical_json(snapshot))
        ok, errors = verify_snapshot(snapshot)
        self.assertTrue(ok, errors)

        tampered = json.loads(json.dumps(snapshot))
        validation = tampered["records"][0]["address_validation"]
        raw = base64.b64decode(validation["raw_body_base64"])
        validation["raw_body_base64"] = base64.b64encode(raw + b" ").decode("ascii")
        unsigned = dict(tampered)
        unsigned.pop("manifest_sha256", None)
        tampered["manifest_sha256"] = adapter.sha256_hex(adapter.canonical_json(unsigned))

        ok, errors = verify_snapshot(tampered)
        self.assertFalse(ok)
        self.assertIn(
            "record 0.address_validation: raw body SHA-256 mismatch", errors
        )

    def test_capture_validates_optional_inputs_before_network(self):
        opener = QueueOpener()
        client = self.client(opener)
        with self.assertRaises(ValueError):
            client.capture_snapshot(address="../../metadata")
        with self.assertRaises(ValueError):
            client.capture_snapshot(txid="not-a-txid")
        self.assertEqual(opener.calls, [])

    def test_retry_budget_is_bounded(self):
        with self.assertRaises(ValueError):
            MempoolSpaceClient(retries=6)

    def test_server_503_retries_with_bounded_backoff(self):
        unavailable = HTTPError(
            "https://mempool.space/api/mempool", 503, "Unavailable", Message(), io.BytesIO(b"")
        )
        opener = QueueOpener(unavailable, response({"count": 1, "vsize": 2, "total_fee": 3}))
        result = self.client(opener, retries=1).mempool()
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(len(opener.calls), 2)

    def test_timeout_uses_bounded_retries(self):
        opener = QueueOpener(TimeoutError("timed out"), TimeoutError("timed out"))
        with self.assertRaisesRegex(MempoolAPIError, "after 2 attempt"):
            self.client(opener, retries=1).tip_height()
        self.assertEqual(len(opener.calls), 2)

    def test_unsafe_api_path_is_rejected(self):
        client = self.client(QueueOpener())
        with self.assertRaisesRegex(ValueError, "safe path"):
            client._url("/../internal")

    def test_base_url_requires_https(self):
        with self.assertRaises(ValueError):
            MempoolSpaceClient("http://localhost:8080/api")


if __name__ == "__main__":
    unittest.main(verbosity=2)
