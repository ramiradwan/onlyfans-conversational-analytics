"""Identity binding for a verified startup snapshot."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StartupVerification:
    """Bind a verified startup snapshot to its process-local publication."""
    receipt: object
    row: tuple
    witness: object
    database_identity: tuple
    account_ref: str
    source_revision: int
    canonical_content_digest: str
    pipeline_revision: str
    pipeline_config_digest: str
