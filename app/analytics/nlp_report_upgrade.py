"""One-time adoption of an existing saved decision during the report migration.

Only the original, matching command and its reconciled projection establish
the choice. Neither can authorize a read or a new execution.
"""
import hashlib
import json

from app.analytics.nlp_findings_store import digest
from app.analytics.opaque_refs import account_ref
from app.models.text_analysis_enrollment import CurrentEnrollment, EnrollmentCommand, EnrollmentCommandReceipt
from app.models.text_analysis_jobs import EnrollmentIntent
from app.nlp.presentation import catalogue_resolver, frozen_labels
from app.nlp.profiles import read_profile
from app.nlp.release_catalog import canonical as canonical_bytes
from app.persistence.contributions import _load
from app.persistence.findings_selection import select_in
from app.persistence.migrations import MigrationError
from app.persistence.text_analysis_enrollment import TextAnalysisEnrollmentStore
from app.persistence.text_analysis_jobs import TextAnalysisJobStore


def _presentation(db, ref, profile):
    if not any(a.format_id == 'nlp-presentation.v1' for a in profile.artifacts):
        return None
    row = db.execute(
        "SELECT s.snapshot_id,s.document FROM nlp_generation_refs r JOIN projection_generations g USING(generation_id) "
        "JOIN nlp_snapshots s ON s.account_ref=r.account_ref AND s.snapshot_id=r.snapshot_id WHERE r.account_ref=? AND g.status='active'", (ref,)
    ).fetchone()
    if not row or hashlib.sha256(row[1]).hexdigest() != row[0]:
        raise ValueError('saved_catalogue_missing')
    labels = json.loads(row[1])['read_inventory']['labels']
    fields = ('task_contract', 'taxonomy', 'category_id', 'display_label')
    raw = canonical_bytes(dict(policy_id=profile.presentation.policy_id, revision=profile.presentation.revision,
                               labels=[{k: item[k] for k in fields} for item in labels]))
    if labels != frozen_labels(profile, catalogue_resolver(profile, raw)):
        raise ValueError('saved_catalogue_mismatch')
    return raw


def _command(db, owner):
    # A retirement receipt has no current enrollment. Its original command names
    # the exact retired enrollment whose saved results may still be visible.
    matches = []
    for row in db.execute(
            'SELECT * FROM text_analysis_enrollment_commands WHERE installation_id=? AND creator_account_id=? '
            'AND principal_id=?', (owner['installation_id'], owner['creator_account_id'], owner['principal_id'])):
        receipt = _load(EnrollmentCommandReceipt, row['receipt'])
        if receipt.mode_version != owner['mode_version']:
            continue
        command = _load(EnrollmentCommand, row['meaning'])
        if (receipt.command_key != row['command_key'] or command.command_key != receipt.command_key
                or receipt.meaning_sha256 != row['meaning_sha256']
                or hashlib.sha256(row['meaning']).hexdigest() != row['meaning_sha256']
                or command.expected_mode_version + 1 != receipt.mode_version
                or receipt.enrollment_id != owner['enrollment_id']
                or (command.action == 'retire') != (receipt.enrollment_id is None)):
            raise ValueError('saved_command_mismatch')
        matches.append((receipt, command))
    (result,) = matches
    return result


def _verified_choice(db, enrollment_store, owner, mirror):
    receipt, command = _command(db, owner)
    current = CurrentEnrollment(**dict(owner), state=receipt.state, capsule_available=bool(receipt.enrollment_id))
    enrollment = current.enrollment_id or command.expected_enrollment_id
    row = db.execute('SELECT * FROM text_analysis_enrollments WHERE enrollment_id=? AND installation_id=? '
                     'AND creator_account_id=? AND principal_id=?',
                     (enrollment, current.installation_id, current.creator_account_id, current.principal_id)).fetchone()
    if (row is None or row['state'] != current.state or hashlib.sha256(row['meaning']).hexdigest() != row['meaning_sha256']):
        raise ValueError('saved_enrollment_mismatch')
    intent = _load(EnrollmentIntent, row['meaning'])
    capsule = enrollment_store._capsule_in(db, enrollment, intent)
    identity = capsule.identity
    profile = read_profile(capsule.profile_bytes)
    profile_id = profile.identity_digest()
    reconciled = profile_id if current.enrollment_id else None
    if ((identity.installation_id, identity.creator_account_id, identity.principal_id) !=
            (current.installation_id, current.creator_account_id, current.principal_id)
            or row['context'] != intent.run_context or row['external_key'] != intent.external_key
            or mirror['enrollment_id'] != current.enrollment_id or mirror['mode_version'] != current.mode_version
            or mirror['profile_sha256'] != reconciled or read_profile(mirror['profile_json']).identity_digest() != profile_id
            or mirror['binding_sha256'] != digest({'current': current.model_dump(), 'profile': reconciled})
            or mirror['mode'] not in ('removed', 'paused' if current.state == 'retired' else current.state)):
        raise ValueError('saved_selection_mismatch')
    return enrollment, profile


