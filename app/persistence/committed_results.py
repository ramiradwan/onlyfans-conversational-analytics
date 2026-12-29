"""Resolve sealed analysis evidence in the caller's canonical snapshot."""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from itertools import groupby
import json
from types import MappingProxyType
from typing import Literal
import zlib

from app.models.knowledge_contributions import (
    ContributionManifest, JobSpec, MemberIdentity, SourceMemberSpec, SourceScopedJobSpec,
    inventory_digest, members_digest, record_digest,
)
from app.nlp import v2
from app.nlp.profiles import CheckedProfile, canonical_bytes
from app.persistence.database import _checked_durable_capacity
from app.persistence.retention import ArchivePolicy, PARTICIPANT_ANALYTICS_MAX_DAYS, account_retention
from app.persistence.seal_integrity import SealDigestInput, SealMember, check_profile, seal_digest

MAX_MEMBERS = 4096
_JOB_FIELDS = ('job_id', 'state', 'contribution_id', 'creator_account_id', 'installation_id',
               'spec', 'spec_sha256', 'profile', 'created_at', 'committed_at')
_LEGACY_HEADER_FIELDS = ('job_id', 'contribution_id', 'manifest', 'manifest_sha256',
                         'sealing_attempt_fence', 'sealing_job_attempt_id', 'source_valid_until')
_RECEIPT_FIELDS = ('job_id', 'contribution_id', 'state', 'authority_kind', 'installation_id',
                   'creator_account_id', 'spec_sha256')
_LEGACY_SOURCE_FIELDS = """s.ordinal,s.creator_account_id AS source_account_id,
    s.conversation_id,s.message_id,s.participant_id,s.source_ref AS stored_source_ref,s.document AS member,
    m.document AS record,m.identity,m.producing_attempt_fence,m.producing_job_attempt_id,
    a.job_id IS NOT NULL AS producer_exists"""
_LEGACY_SOURCE_JOINS = """LEFT JOIN knowledge_members m ON m.job_id=s.job_id AND m.ordinal=s.ordinal
    LEFT JOIN knowledge_attempts a ON a.job_id=m.job_id AND a.attempt_fence=m.producing_attempt_fence
      AND a.job_attempt_id=m.producing_job_attempt_id"""


def _columns(alias, fields):
    return ','.join(f'{alias}.{field} AS {alias}_{field}' for field in fields)


def _fields(row, alias, fields):
    return MappingProxyType({field: row[f'{alias}_{field}'] for field in fields})


