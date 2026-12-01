# PARADOX Mempool.space read-only adapter

This is a host-side, standard-library-only adapter for collecting Mempool.space
Bitcoin observations into a byte-preserving evidence snapshot. It is additive:
the existing `txcheck.py`, `crosscheck.py`, and `chainverify.py` remain the
transaction, cross-explorer, and consensus-verification paths.

## Safety and trust boundary

- The adapter issues **GET requests only**. It has no transaction broadcast,
  wallet, accelerator, payment, or write operation.
- It does not alter the VM deny-list or firewall. Run it on an approved host
  that is allowed to reach the public API, then transfer a snapshot through an
  independently approved channel if the guest needs offline evidence.
- SHA-256 hashes detect accidental or uncoordinated modification. They do
  **not** authenticate the producer or prove that the source server is honest.
  The snapshot is not digitally signed. Do not treat it as an authenticated
  receipt or as a consensus proof.
- Optional address snapshots contain the queried address and its UTXO data.
  Protect those files as potentially sensitive metadata.

## Supported observations

| Method | Endpoint |
|---|---|
| `mempool()` | `GET /mempool` |
| `recommended_fees()` | `GET /v1/fees/recommended` |
| `precise_fees()` | `GET /v1/fees/precise` |
| `tip_height()` | `GET /blocks/tip/height` (plain text) |
| `tip_hash()` | `GET /blocks/tip/hash` (plain text) |
| `recent_blocks()` | `GET /v1/blocks` |
| `transaction(txid)` | `GET /tx/{txid}` |
| `transaction_status(txid)` | `GET /tx/{txid}/status` |
| `validate_address(address)` | `GET /v1/validate-address/{address}` |
| `address_utxos(address)` | validation followed by `GET /address/{address}/utxo` |

The adapter validates the response shape, preserves the exact response bytes
as Base64, records retrieval time in UTC, and hashes each raw body. Requests
have a configurable timeout, bounded retries, `Retry-After` support for HTTP
429 and selected 5xx responses, and a maximum response size.

## Run on an approved host

From this directory (`tx-verifier`), run:

- `python3 -m tools.mempool_adapter --output mempool-snapshot.json`
- `python3 -m tools.mempool_adapter --txid <64-hex-txid> --output tx-snapshot.json`
- `python3 -m tools.mempool_adapter --address <bitcoin-address> --output address-snapshot.json`

Optional configuration: set `MEMPOOL_API_URL=https://mempool.space/api`,
then pass `--timeout 10 --retries 2`. The base URL must use HTTPS and must not
contain embedded credentials.

## Consumer-side offline verification

The receiving consumer can verify a snapshot without network access:

`python3 -m tools.mempool_adapter --verify-snapshot mempool-snapshot.json`

The verifier checks every raw-body SHA-256, checks that parsed data agrees
with the preserved raw body, rejects non-GET records, and verifies the
canonical manifest hash. A modified body or manifest is rejected.

This is an integrity check only. A future authenticated handoff requires an
approved signing identity, key custody, signature verification at the
destination, and independent receipt evidence. None is silently assumed here.

## Tests

From `tx-verifier`, run:

- `python3 -m compileall -q tools`
- `python3 -m unittest discover -s tests -v`

Tests use deterministic fixtures and fake transports; they do not contact
the live API. Live API observations must be recorded separately from fixture
test results. For independent provider checks and consensus validation, use
the existing `txcheck.py`, `crosscheck.py`, and `chainverify.py` paths.

Official API reference: https://mempool.space/docs/api/rest
