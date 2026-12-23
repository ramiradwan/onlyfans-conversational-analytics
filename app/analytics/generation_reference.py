"""Small immutable identities for already staged analytics artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.identity import CanonicalIdentity
from app.models.analytics import AnalyticsProjection


@dataclass(frozen=True, slots=True)
class GenerationReference:
    generation_id: str
    account_ref: str
    source_revision: int
    projection_generation: int
    canonical_content_digest: str
    pipeline_revision: str
    pipeline_config_digest: str
    pipeline_identity_digest: str
    projection_digest: str
    graph_digest: str
    publication_epoch: str
    retention_due_at: datetime | None

    @property
    def canonical_identity(self) -> CanonicalIdentity:
        return CanonicalIdentity(self.source_revision, self.canonical_content_digest)

    @classmethod
    def from_projection(cls, projection: AnalyticsProjection, generation_id: str,
                        publication_epoch: str, *, first_source_at=None) -> GenerationReference:
        first = first_source_at or getattr(projection.message_enrichments, "first_source_at", None)
        if first is None and projection.message_enrichments:
            first = min(item.sent_at for item in projection.message_enrichments)
        return cls(generation_id, projection.account_ref, projection.source_revision,
            projection.projection_generation, projection.canonical_content_digest,
            projection.pipeline_revision, projection.pipeline_config_digest,
            projection.pipeline_identity_digest, projection.projection_digest,
            projection.graph_digest, publication_epoch,
            first + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) if first else None)


_COLUMNS = {"source_revision": "canonical_revision", "account_ref": "creator_account_id",
    "projection_generation": "projection_generation", "canonical_content_digest": "canonical_content_digest",
    "pipeline_revision": "pipeline_revision", "pipeline_config_digest": "pipeline_config_digest",
    "pipeline_identity_digest": "pipeline_identity_digest", "projection_digest": "projection_digest",
    "graph_digest": "graph_digest", "publication_epoch": "publication_epoch"}


_DOCUMENT = "p.document_json,json_extract(p.document_json,'$.projection_generation') AS header_number"


def _stored_row(store, generation_id, partition, document="NULL"):
    with store.database.read() as db:
        return db.execute(f"""SELECT g.*,q.projection_generation,q.first_source,{document},
            q.projection_digest AS document_digest FROM projection_generations g
            LEFT JOIN projection_query_metadata q USING(generation_id,creator_account_id)
            LEFT JOIN analytics_projections p USING(generation_id,creator_account_id)
            WHERE g.generation_id=? AND g.creator_account_id=?""",
            (generation_id, partition)).fetchone()


def _due(row):
    """Read the age limit of a stored generation.

    For an active one the document decides, as at its expiry, not the copy in the query metadata. The copy is enough
    for a staged one, whose content is checked at publication.
    """
    from app.analytics.errors import CanonicalRevisionChanged
    from app.analytics.projection_verification import read_projection_source_time
    from app.analytics.query_contracts import utc_instant
    from app.analytics.sqlite_projection_store import ProjectionValidationError

    if row["status"] == "active":
        try:
            _, first = read_projection_source_time(row["document_json"])
        except ValueError as error:
            raise ProjectionValidationError("projection_generation_invalid") from error
    else:
        try:
            first = utc_instant(row["first_source"]) if row["first_source"] else None
        except ValueError:
            raise CanonicalRevisionChanged() from None
    return None if first is None else first + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)


def stored_reference(store, generation_id, partition) -> GenerationReference | None:
    """Identify an active generation from its row, query metadata and document.

    Only the copies of the generation number and of the projection digest are compared. The digests are taken as
    recorded, and the analysis rows aren't read.
    """
    from app.analytics.sqlite_projection_store import ProjectionValidationError

    row = _stored_row(store, generation_id, partition, _DOCUMENT)
    if row is None or row["status"] != "active":
        return None
    # The next number follows from this one, and check_reference compares the digest. A damaged copy must not pass.
    if (row["header_number"] != row["projection_generation"]
            or row["document_digest"] != row["projection_digest"]):
        raise ProjectionValidationError("projection_generation_metadata_invalid")
    return GenerationReference(generation_id=generation_id, retention_due_at=_due(row),
                               **{field: row[column] for field, column in _COLUMNS.items()})


def _live_row(store, account_id, generation_id, document="NULL"):
    """Read the row of a staged or active generation. One that was cleared, expired or replaced is a changed revision."""
    from app.analytics.errors import CanonicalRevisionChanged
    from app.analytics.opaque_refs import account_ref

    row = _stored_row(store, generation_id, account_ref(account_id), document)
    if row is None or row["status"] not in {"validated", "activation_pending", "active"}:
        raise CanonicalRevisionChanged()
    if row["status"] == "active":
        witness = store.activation.get(generation_id)
        if (not store._intent_matches(row, witness, require_completed=True)
                or witness.creator_account_id != account_id):
            raise CanonicalRevisionChanged()
    return row


def check_reference(store, account_id: str, reference: GenerationReference) -> None:
    from app.analytics.errors import CanonicalRevisionChanged
    from app.analytics.opaque_refs import account_ref

    if account_ref(account_id) != reference.account_ref:
        raise CanonicalRevisionChanged()
    row = _live_row(store, account_id, reference.generation_id,
                    "CASE g.status WHEN 'active' THEN p.document_json END AS document_json")
    if any(getattr(reference, field) != row[column] for field, column in _COLUMNS.items()):
        raise CanonicalRevisionChanged()
    if row["document_digest"] != reference.projection_digest:
        raise CanonicalRevisionChanged()
    if _due(row) != reference.retention_due_at:
        # A document that changed after the reference was made is damage. Otherwise the reference is wrong.
        validate_live(store, account_id, reference.generation_id, materialize_projection=False)
        raise CanonicalRevisionChanged()


def validate_live(store, account_id, generation_id, **options):
    """Check the content of a generation. The failure is damage only if the generation is still live after it."""
    from app.analytics.graph_store import GraphReferentialIntegrityError
    from app.analytics.sqlite_projection_store import ProjectionValidationError

    try:
        return store._validate_persisted_generation(generation_id, **options)
    except (ProjectionValidationError, GraphReferentialIntegrityError):
        _live_row(store, account_id, generation_id)
        raise


def read_referenced_artifact(store, account_id: str, reference: GenerationReference):
    from app.analytics.errors import CanonicalRevisionChanged
    from app.models.analytics import RebuildArtifact

    check_reference(store, account_id, reference)
    # Only reject on a live revision mismatch. Matching revisions still require
    # the exact content identity, persisted verification and final checks below.
    revision = getattr(store.activation, "source_revision", None)
    if callable(revision) and revision(account_id) != reference.source_revision:
        raise CanonicalRevisionChanged()
    if store.canonical_identity_reader(account_id) != reference.canonical_identity:
        raise CanonicalRevisionChanged()
    values = validate_live(store, account_id, reference.generation_id, materialize_graph=True)
    if (values["projection_digest"] != reference.projection_digest
            or values["graph_digest"] != reference.graph_digest):
        raise CanonicalRevisionChanged()
    check_reference(store, account_id, reference)
    if store.canonical_identity_reader(account_id) != reference.canonical_identity:
        raise CanonicalRevisionChanged()
    artifact = RebuildArtifact(projection=values["projection"], nodes=values["nodes"], edges=values["edges"])
    artifact._build_evidence = values.get("graph_build_evidence")
    return artifact