def load(model, raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('knowledge_duplicate_key')
            result[key] = value
        return result
    document = json.loads(raw, object_pairs_hook=unique)
    if model is JobSpec:
        version = document.get('schema_version') if isinstance(document, dict) else None
        if version == 'knowledge-job.v2':
            model = SourceScopedJobSpec
        elif version != 'knowledge-job.v1':
            raise ValueError('knowledge_job_version_invalid')
    return model.model_validate_json(raw)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def decode_spec(raw):
    try:
        return load(JobSpec, raw)
    except (TypeError, ValueError, RecursionError):
        return None


def _inflate_spec(frame):
    if type(frame) is not bytes or not 0 < len(frame) <= 17408:
        raise ValueError('knowledge_job_corrupt')
    stream = zlib.decompressobj()
    raw = stream.decompress(frame, 16385)
    if len(raw) > 16384 or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError('knowledge_job_corrupt')
    return raw


@dataclass(frozen=True, slots=True, repr=False)
class CompactProof:
    seal: SealDigestInput
    manifest: ContributionManifest
    spec: JobSpec
    checked: CheckedProfile
    sources: tuple


@dataclass(frozen=True, slots=True)
class Origin:
    header: object
    job: object | None
    compact: bool
    error: str | None = None
    spec: JobSpec | None = None
    proof: CompactProof | None = None

    @property
    def scope(self):
        row = self.header if self.compact else self.job
        return None if row is None else (row['creator_account_id'], row['installation_id'])


@dataclass(frozen=True, slots=True)
class OriginRows:
    origin: Origin | None
    sources: tuple
    profile_bytes: bytes | None
    spec: JobSpec | None
    retention: ArchivePolicy | None

    @property
    def locations(self):
        return ((row['conversation_id'], row['message_id']) for row in self.sources)


class ResultReader:
    """The caller owns the connection and the lifetime of its snapshot."""

    def __init__(self, db):
        self.db = db
        self._catalog_version = None
        self._profiles = {}
        self._retention = {}

    def retention_for(self, account):
        if account not in self._retention:
            self._retention[account] = account_retention(self.db, account)
        return self._retention[account]

    def locate(self, identifier, *, by_job=False, budget=None):
        column = 'job_id' if by_job else 'contribution_id'
        compact = self.db.execute(f'SELECT * FROM knowledge_seals WHERE {column}=?', (identifier,)).fetchone()
        legacy = self.db.execute(f'SELECT * FROM knowledge_contributions WHERE {column}=?', (identifier,)).fetchone()
        if compact is None and legacy is not None:
            compact = self.db.execute('SELECT * FROM knowledge_seals WHERE job_id=? OR contribution_id=?',
                                      (legacy['job_id'], legacy['contribution_id'])).fetchone()
        if compact is None and legacy is None:
            return None
        proof = None
        if compact is not None:
            try:
                proof = self._verify_compact(compact, budget)
            except ValueError as error:
                return Origin(None, None, True, str(error))
        header = compact if proof is not None else legacy
        pair = header['job_id'], header['contribution_id']
        if proof is not None:
            conflict = legacy is not None or self.db.execute(
                'SELECT 1 FROM knowledge_contributions WHERE job_id=? OR contribution_id=?', pair).fetchone()
            job = self.db.execute('SELECT job_id FROM knowledge_jobs WHERE job_id=? OR contribution_id=?', pair).fetchone()
        else:
            conflict = False
            job = self.db.execute(f'SELECT {",".join(_JOB_FIELDS)} FROM knowledge_jobs WHERE job_id=?', (pair[0],)).fetchone()
        return self._origin(header, job, self._receipts(*pair), conflict, proof)

    def _receipts(self, job_id, contribution_id):
        return self.db.execute(f'SELECT {",".join(_RECEIPT_FIELDS)} FROM text_analysis_intents '
                               'WHERE job_id=? OR contribution_id=?', (job_id, contribution_id)).fetchall()

    @staticmethod
    def _job_spec(job, job_id, contribution_id):
        spec = decode_spec(job['spec'])
        if (spec is not None and spec.job_id == job['job_id'] == job_id
                and spec.contribution_id == job['contribution_id'] == contribution_id
                and spec.installation_id == job['installation_id'] and spec.creator_account_id == job['creator_account_id']
                and record_digest(spec) == job['spec_sha256']):
            return spec
        return None

    @staticmethod
    def _matching_receipt(receipts, spec, digest, kind, *, required):
        if not receipts:
            return not required
        return len(receipts) == 1 and all(receipts[0][key] == value for key, value in (
            ('job_id', spec.job_id), ('contribution_id', spec.contribution_id), ('state', 'committed'),
            ('authority_kind', kind), ('installation_id', spec.installation_id),
            ('creator_account_id', spec.creator_account_id), ('spec_sha256', digest),
        ))

    @staticmethod
    def _origin(header, job, receipts, conflict, proof=None):
        if header is None:
            return None
        compact = proof is not None
        if conflict or (compact and job is not None):
            return Origin(header, None, compact, 'knowledge_origin_conflict')
        if not compact and job is None:
            return Origin(header, None, False, 'knowledge_job_unavailable')
        spec = proof.spec if compact else ResultReader._job_spec(job, header['job_id'], header['contribution_id'])
        if spec is None:
            return Origin(header, job, compact, 'knowledge_job_corrupt')
        digest = proof.seal.spec_sha256 if compact else job['spec_sha256']
        required = spec.capability.capability_id == 'text-analysis'
        if not ResultReader._matching_receipt(receipts, spec, digest, 'license', required=required):
            return Origin(header, job, compact, 'knowledge_receipt_invalid')
        return Origin(header, job, compact, spec=spec, proof=proof)

    def _verify_compact(self, header, budget):
        version = self.db.execute('PRAGMA schema_version').fetchone()[0]
        if version != self._catalog_version:
            _checked_durable_capacity(self.db)
            self._catalog_version = version
        rows = self.db.execute('SELECT * FROM knowledge_results WHERE job_id=? ORDER BY ordinal LIMIT ?',
                               (header['job_id'], MAX_MEMBERS + 1)).fetchall()
        seal, manifest = _compact_header(header, rows)
        for row, identity in zip(rows, seal.members, strict=True):
            if budget is not None:
                budget.check()
            frame = row['payload']
            _check(_compact_payload_matches(frame, identity), 'knowledge_member_corrupt')
        stored = self.db.execute('SELECT document FROM knowledge_result_profiles WHERE digest=?',
                                 (seal.profile_sha256,)).fetchone()
        try:
            if stored is None or type(stored[0]) is not bytes:
                raise ValueError()
            document, checked = self._profiles.get(seal.profile_sha256, (None, None))
            if document != stored[0]:
                checked = check_profile(stored[0], seal.profile_sha256)
                self._profiles[seal.profile_sha256] = stored[0], checked
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise ValueError('knowledge_profile_corrupt') from None
        try:
            raw = _inflate_spec(header['spec_z'])
        except (ValueError, zlib.error):
            raise ValueError('knowledge_job_corrupt') from None
        spec = decode_spec(raw)
        _check(spec is not None and raw == canonical_bytes(spec) and sha(raw) == seal.spec_sha256
               and spec.job_id == seal.job_id and spec.contribution_id == seal.contribution_id
               and spec.input.source_count == seal.member_count, 'knowledge_job_corrupt')
        _check((spec.creator_account_id, spec.installation_id, spec.organization_id) ==
               (seal.creator_account_id, seal.installation_id, seal.organization_id), 'knowledge_scope_invalid')
        _check(spec.algorithm_profile_sha256 == seal.profile_sha256, 'knowledge_profile_corrupt')
        return CompactProof(seal, manifest, spec, checked, tuple(rows))

    def _capture(self, origin, rows):
        if origin is None or origin.error is not None:
            return OriginRows(origin, (), None, None, None)
        retention = self.retention_for(origin.spec.creator_account_id)
        profile = origin.job['profile'] if origin.proof is None else None
        return OriginRows(origin, tuple(rows), profile, origin.spec, retention)

    def capture_promotion(self, job_id, budget):
        """Read back a new group while its execution rows still prove it."""
        header = self.db.execute('SELECT * FROM knowledge_seals WHERE job_id=?', (job_id,)).fetchone()
        _check(header is not None, 'knowledge_contribution_unavailable')
        proof = self._verify_compact(header, budget)
        origin = Origin(header, None, True, spec=proof.spec, proof=proof)
        return self.capture(origin)

    def capture(self, origin, *, budget=None, limit=MAX_MEMBERS):
        if origin is None or origin.error is not None:
            return self._capture(origin, ())
        if origin.proof is not None:
            rows = origin.proof.sources[:limit + 1]
        else:
            rows = self.db.execute(f'SELECT {_LEGACY_SOURCE_FIELDS} FROM knowledge_sources s '
                                   f'{_LEGACY_SOURCE_JOINS} WHERE s.job_id=? ORDER BY s.ordinal LIMIT ?',
                                   (origin.header['job_id'], limit + 1))
        if budget is not None:
            def charged_rows(cursor):
                for row in cursor:
                    budget.consume()
                    yield row
            rows = charged_rows(rows)
        return self._capture(origin, rows)

    def children(self, enrollment_id, slots, *, include_retired=False, budget=None):
        values = ','.join('(?,?)' for _ in range(len(slots) // 2))
        retired = " OR t.state='result_deleted'" if include_retired else ''
        rows = self.db.execute(f"""WITH wanted(id,slot) AS (VALUES {values})
            SELECT wanted.id AS report_message_id,t.job_id,j.state,t.terminal_reason,t.state AS intent_state,
                   {_columns('t', _RECEIPT_FIELDS)},{_columns('j', _JOB_FIELDS)},
                   {_columns('k', _LEGACY_HEADER_FIELDS)},d.job_id AS compact_job_id,{_LEGACY_SOURCE_FIELDS}
            FROM wanted CROSS JOIN text_analysis_intents t ON t.slot_sha256=wanted.slot
            LEFT JOIN knowledge_jobs j ON j.job_id=t.job_id
            LEFT JOIN knowledge_contributions k ON k.job_id=t.job_id
            LEFT JOIN knowledge_seals d ON d.job_id=t.job_id OR d.contribution_id=t.contribution_id
              OR d.contribution_id=k.contribution_id
            LEFT JOIN knowledge_sources s ON s.job_id=j.job_id AND d.job_id IS NULL
              AND s.ordinal IN (SELECT ordinal FROM knowledge_sources WHERE job_id=j.job_id ORDER BY ordinal LIMIT 2)
            {_LEGACY_SOURCE_JOINS}
            WHERE t.enrollment_id=? AND (d.job_id IS NOT NULL OR (t.authority_kind='license'
              AND (t.state='committed' OR j.state IN ('committed','failed'){retired})))
            ORDER BY j.state,j.committed_at,t.job_id,s.ordinal""", (*slots, enrollment_id))
        for _, group in groupby(rows, key=lambda row: row['job_id']):
            batch = tuple(group)
            first = batch[0]
            if first['compact_job_id'] is not None:
                origin = self.locate(first['compact_job_id'], by_job=True, budget=budget)
                if origin is not None and origin.error is None and origin.proof.seal.job_id != first['job_id']:
                    origin = replace(origin, error='knowledge_origin_conflict')
                yield first, self.capture(origin, limit=1), ()
                continue
            if first['intent_state'] == 'result_deleted':
                yield first, None, ()
                continue
            if first['state'] == 'failed' and first['intent_state'] != 'committed':
                yield first, None, tuple(row['member'] for row in batch if row['ordinal'] is not None)
                continue
            job = _fields(first, 'j', _JOB_FIELDS) if first['j_job_id'] is not None else None
            header = _fields(first, 'k', _LEGACY_HEADER_FIELDS) if first['k_job_id'] is not None else None
            sources = tuple(row for row in batch if row['ordinal'] is not None)
            receipt = _fields(first, 't', _RECEIPT_FIELDS)
            yield first, self._capture(self._origin(header, job, (receipt,), False), sources), ()

    def touched(self, account, messages, pins):
        return self.db.execute('''SELECT k.contribution_id FROM json_each(?1) pin
            CROSS JOIN knowledge_contributions k ON k.contribution_id=pin.value
            WHERE EXISTS (SELECT 1 FROM knowledge_sources s NOT INDEXED
                WHERE s.job_id=k.job_id AND s.creator_account_id=?2
                  AND s.message_id IN (SELECT value FROM json_each(?3)))''',
            (json.dumps(tuple(pins)), account, json.dumps(tuple(messages))))

    def saved_page(self, owner, after):
        owner_scope = origin_scope(owner)
        rows = self.db.execute('''WITH legacy AS (
            SELECT j.contribution_id, j.job_id, CASE WHEN p.job_id IS NULL THEN 'Full' ELSE 'Preview' END AS kind
            FROM knowledge_jobs j
            LEFT JOIN knowledge_contributions f ON f.job_id=j.job_id
            LEFT JOIN text_analysis_preview_outputs p ON p.job_id=j.job_id
            WHERE j.contribution_id>?4 AND j.state='committed' AND (f.job_id IS NOT NULL OR p.job_id IS NOT NULL)
              AND j.creator_account_id=?1 AND j.installation_id=?2 AND json_extract(j.spec,'$.organization_id')=?3
            ORDER BY j.contribution_id LIMIT 51
        ), compact AS (
            SELECT contribution_id,job_id,'Full' AS kind FROM knowledge_seals
            WHERE creator_account_id=?1 AND installation_id=?2 AND organization_id=?3 AND contribution_id>?4
            ORDER BY contribution_id LIMIT 51
        ) SELECT * FROM legacy UNION ALL SELECT * FROM compact ORDER BY contribution_id LIMIT 51''',
            (*owner_scope, after)).fetchall()
        for row in rows:
            if row['kind'] == 'Full':
                origin = self.locate(row['contribution_id'])
                if origin is None or origin.error is not None:
                    raise ValueError(origin.error if origin else 'knowledge_contribution_unavailable')
                if origin.proof is not None and origin_scope(origin.proof.spec) != owner_scope:
                    raise ValueError('knowledge_scope_invalid')
            else:
                self.require_preview_only(row['job_id'], row['contribution_id'])
        return rows

    def require_preview_only(self, job_id, contribution_id):
        if (self.locate(job_id, by_job=True) is not None or self.locate(contribution_id) is not None):
            raise ValueError('knowledge_origin_conflict')
        job = self.db.execute(f'SELECT {",".join(_JOB_FIELDS)} FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone()
        output = self.db.execute('SELECT contribution_id FROM text_analysis_preview_outputs WHERE job_id=?', (job_id,)).fetchone()
        if job is None or job['state'] != 'committed' or output is None or output['contribution_id'] != contribution_id:
            raise ValueError('knowledge_receipt_invalid')
        spec = self._job_spec(job, job_id, contribution_id)
        if spec is None or not self._matching_receipt(self._receipts(job_id, contribution_id), spec,
                                                      job['spec_sha256'], 'preview', required=True):
            raise ValueError('knowledge_receipt_invalid')


@dataclass(frozen=True, slots=True, repr=False)
class SealedMember:
    source: SourceMemberSpec
    identity: MemberIdentity
    frame: bytes
    participant_id: str | None = None
    record: v2.EnrichmentRecord | None = None

    @property
    def location(self):
        return self.source.location.conversation_id, self.source.location.message_id


@dataclass(frozen=True, slots=True, repr=False)
class SealedResult:
    spec: JobSpec
    checked: CheckedProfile
    manifest: ContributionManifest
    members: tuple[SealedMember, ...]
    compact: bool
    created_at: float
    sealed_at: float | None

    @property
    def profile(self):
        return self.checked.profile


@dataclass(frozen=True, slots=True, repr=False)
class CommittedCapture:
    seal: SealedResult
    evidence: tuple


@dataclass(frozen=True, slots=True, repr=False)
class CommittedValidation:
    outcome: Literal['valid', 'invalid', 'superseded', 'not_readable']
    reason: str | None = None
    capture: CommittedCapture | None = None
    records: tuple = ()

    @property
    def manifest(self):
        return self.capture.seal.manifest if self.capture is not None else None

    @property
    def profile(self):
        return self.capture.seal.profile if self.capture is not None else None


def origin_scope(spec):
    return spec.creator_account_id, spec.installation_id, spec.organization_id


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _legacy_members(rows, spec):
    try:
        sources = tuple(load(SourceMemberSpec, row['member']) for row in rows)
    except (TypeError, ValueError):
        raise ValueError('knowledge_inventory_invalid') from None
    _check_inventory(spec, sources)
    for member, row in zip(sources, rows, strict=True):
        _check(row['ordinal'] == member.ordinal and row['source_account_id'] == spec.creator_account_id
               and (row['conversation_id'], row['message_id']) == (member.location.conversation_id, member.location.message_id)
               and row['stored_source_ref'] == member.source.source_ref, 'knowledge_inventory_invalid')
        _check(row['record'] is not None, 'knowledge_member_missing')
        try:
            identity = load(MemberIdentity, row['identity'])
            frame = bytes(row['record'])
        except (TypeError, ValueError):
            raise ValueError('knowledge_member_corrupt') from None
        _check(identity.ordinal == member.ordinal and identity.source_member_sha256 == record_digest(member)
               and identity.record_sha256 == sha(frame)
               and identity.producing_attempt_fence == row['producing_attempt_fence']
               and identity.producing_job_attempt_id == row['producing_job_attempt_id'], 'knowledge_member_corrupt')
        _check(row['producer_exists'], 'knowledge_producer_invalid')
        yield SealedMember(member, identity, frame, row['participant_id'])


def _compact_payload_matches(frame, identity):
    return type(frame) is bytes and 0 < len(frame) <= v2.MAX_RECORD_BYTES and sha(frame) == identity.record_sha256


def _compact_members(rows, seal, checked, source_guard):
    for row, identity in zip(rows, seal.members, strict=True):
        try:
            frame = row['payload']
            _check(row['job_id'] == seal.job_id
                   and all(row[name] == getattr(identity, name) for name in SealMember.model_fields)
                   and _compact_payload_matches(frame, identity), 'knowledge_member_corrupt')
            record = v2.read_record(frame, profile=checked)
            _check(json.loads(frame)['schema_version'] == 'nlp-result.v4', 'knowledge_member_corrupt')
        except (IndexError, KeyError, TypeError, ValueError):
            raise ValueError('knowledge_member_corrupt') from None
        location = (identity.conversation_id, identity.message_id)
        binding = source_guard.stored_binding(seal.creator_account_id, location, identity.participant_id,
                                              identity.source_version)
        member = SourceMemberSpec(ordinal=identity.ordinal, location=dict(zip(('conversation_id', 'message_id'), location)),
                                  source=binding, source_revision=identity.source_revision, text_sha256=identity.text_sha256)
        _check(binding.source_ref == identity.source_ref and record.source == binding
               and record_digest(member) == identity.source_member_sha256, 'knowledge_inventory_invalid')
        yield SealedMember(member, identity, frame, identity.participant_id, record)


def _check_inventory(spec, members):
    _check(len(members) == spec.input.source_count and inventory_digest(members) == spec.input.inventory_sha256
           and all(member.ordinal == ordinal for ordinal, member in enumerate(members))
           and len({member.source.source_ref for member in members}) == len(members), 'knowledge_inventory_invalid')


def _legacy_header(header, job):
    try:
        manifest = load(ContributionManifest, header['manifest'])
    except (TypeError, ValueError):
        raise ValueError('knowledge_manifest_corrupt') from None
    _check(job['state'] == 'committed' and manifest.contribution_id == job['contribution_id']
           and manifest.attempt_fence == header['sealing_attempt_fence']
           and manifest.job_attempt_id == header['sealing_job_attempt_id']
           and manifest.source_valid_until == header['source_valid_until'], 'knowledge_manifest_corrupt')
    return manifest


def _compact_header(header, rows):
    try:
        count = header['member_count']
        members = tuple(SealMember.model_validate({key: row[key] for key in SealMember.model_fields}) for row in rows)
        fields = {key: header[key] for key in SealDigestInput.model_fields.keys() - {'members'}}
        seal = SealDigestInput(**fields, members=members)
    except (IndexError, KeyError, TypeError, ValueError):
        raise ValueError('knowledge_seal_corrupt') from None
    _check(len(rows) == count and len(rows) <= MAX_MEMBERS, 'knowledge_inventory_invalid')
    _check(seal_digest(seal) == header['seal_sha256']
           and (seal.source_valid_until is None or seal.source_valid_until > seal.sealed_at), 'knowledge_seal_corrupt')
    manifest = ContributionManifest(job_id=seal.job_id, contribution_id=seal.contribution_id,
        attempt_fence=seal.sealing_attempt_fence, job_attempt_id=seal.sealing_job_attempt_id,
        scope_sha256=seal.spec_sha256, member_count=seal.member_count, ordered_members_sha256=members_digest(members),
        profile_sha256=seal.profile_sha256, authorization_epoch=seal.authorization_epoch,
        source_valid_until=seal.source_valid_until)
    _check(record_digest(manifest) == header['manifest_sha256'], 'knowledge_manifest_corrupt')
    _check(all(member.ordinal == ordinal and member.creator_account_id == seal.creator_account_id
               for ordinal, member in enumerate(members))
           and len({member.source_ref for member in members}) == len(members), 'knowledge_inventory_invalid')
    producers = {seal.sealing_attempt_fence: seal.sealing_job_attempt_id}
    for member in members:
        fence = member.producing_attempt_fence
        _check(fence <= seal.sealing_attempt_fence and producers.setdefault(fence, member.producing_job_attempt_id)
               == member.producing_job_attempt_id, 'knowledge_producer_invalid')
    return seal, manifest


def prepare_seal(rows, *, scope, source_guard, profile_sha256=None, expected_location=None):
    origin = rows.origin
    if origin is None:
        raise ValueError('knowledge_contribution_unavailable')
    if origin.error is not None:
        raise ValueError(origin.error)
    spec, header, compact = rows.spec, origin.header, origin.compact
    job = header if compact else origin.job
    _check(spec is not None and spec.job_id == job['job_id'] and record_digest(spec) == job['spec_sha256'],
           'knowledge_job_corrupt')
    _check(origin_scope(spec) == scope and origin.scope == scope[:2], 'knowledge_scope_invalid')
    try:
        checked = origin.proof.checked if compact else CheckedProfile(rows.profile_bytes)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError('knowledge_profile_corrupt') from None
    digest = checked.digest
    _check(digest == spec.algorithm_profile_sha256 and (profile_sha256 is None or digest == profile_sha256),
           'knowledge_profile_corrupt')
    if compact:
        seal, manifest = origin.proof.seal, origin.proof.manifest
        _check(seal.account_ref == source_guard.account_ref(seal.creator_account_id), 'knowledge_seal_corrupt')
        _check(len(rows.sources) == seal.member_count, 'knowledge_inventory_invalid')
        members = tuple(_compact_members(rows.sources, seal, checked, source_guard))
        _check_inventory(spec, tuple(member.source for member in members))
    else:
        manifest = _legacy_header(header, job)
        members = tuple(_legacy_members(rows.sources, spec))
    _check(record_digest(manifest) == header['manifest_sha256'] and manifest.scope_sha256 == job['spec_sha256']
           and manifest.job_id == spec.job_id and manifest.contribution_id == spec.contribution_id
           and manifest.contribution_id == header['contribution_id'] and manifest.profile_sha256 == digest
           and manifest.member_count == len(members)
           and manifest.ordered_members_sha256 == members_digest(member.identity for member in members),
           'knowledge_manifest_corrupt')
    _check(expected_location is None or (len(members) == 1 and members[0].location == expected_location),
           'knowledge_inventory_invalid')
    return SealedResult(spec, checked, manifest, members, compact, job['created_at'],
                        header['sealed_at'] if compact else job['committed_at'])


def validate_committed(rows, live, *, scope, now, source_guard, profile_sha256=None, expected_location=None):
    """Validate an entire origin before any member can be used."""
    if rows is None:
        return CommittedValidation('not_readable', 'knowledge_read_unavailable')
    try:
        seal = prepare_seal(rows, scope=scope, source_guard=source_guard, profile_sha256=profile_sha256,
                            expected_location=expected_location)
    except ValueError as error:
        return CommittedValidation('invalid', str(error))
    capture = CommittedCapture(seal, tuple(live.get(member.location) for member in seal.members))
    # Verify the original issue period even when the owner later changes the archive.
    # The current account policy alone determines whether a member may still be read.
    header = rows.origin.header
    issued = header['issued_days'] if 'issued_days' in header.keys() else PARTICIPANT_ANALYTICS_MAX_DAYS
    expiry, records = [], []
    for member, source in zip(seal.members, capture.evidence, strict=True):
        if source is None:
            return CommittedValidation('superseded', 'knowledge_source_changed')
        stored = member.source
        current = source_guard.binding(source)
        if (source.account_id != seal.spec.creator_account_id or stored.source.account_scope != current.account_scope
                or stored.source.source_ref != current.source_ref):
            return CommittedValidation('invalid', 'knowledge_inventory_invalid')
        if stored.source.source_version != current.source_version:
            return CommittedValidation('superseded', 'knowledge_source_changed')
        if stored.source != current or sha(source.text.encode('utf-8')) != stored.text_sha256:
            return CommittedValidation('invalid', 'knowledge_source_digest_mismatch')
        if issued is not None:
            expiry.append(source.sent_at.timestamp() + issued * 86400)
        deadline = rows.retention.analysis_due(source.sent_at)
        if deadline is not None and deadline.timestamp() <= now:
            return CommittedValidation('superseded', 'knowledge_source_expired')
        try:
            if member.record is None:
                record = source_guard.record(seal.checked, source, member.frame)
            else:
                record = source_guard.record(seal.checked, source, member.frame, resolved=member.record)
        except ValueError:
            return CommittedValidation('invalid', 'knowledge_member_corrupt')
        records.append((record, member.identity.record_sha256))
    if seal.manifest.source_valid_until != min(expiry, default=None):
        return CommittedValidation('invalid', 'knowledge_manifest_corrupt')
    return CommittedValidation('valid', capture=capture, records=tuple(records))


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryMember:
    seal: SealedResult
    member: SealedMember
    record: v2.EnrichmentRecord
    valid_until: float | None = None

    def matches(self, other):
        version = 'nlp-result.v4' if self.seal.compact else self.record.schema_version
        other_version = 'nlp-result.v4' if other.seal.compact else other.record.schema_version
        if version == other_version:
            return self.member.frame == other.member.frame
        return self.record == other.record and self._sealed_metadata() == other._sealed_metadata()

    def _sealed_metadata(self):
        identity_fields = set(MemberIdentity.model_fields) - {'record_sha256'}
        return (self.seal.spec, self.seal.profile, self.seal.created_at, self.seal.sealed_at,
                self.seal.manifest.model_dump(exclude={'ordered_members_sha256'}),
                tuple((member.source, member.participant_id, member.identity.model_dump(include=identity_fields))
                      for member in self.seal.members))

    @property
    def report_input(self):
        return self.record, self.member.identity.record_sha256, self.seal.manifest, len(self.member.frame)
