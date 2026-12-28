# ADR 0041: Compose graph identity from verified segment digests

- Status: accepted
- Amended: 2026-12-28 (offline graph exports only).
- Amended: 2026-12-17 (selected analysis blocks and logical verification).

The digest definition still applies to offline exports. [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) retires the stored segments, their reuse and their verification receipts. The sections after the digest definition describe the earlier store.

## Decision

Pipeline revisions containing `graph.segment-root.v1` use a versioned graph identity composed from the ordered graph-segment manifest instead of hashing the complete canonical graph byte stream.

The root binds each selected segment's record kind, bucket, record count and segment digest under a dedicated domain separator. Segment digests still bind the ordered graph record identities and their canonical content hashes. The root therefore changes when segment membership, record content, record count, kind or bucket changes.

Legacy pipeline revisions keep the existing canonical-byte graph SHA-256 definition. The public `graph_digest` field remains a SHA-256 digest string; its interpretation is selected by the pipeline revision.

## Incremental reuse

The original segment-storage implementation could compose a root from the complete candidate segment manifest. It reused verified digests for eligible unchanged segments and recomputed canonical record hashes for changed buckets.

The current analysis layout reconstructs and hashes logical graph records across the selected facts. The manifest binds the selection and does not limit the work of logical digest construction or persisted verification.

## Verification and fallback

A reused segment is accepted only under the existing process-local graph-segment proof for the exact completed active predecessor. Segment identity, digest, count and immutable chunk proof must still match.

Cold builds, process restart, missing proof, unsupported storage and explicit full verification do not trust stored root metadata. They scan persisted graph rows, reconstruct deterministic segment digests from the checked canonical rows and then compute the same versioned root.

Endpoint closure, graph account scope, generation ownership, canonical witness checks, projection publication checks and activation receipts are unchanged. Explicit graph reads still materialize and validate complete graph rows.

Clean rebuilds must produce the same segment root as incremental construction.

## Selected analysis blocks

The analysis layout keeps a digest of each encoded fact block and a digest of the ordered selection. The published `graph.segment-root.v1` value still comes from the logical graph records. An analysis-block digest covers facts and mentions. Lookup coverage, cross-block endpoints, aggregates and the logical records have independent checks.

The present analysis layout uses full logical verification. Staging shares verified blocks from the unchanged prefix of an edited conversation. It encodes the suffix beginning at the first affected block. A reclaimed prefix block is encoded again if its digest is no longer present when staging writes the selection. The existing canonical tracking does not supply complete conversation scope across a token change, as described in [ADR 0029](0029-source-verification-tokens.md#current-source-scope-coverage).

## Consequences

Current graph identity construction and verification still process the selected logical graph. The staging optimization reduces fact encoding for reusable prefixes and leaves the public digest definition unchanged.

The first build after adopting the new pipeline revision is a normal rebuild because the pipeline identity changes. Existing stored generations retain their legacy digest semantics.

The change adds no migration, external dependency, database file, service or writer process.
