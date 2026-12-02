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


## Authenticated snapshot delivery (new, offline receiver verifier)

tools/snapshot_auth.py adds a receiving-side verification layer for a future host-to-guest handoff. It verifies a signed envelope over the exact snapshot file bytes, not a re-serialized JSON object.

The envelope binds the snapshot SHA-256, intended destination ID, UTC issue and expiry timestamps (maximum lifetime 300 seconds), a 256-bit one-time nonce, and an ECDSA P-256 / SHA-256 signature set meeting the trusted-key threshold.

The receiver checks the existing verify_snapshot() result first, validates every trusted signature, enforces destination and freshness, then consumes the nonce in a local ledger. The ledger uses a POSIX flock, a 0600 lock file, atomic replacement, file and directory fsync, and fails closed on malformed or symlinked ledger files. A second delivery with the same nonce is rejected. This is replay protection for one receiver's local ledger, not a distributed consensus service.

### Production trust configuration

The verifier accepts only paradox-snapshot-trust-v1. A production trust file must be manually provisioned after Guardian key approval and contain a non-demo public-key allowlist, a threshold, and a non-empty approval_reference. That reference is administrative metadata, not a cryptographic Guardian attestation; the operator must protect and audit the trust file itself.

Do not use the repository's existing signers.json: it explicitly has demo=true. Demo/test keys are rejected by the production CLI. Tests generate ephemeral keys in memory and enable test trust only inside the test process. No private keys, production trust file, or Guardian key material are committed by this change.

Example production trust-file shape (placeholders only; not deployable):

    {
      "format": "paradox-snapshot-trust-v1",
      "environment": "production",
      "approval_reference": "REPLACE-WITH-VERIFIED-GUARDIAN-APPROVAL",
      "threshold": 2,
      "signers": [
        {"id": "guardian-a", "public_key_pem": "REPLACE-WITH-PINNED-PUBLIC-KEY"},
        {"id": "guardian-b", "public_key_pem": "REPLACE-WITH-PINNED-PUBLIC-KEY"}
      ]
    }

Install the pinned verification dependency in an isolated environment:

    python3 -m pip install -r requirements-auth.txt

On an approved host, sign a previously captured and integrity-valid snapshot using private keys supplied from offline custody:

    python3 -m tools.snapshot_auth sign --snapshot mempool-snapshot.json --trust /secure/mesh-trust.json --destination-id paradox-vm-mainnet-verifier --key guardian-a=/secure/guardian-a.pem --key guardian-b=/secure/guardian-b.pem --output mempool-snapshot.delivery.json

At the receiving endpoint, verify and consume the nonce:

    python3 -m tools.snapshot_auth verify --snapshot mempool-snapshot.json --envelope mempool-snapshot.delivery.json --trust /etc/paradox/mesh-trust.json --destination-id paradox-vm-mainnet-verifier --nonce-ledger /var/lib/paradox/used-snapshot-nonces.json

The signing and verification commands perform no network requests, transaction broadcasts, wallet operations, deployments, or firewall changes.

Integration status: the verifier is implemented and fixture-tested in this PR branch only. It is not installed in paradox-os-vm; cloud-init does not currently install Python/cryptography or a receiver service. No Guardian-approved production public keys, host transport, guest receipt, or authenticated source-to-destination run exists. Keep the VM default-deny policy unchanged until those pieces are separately reviewed and approved.


### Live receiver-path CI test

The live-read-only CI job also passes the newly captured six-endpoint snapshot
through snapshot_auth.py using two ephemeral P-256 keys generated in memory.
It verifies the signed snapshot for the intended destination, consumes a
one-time nonce, then confirms the same envelope is rejected on replay. The
artifact preserves the raw snapshot, test-only public trust, signed envelope,
receiver receipt, and nonce ledger. The ephemeral private keys are never
written or uploaded. This is a live-data receiver-path test with test keys,
not Guardian production authentication or VM delivery.
