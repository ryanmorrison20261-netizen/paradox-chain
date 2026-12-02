# MESH-001 — 5×5 cycle addendum (2026-12-02)

**Status: OPEN / PARTIAL / BLOCKED.** This cycle executed 25 checks: **19 PASS, 5 BLOCKED, 1 FAIL**. It is a run-local assessment, not a canonical R6 identifier or official victory.

## Work advanced on the existing PR

Continued on the existing draft [PR #6](https://github.com/ryanmorrison20261-netizen/paradox-chain/pull/6), not a duplicate branch or new PR.

- Added `tx-verifier/tools/snapshot_auth.py`: an offline receiver verifier for exact snapshot bytes, ES256/P-256 threshold signatures, destination binding, UTC expiry (maximum 300 seconds), and a one-time nonce ledger with locking, atomic replacement, fsync, and fail-closed handling.
- Added adversarial receiver tests for signature tampering, wrong destination, untrusted/duplicate signers, threshold failure, expired/future timestamps, malformed trust, corrupt/symlinked ledger, and concurrent replay.
- Extended the live CI harness to fetch the same block independently from Blockstream, preserve both raw responses, compare 12 fields, reconstruct the 80-byte header, verify SHA256d and proof-of-work, and check adjacent previous-block linkage.
- Added a live receiver-path test using two ephemeral CI-only keys. It verifies the destination-bound envelope and rejects replay. Private test keys are generated in memory only and are not written or uploaded.
- Pinned `cryptography==46.0.4`, updated the CI workflow and documentation, and requested 90-day artifact retention.

## Executed evidence

[GitHub Actions run 46797645354](https://github.com/ryanmorrison20261-netizen/paradox-chain/actions/runs/46797645354) completed successfully on 2026-12-02:

- 53 unit, fixture and adversarial tests passed.
- Six Mempool GET endpoints returned HTTP 200 and passed offline snapshot verification.
- Blockstream independently confirmed block 978415; all 12 compared fields matched.
- The live 80-byte header hash matched the block ID; compact-target proof-of-work and adjacent linkage passed.
- The test-only signed receiver accepted the intended destination, consumed its nonce, and rejected replay.

The final GitHub artifact is ID `15565236110`, 31,451 bytes, SHA-256:

`51260f46561328a13c3b602eba5fa7f7f3687a5c76477cd7cf61933a4ce8e4e7`

The downloaded ZIP digest matched GitHub's digest. The raw Mempool and Blockstream bodies, snapshot manifest, detached signatures, receiver receipt and nonce ledger were independently re-hashed/re-verified. Artifact retention is requested through 2027-03-02 02:46:59 UTC, subject to repository policy.

## Other existing VM evidence

- [Paradox VM test run 46793091290](https://github.com/ryanmorrison20261-netizen/paradox-os-vm/actions/runs/46793091290): 15 tests passed; secret-scan step succeeded. The log contains non-fatal ResourceWarnings about unclosed files.
- [PARADOX ONE debug APK run 46793091451](https://github.com/ryanmorrison20261-netizen/paradox-os-vm/actions/runs/46793091451): `assembleDebug` and `lintDebug` completed with `BUILD SUCCESSFUL`. The downloaded APK ZIP digest and the APK's internal SHA256SUMS were independently verified. The APK was not deployed.
- Meta Guardian readiness and Q49 security-audit runs on `meta-guardian/unified-readiness-v1` remain failed; MH-007 therefore remains PARTIAL.

## Security and blockers

- Six MESH target repositories now have 32 branch records; all report `protected=false`. Branch-protection API returned 403 for all six. Rulesets were empty for `paradox-chain` and `paradox-mini`, and inaccessible for four other repositories.
- The VM still has no snapshot receiver or host-to-guest transport. Its cloud-init installs only nftables; the guest deny-list blocks `mempool.space` and `blockstream.info`; default-deny policy was not changed.
- The existing `signers.json` explicitly marks its keys as demo. No production trust file, Guardian-approved public keys, external independent reviewer, or production destination receipt exists.
- A 25th accessible repository, `LndHub`, was discovered. It is a Lightning wallet-account service requiring admin macaroon/TLS material, not a Mempool data adapter. It was not added to the six MESH targets and no wallet secrets were accessed.
- The adjacent Cloudflare branch provides account-health and AI-inference calls, not a Bitcoin/Mempool gateway.

## MH-001–MH-008 reconciliation

| Record | Current status |
|---|---|
| MH-001 | PARTIAL — 25 accessible repositories; six MESH targets inventoried; LndHub classified as adjacent |
| MH-002 | Complete inventory / security FAIL-BLOCKED — 32 branches; protection not established |
| MH-003 | PARTIAL — Mempool producer, signed receiver verifier, dual-source live check and tests on draft PR |
| MH-004 | BLOCKED — no canonical live MeshHub register |
| MH-005 | SPECIFIED / NOT IMPLEMENTED |
| MH-006 | PARTIAL — live Mempool/Blockstream observations and one PoW-verified block; no full indexer or Bitcoin Core RPC |
| MH-007 | PARTIAL — VM tests and debug build pass; Meta Guardian/Q49 failures remain |
| MH-008 | BLOCKED — no production host-to-guest E2E, Guardian trust or actual VM receipt |

## Next dependency

Guardian-approved production trust and an actual guest-side receiver/transport. The guest must verify a real production-signed snapshot and return an independently checked destination receipt without weakening default-deny egress. Branch protection and external review must also be resolved before merge.

No transactions, broadcasts, wallet/LNDHub access, spending, transfers, deployments, secret access, or firewall changes occurred. Only additive commits to the existing audit branch and read-only CI requests were made.

The complete 25-record matrix, source/branch manifests, raw-response hashes, artifact digests, and MH reconciliation are preserved in the downloadable evidence bundle. JSON SHA-256: `72fdfb000f17d22fad0c901e3a85bd192f250ee941b105b411490082cda567d6`. Bundle SHA-256: `ef35acc2a4575ea88bbb6b30dc72b23269e6d0d177fac42299b917c9abb8f11d`. The raw live artifact is GitHub artifact ID `15565236110`.
