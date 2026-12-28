# Architecture decision records

ADRs record durable architecture decisions and proposals. Accepted ADRs are authoritative for the parts of the system they cover.

## Add a decision

Start from [the ADR template](template.md). Use the next number after the highest existing ADR. Do not renumber historical ADRs or fill old numbering gaps.

## Accepted

- [ADR 0061: Keep analysis as rows that follow the messages](0061-analysis-rows-that-follow-the-messages.md)

- [ADR 0060: Enroll one account passkey and verify local access independently](0060-one-account-passkey-and-independent-local-access.md)

- [ADR 0059: Own optional worker execution through the installed launcher](0059-owned-optional-worker-lifetime.md)
- [ADR 0058: Service an optional package through the normal desktop update](0058-normal-related-package-servicing.md)
- [ADR 0057: Define optional local NLP computation and shared findings](0057-optional-local-nlp-contracts.md)

- [ADR 0056: Package the complete desktop runtime for Windows managed updates](0056-msix-packaging-and-managed-updates.md)

- [ADR 0055: Deliver independently verified signing parameters](0055-verified-signing-parameter-delivery.md)

- [ADR 0054: Consolidate onboarding coordination](0054-consolidate-onboarding-coordination.md)

- [ADR 0053: Observe deferred activation offer preparation](0053-observe-deferred-activation-offer-preparation.md)

- [ADR 0052: Recover delivery of an accepted activation](0052-recover-accepted-activation-delivery.md)

- [ADR 0051: Keep account and activation decisions in the desktop](0051-native-account-and-activation-decisions.md)

- [ADR 0050: Coordinate setup in the native desktop application](0050-desktop-onboarding-and-browser-tasks.md)

- [ADR 0049: Reconcile saved setup with its browser workspace](0049-reconcile-saved-workspace-presentation.md)

- [ADR 0047: Keep onboarding in one persistent browser workspace](0047-persistent-onboarding-workspace.md)

- [ADR 0001: Agent owns raw ingestion](0001-agent-owned-raw-ingestion.md)
- [ADR 0002: Brain owns derived presence](0002-brain-derived-presence.md)
- [ADR 0003: Bind role and account identity to each socket](0003-immutable-socket-identity.md)
- [ADR 0004: Use durable delivery and explicit resynchronization](0004-durable-reconnect-resync.md)
- [ADR 0005: Brain owns versioned Agent configuration](0005-agent-configuration-versioning.md)
- [ADR 0006: Use the canonical communication matrix](0006-canonical-communication-matrix.md)
- [ADR 0008: Separate hosted provisioning from local runtime authentication](0008-production-authentication.md)
- [ADR 0009: Use a local-first runtime and persistence boundary](0009-local-first-topology-and-persistence.md)
- [ADR 0010: Use bounded account-scoped history acquisition](0010-signer-history-acquisition-and-bounded-state.md)
- [ADR 0019: Encrypt local Brain persistence with device-bound keys](0019-encrypted-local-persistence.md)
- [ADR 0020: Separate the Bridge read model from the analytics projection store](0020-projection-store-topology-and-activation.md)
- [ADR 0021: Encrypt Full-mode extension persistence with a Brain-sealed key](0021-encrypted-extension-persistence.md)
- [ADR 0022: Keep activation Legal evidence append-only in the Extension](0022-append-only-legal-activation-evidence.md)
- [ADR 0025: Adopt CapabilityLicense delivery contracts](0025-adopt-capability-license-delivery-contracts.md)
- [ADR 0026: Deduplicate seven-day Preview activity with local keyed tokens](0026-preview-keyed-deduplication.md)

- [ADR 0029: Track changes to an account's source data](0029-source-verification-tokens.md)

- [ADR 0041: Compose graph identity from verified segment digests](0041-segment-composable-graph-identity.md)

- [ADR 0043: Use bounded, source-linked analytics questions](0043-bounded-analytics-questions.md)

- [ADR 0044: Message catch-up and freshness](0044-message-catch-up-and-freshness.md)

- [ADR 0046: Preserve both canonical version-9 migration histories](0046-canonical-migration-lineages.md)

- [ADR 0048: Continue setup from saved installation records](0048-continue-saved-installation-setup.md)

## Proposed

- [ADR 0012: Define internal Brain boundaries](0012-brain-internal-boundaries.md)
- [ADR 0013: Define conversational-analytics scope](0013-conversational-analytics-scope.md)
- [ADR 0014: Define the local authorization foundation](0014-local-authorization-foundation.md)
- [ADR 0015: Define the non-expiring capability licence profile](0015-non-expiring-capability-licence-profile.md)
- [ADR 0016: Define the single-execution permit profile](0016-single-execution-permit-profile.md)
- [ADR 0017: Select packaged boot mode from runtime configuration](0017-configuration-selected-boot-modes.md)
- [ADR 0024: Protect Full-mode communication with locally paired sessions](0024-authenticated-companion-sessions.md)

- [ADR 0045: Let the desktop app lead extension setup and controls with pushed state](0045-desktop-led-extension-setup.md)

## Superseded

- [ADR 0007: Use a static authentication ticket for local development](0007-stub-auth-for-dev.md) — superseded by ADR 0008.

The following decisions describe the former analytics store. [ADR 0061](0061-analysis-rows-that-follow-the-messages.md) replaces them.

- [ADR 0027: Reuse versioned analyzer results within analytics generations](0027-enrichment-reuse.md)
- [ADR 0028: Recompute changed conversations within full analytics generations](0028-conversation-incremental-processing.md)
- [ADR 0030: Separate generation validation from whole-file checks](0030-generation-validation-scope.md)
- [ADR 0031: Use stored references for analytics publication](0031-bounded-publication-handoff.md)
- [ADR 0032: Retain canonical graph records during SQLite construction](0032-compact-graph-construction.md)
- [ADR 0033: Validate large projection documents one record at a time](0033-streamed-document-header-validation.md)
- [ADR 0034: Share immutable graph content across generations](0034-shared-graph-content.md)
- [ADR 0035: Reuse conversation outputs in bounded pages](0035-paged-conversation-reuse.md)
- [ADR 0036: Bind activation to a verified content epoch](0036-validated-generation-receipts.md)
- [ADR 0037: Reuse same-build page verification during staging](0037-same-build-page-verification.md)
- [ADR 0038: Reuse verified immutable graph segments](0038-verified-graph-segment-reuse.md)
- [ADR 0039: Reuse immutable conversation graph units](0039-incremental-conversation-graph-units.md)
- [ADR 0040: Reuse immutable conversation enrichment units](0040-conversation-enrichment-units.md)
- [ADR 0042: Share immutable graph membership pages](0042-shared-graph-membership-pages.md)
