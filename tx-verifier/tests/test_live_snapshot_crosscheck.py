import copy
import hashlib
import unittest
from unittest.mock import patch

import live_snapshot_auth

BLOCK_ID = "000000000000000000017a5eeea93f508c2b3af1e642f6017f53ab144d376b58"
PREVIOUS_ID = "0000000000000000000168defc3dcdc19f5da9d7175d46c501a24fc5d6d33993"
HEADER_HEX = (
    "0080fb209339d3d6c54fa201c5465d17d7a95d9fc1cd3dfcde680100000000000000000000"
    "f67caeaf51227edb41eef9ce72125a712f22af2a54af6c35eae9169e6ad21517850f6ba3f00117227075a2"
)

BLOCK = {
    "id": BLOCK_ID,
    "height": 978414,
    "version": 553353216,
    "timestamp": 1796179223,
    "mediantime": 1796176981,
    "bits": 386003107,
    "nonce": 2725605410,
    "merkle_root": "15d26a9e16e9ea356caf542aaf222f715a1272cef9ee41db7e2251afae7cf600",
    "previousblockhash": PREVIOUS_ID,
    "tx_count": 1461,
    "size": 2833865,
    "weight": 3992711,
    "extras": {"header": HEADER_HEX},
}


def make_snapshot(block=None, previous_id=PREVIOUS_ID):
    current = copy.deepcopy(BLOCK if block is None else block)
    older = {"height": 978413, "id": previous_id}
    return {
        "records": [
            {"endpoint": "/blocks/tip/height", "data": 978414},
            {"endpoint": "/blocks/tip/hash", "data": BLOCK_ID},
            {"endpoint": "/v1/blocks", "data": [current, older]},
        ]
    }


def blockstream_result(data):
    return {
        "source": "blockstream.info",
        "url": "https://blockstream.info/api/fixture",
        "method": "GET",
        "http_status": 200,
        "retrieved_at_utc": "2026-12-02T02:43:00.000Z",
        "raw_body_sha256": hashlib.sha256(b"fixture").hexdigest(),
        "raw_body_base64": "Zml4dHVyZQ==",
        "data": data,
    }


class LiveBlockCrosscheckTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = make_snapshot()
        self.snapshot_bytes = b"fixture-snapshot-bytes"
        self.blockstream = {
            key: BLOCK[key] for key in (
                "id", "height", "version", "timestamp", "mediantime",
                "bits", "nonce", "merkle_root", "previousblockhash",
                "tx_count", "size", "weight"
            )
        }

    def test_cross_source_fields_and_pow_pass(self):
        responses = [
            blockstream_result(BLOCK_ID),
            blockstream_result(self.blockstream),
        ]
        with patch("live_snapshot_auth.get_blockstream", side_effect=responses):
            result = live_snapshot_auth.verify_live_block(self.snapshot, self.snapshot_bytes)
        self.assertTrue(result["verified"])
        self.assertTrue(result["header"]["proof_of_work_valid"])
        self.assertTrue(result["header"]["adjacent_previous_link_valid"])
        self.assertTrue(all(item["match"] for item in result["field_comparison"].values()))
        self.assertEqual(
            result["mempool_snapshot_sha256"],
            hashlib.sha256(self.snapshot_bytes).hexdigest(),
        )

    def test_blockstream_height_hash_disagreement_fails(self):
        responses = [
            blockstream_result("00" * 32),
            blockstream_result(self.blockstream),
        ]
        with patch("live_snapshot_auth.get_blockstream", side_effect=responses):
            with self.assertRaisesRegex(SystemExit, "block-height hash disagrees"):
                live_snapshot_auth.verify_live_block(self.snapshot, self.snapshot_bytes)

    def test_blockstream_block_field_disagreement_fails(self):
        changed = dict(self.blockstream, timestamp=self.blockstream["timestamp"] + 1)
        responses = [blockstream_result(BLOCK_ID), blockstream_result(changed)]
        with patch("live_snapshot_auth.get_blockstream", side_effect=responses):
            with self.assertRaisesRegex(SystemExit, "provider disagreement"):
                live_snapshot_auth.verify_live_block(self.snapshot, self.snapshot_bytes)

    def test_header_tampering_fails_pow_or_header_hash(self):
        changed = copy.deepcopy(BLOCK)
        header = bytearray.fromhex(HEADER_HEX)
        header[-1] ^= 1
        changed["extras"]["header"] = header.hex()
        responses = [blockstream_result(BLOCK_ID), blockstream_result(self.blockstream)]
        with patch("live_snapshot_auth.get_blockstream", side_effect=responses):
            with self.assertRaisesRegex(SystemExit, "header verification failed"):
                live_snapshot_auth.verify_live_block(make_snapshot(changed), self.snapshot_bytes)

    def test_adjacent_previous_link_disagreement_fails(self):
        responses = [blockstream_result(BLOCK_ID), blockstream_result(self.blockstream)]
        with patch("live_snapshot_auth.get_blockstream", side_effect=responses):
            with self.assertRaisesRegex(SystemExit, "adjacent previous-block linkage"):
                live_snapshot_auth.verify_live_block(
                    make_snapshot(previous_id="11" * 32), self.snapshot_bytes
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