def adopt_saved_choices(projection, repository):
    from app.persistence.database import ProjectionsSQLite, _checked_capacity_rows

    from contextlib import nullcontext

    # Hold the old projection stable through canonical commit. The migration
    # itself is restartable and may never overwrite a later decision.
    mirrors = projection.execute('SELECT 1 FROM nlp_enrollment_reconciliation LIMIT 1').fetchone()
    if mirrors and repository is None:
        raise MigrationError('saved selection requires canonical storage')
    try:
        with repository.database.transaction() if mirrors else nullcontext() as db:
            projection.execute('BEGIN IMMEDIATE')
            try:
                totals = _checked_capacity_rows(projection, 'analytics_capacity', creating_version=37)
            except ValueError as error:
                raise MigrationError('saved selection accounting unavailable') from error
            if totals != ProjectionsSQLite.scan_capacity(projection):
                raise MigrationError('saved selection accounting mismatch')
            if mirrors:
                _adopt(projection, repository, db)
    finally:
        if projection.in_transaction:
            projection.rollback()


def _adopt(projection, repository, db):
    enrollment_store = TextAnalysisEnrollmentStore(TextAnalysisJobStore(repository))
    mirrors = {r['account_ref']: r for r in projection.execute(
        'SELECT a.account_ref,a.mode,a.profile_json,r.canonical_store_id,r.enrollment_id,r.mode_version,'
        'r.profile_sha256,r.binding_sha256 FROM nlp_accounts a JOIN nlp_enrollment_reconciliation r USING(account_ref) '
        "WHERE a.mode!='withdrawn' AND a.dependency_intent IS NULL AND (a.mode='removed' OR NOT EXISTS("
        "SELECT 1 FROM nlp_erasure_state e WHERE e.account_ref=a.account_ref AND e.phase!='complete'))")}
    store = db.execute('SELECT store_id FROM knowledge_store_identity WHERE singleton=1').fetchone()[0]
    owners = db.execute(
        'SELECT c.* FROM text_analysis_account_current c LEFT JOIN authoritative_pair p ON p.singleton=1 '
        'WHERE (p.singleton IS NULL OR (p.valid=1 AND p.canonical_store_id=? AND p.installation_id=c.installation_id)) '
        'AND NOT EXISTS(SELECT 1 FROM findings_selections s WHERE s.creator_account_id=c.creator_account_id '
        'AND s.installation_id=c.installation_id)', (store,))
    for owner in owners:
        installation, account = owner['installation_id'], owner['creator_account_id']
        ref = account_ref(account)
        mirror = mirrors.get(ref)
        if mirror is None or mirror['canonical_store_id'] != store:
            continue
        try:
            enrollment, profile = _verified_choice(db, enrollment_store, owner, mirror)
            removed = mirror['mode'] == 'removed'
            binding = None if removed else _presentation(projection, ref, profile)
        except (TypeError, KeyError, ValueError):
            # No unambiguous owner. Only a new explicit decision can select this view.
            continue
        if removed:
            db.execute("INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,state) "
                       "VALUES(?,?,1,'removed')", (installation, account))
        else:
            select_in(db, installation, account, profile.identity_digest(), enrollment=enrollment, binding=binding)
    if repository._capacity(db)[1] > repository.max_storage_bytes:
        raise MigrationError('saved selection exceeds canonical capacity')
