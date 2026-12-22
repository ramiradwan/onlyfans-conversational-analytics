"""Explicit dependency lifecycle; absent release inputs always remain unavailable."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import errno
import hashlib
import copy
import json
import os
from pathlib import Path
import shutil
import re
import threading
import time
from uuid import uuid4

import httpx

from app.analytics.nlp_execution import require_findings_execution
from app.nlp import adapter
from app.nlp.contracts import NlpBoundaryError
from app.nlp.artifact_store import DATA_ROLES, ArtifactStoreError, inventory_stamp
from app.nlp.profile_authentication import authenticate_profile, MAX_ENVELOPE_BYTES
from app.nlp.profiles import MAX_SAFE_INTEGER, ResourcePolicy, canonical_bytes, validate_resource_policy, read_profile
from app.nlp.release_catalog import (verify_catalog, canonical, require, DependencyRejected,
                                    CATALOG_ENVELOPE_BYTES, MAX_WITHDRAWALS)
from app.persistence.private_files import (reject_path_aliases, apply_private_directory_security,
    apply_private_file_security, private_file_identity, sync_directory)
from app.services.nlp_distribution import ACQUISITION_SECONDS, BLOCK_BYTES

PARTIAL_CHECKPOINT_BYTES = 8 * 1024 * 1024
TRANSFER_RETRY_DELAYS = (2, 8, 30) + (60,) * (ACQUISITION_SECONDS // 60 + 8)
RECHECK_SECONDS = 1


@dataclass
class RecheckCounts:
    """Full source checks and cheap flag reads made by one execution scope."""
    full_runs: int = 0
    cheap_reads: int = 0


class RecheckAllowance:
    """One residence's allowance. A capped site reads memory within RECHECK_SECONDS of the last full run."""
    def __init__(self, monotonic):
        self.monotonic, self.counts, self.last_full = monotonic, RecheckCounts(), None

    def run(self, full, cheap=None, *, capped=True):
        # Any full run restarts the allowance.
        if (capped and cheap is not None and self.last_full is not None
                and self.monotonic() - self.last_full < RECHECK_SECONDS):
            self.counts.cheap_reads += 1
            return cheap()
        started = self.monotonic()
        self.counts.full_runs += 1
        stopped = full()
        self.last_full = started
        return stopped


class ProcessOwners:
    """Observe an exact process lifetime; inaccessible observations fail closed."""
    def identity(self, pid):
        if os.name != 'nt':
            try:
                body = Path('/proc') / str(pid) / 'stat'
                fields = body.read_text().rsplit(')', 1)[1].split()
                return {'pid': pid, 'birth': fields[19]}
            except FileNotFoundError:
                return None
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000 | 0x00100000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:
                return None
            raise DependencyRejected('nlp_owner_observation')
        try:
            values = [wintypes.FILETIME() for _ in range(4)]
            require(kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in values)), 'nlp_owner_observation')
            status = kernel.WaitForSingleObject(handle, 0)
            if status == 0:
                return None
            require(status == 258, 'nlp_owner_observation')
            birth = values[0].dwLowDateTime | values[0].dwHighDateTime << 32
            return {'pid': pid, 'birth': str(birth)}
        finally:
            kernel.CloseHandle(handle)

    def absent(self, owner):
        return self.identity(owner['pid']) != owner


class DependencyService:
    """One Brain owner serializes acquisition and short authority commits.

    Approval and engine providers are release-owned constructor dependencies.
    Neither signatures, HTTP requests nor database rows can provide them.
    """
    def __init__(self, persistence, artifacts, findings, source, distribution, *, keys,
                 approvals, engine_provider, resource_policy, spool_root,
                 clock=time.time, monotonic=time.monotonic, owners=None, preparation_admission=None):
        require(type(resource_policy) is ResourcePolicy)
        if preparation_admission is not None:
            from app.nlp.preparation import PreparationAdmission
            from app.nlp.engine_provider import ProcessEngineProvider
            require(type(preparation_admission) is PreparationAdmission
                    and type(engine_provider) is ProcessEngineProvider
                    and engine_provider.preparation_only is (preparation_admission.execution is None),
                    'nlp_preparation_only')
        self.preparation_admission = preparation_admission
        self.policy = ResourcePolicy.model_validate_json(resource_policy.model_dump_json())
        require(artifacts.limits.maximum_store_bytes <= self.policy.installed_bytes, 'nlp_installed_limit')
        self.persistence, self.artifacts, self.findings, self.source = persistence, artifacts, findings, source
        self.distribution, self.keys, self.approvals, self.engine = distribution, copy.deepcopy(keys), approvals, engine_provider
        self.clock, self.monotonic, self.owners = clock, monotonic, owners or ProcessOwners()
        self.spool = reject_path_aliases(Path(spool_root))
        require(self.spool.is_absolute(), 'nlp_spool_root')
        self.gate = persistence.gate
        self.thread = None
        self.stopping = threading.Event()
        self._retry_wakeup = threading.Event()
        self._scheduled_retry = None
        self.available = {}
        self.catalog = None
        self.failure = None
        self.owner = None
        self.clock_floor = 0
        self._started = False
        self.blocked = False
        self.cached_profiles = []
        self.prepared_stamps = {}
        self.withdrawals = set()
        self.active = threading.Condition(self.gate)
        self.pins = {}
        self.execution_owner = None
        self.resume_granularity = ('verified_files_and_rehashed_prefix'
            if callable(getattr(distribution, 'stream_artifact', None)) else 'verified_files_current_file_restarts')

    def disable(self):
        """Isolate optional startup failure without modifying durable authority."""
        with self.gate:
            self.blocked = True
            self.failure = 'nlp_dependency_unavailable'
            self.available.clear()
        return self.close()

    def start(self):
        # Startup revalidates disk only. No HTTP, acquisition, warmup or analysis.
        require(not self._started, 'nlp_service_started')
        self._started = True
        self.owner = self.owners.identity(os.getpid())
        require(self.owner is not None)
        trust = hashlib.sha256(canonical(self.keys)).hexdigest()
        state = self.persistence.initialize(trust)
        self.withdrawals = set(state['withdrawals'])
        self.cached_profiles = self.persistence.profiles()
        self._now(state)
        if state['catalog_jws']:
            catalog, digest = verify_catalog(state['catalog_jws'].encode('ascii'), self.keys)
            require(digest == state['catalog_sha256'] and catalog.sequence == state['sequence'])
            self.catalog = catalog
        for operation in self.persistence.operations():
            if operation['kind'] == 'pin' and operation['state'] == 'running':
                require(self.owners.absent(operation['owner']), 'nlp_operation_owner_live')
                operation['state'] = 'complete'
                self.persistence.operation(operation)
            if operation['kind'] == 'remove' and operation['state'] == 'pending':
                require(self.owners.absent(operation['owner']), 'nlp_operation_owner_live')
                if operation.get('storage'):
                    self.artifacts.recover_interrupted(operation['storage'],
                        owner_absent=lambda op=operation: self.owners.absent(op['owner']))
                operation.update(owner=self.owner, storage=None)
                self.persistence.operation(operation)
                profile = next(p for p, closure, _ in self.persistence.profiles() if closure == operation['closure'])
                self._perform_remove(profile, operation)
            if operation['kind'] == 'acquire' and operation['state'] in (
                    'running', 'paused', 'interrupted', 'cancelled', 'cleanup_required'):
                require(self.owners.absent(operation['owner']), 'nlp_operation_owner_live')
                if operation.get('storage'):
                    self.artifacts.recover_interrupted(operation['storage'],
                        owner_absent=lambda op=operation: self.owners.absent(op['owner']))
                    operation['storage'] = None
                if operation['state'] in ('cancelled', 'cleanup_required'):
                    directory = self.spool / operation['id']
                    if directory.exists():
                        self._clean_spool(directory, operation)
                    operation.update(state='cancelled', files={}, verified={}, partials={})
                elif operation['state'] != 'paused':
                    operation['state'] = 'interrupted'
                operation['in_flight'] = False
                self.persistence.operation(operation)
        self.reconcile()

    def _now(self, state):
        now = self.clock()
        require(type(now) in (int, float) and 0 <= now <= 2**53 - 1
                and now >= max(state['clock_high_water'], self.clock_floor), 'nlp_clock_rollback')
        self.clock_floor = int(now)
        return int(now)

    def _authority(self, *, fresh=False, connections=None):
        require(not self.blocked, 'nlp_dependency_unavailable')
        return self._validate_authority(self.persistence.authority(connections=connections), fresh=fresh)

    def _validate_authority(self, state, *, fresh=False):
        require(not self.blocked, 'nlp_dependency_unavailable')
        now = self._now(state)
        if fresh:
            require(self.catalog is not None and self.catalog.issued_at <= now < self.catalog.expires_at,
                    'nlp_metadata_expired')
        return state, now

    def learn(self, raw):
        self._running()
        catalog, digest = verify_catalog(raw, self.keys)
        with self.gate:
            def transform(state):
                now = self._now(state)
                require(catalog.issued_at <= now < catalog.expires_at, 'nlp_metadata_expired')
                require(catalog.sequence >= state['sequence'] and
                    (catalog.sequence != state['sequence'] or digest == state['catalog_sha256']), 'nlp_catalog_replay')
                withdrawn = sorted(set(state['withdrawals']) | set(catalog.withdrawals))
                require(len(withdrawn) <= MAX_WITHDRAWALS, 'nlp_withdrawal_limit')
                return {**state, 'sequence': catalog.sequence, 'catalog_sha256': digest,
                    'catalog_jws': state['catalog_jws'] if digest == state['catalog_sha256'] else raw.decode('ascii'), 'clock_high_water': now,
                    'epoch': state['epoch'] + int(digest != state['catalog_sha256']), 'withdrawals': withdrawn}
            state = self.persistence.update(transform)
            self.withdrawals = set(state['withdrawals'])
            self.catalog = catalog
            # Authority commits first; callbacks immediately observe it even if derived invalidation fails.
            for digest in state['withdrawals']:
                self.available.pop(digest, None)
                self.findings.withdraw_profile(digest)
        return state['sequence']

    def refresh(self):
        require(self.distribution is not None, 'nlp_unavailable')
        raw = self.distribution.read('catalog.jws', CATALOG_ENVELOPE_BYTES,
            check=self._running, deadline=self.monotonic() + ACQUISITION_SECONDS)
        return self.learn(raw)

    def _running(self):
        require(not self.blocked, 'nlp_dependency_unavailable')
        require(not self.stopping.is_set(), 'nlp_cancelled')

    def _entry(self, profile_id, revision):
        state, _ = self._authority(fresh=True)
        matches = [e for e in self.catalog.profiles if (e.profile_id, e.revision) == (profile_id, revision)]
        require(len(matches) == 1, 'nlp_profile_unknown')
        require(matches[0].profile_sha256 not in state['withdrawals'], 'nlp_profile_withdrawn')
        return matches[0]

    def _admit_release(self, profile, *, fresh=False, connections=None):
        self._running()
        state, _ = self._authority(fresh=fresh, connections=connections)
        digest = profile.identity_digest()
        require(digest not in state['withdrawals'], 'nlp_profile_withdrawn')
        require(self.approvals is not None and self.engine is not None
                and self.approvals(profile) is True, 'nlp_release_unapproved')
        validate_resource_policy(profile, self.policy)
        if self.preparation_admission is not None:
            self.preparation_admission.require(profile, self.policy)
        if fresh:
            self.persistence.update(lambda current: {**current, 'clock_high_water': self._now(current)})
        return state['epoch']

    def _admit(self, profile, *, fresh=False, connections=None):
        epoch = self._admit_release(profile, fresh=fresh, connections=connections)
        require(self.engine.current(profile.components[0].engine), 'nlp_engine_unavailable')
        return epoch

    def _require_preparation(self, profile):
        if self.preparation_admission is None:
            require_findings_execution()
        else:
            self.preparation_admission.require(profile, self.policy)

    def _observe(self, profile, check, *, deadline, fresh):
        with self.gate:
            self._admit_release(profile, fresh=fresh)
            self._require_preparation(profile)
        check()
        self.engine.observe(profile, check, deadline=deadline)
        check()
        with self.gate:
            self._admit(profile, fresh=fresh)
            self._require_preparation(profile)

    def ready(self, profile, *, connections=None):
        with self.gate:
            try:
                self._admit(profile, connections=connections)
                return profile.identity_digest() in self.available
            except (ValueError, OSError, TypeError):
                return False

    def resident(self, profile):
        """The readiness facts this process holds in memory. Takes no gate and reads no store."""
        try:
            self._running()
            digest = profile.identity_digest()
            require(digest not in self.withdrawals and self.approvals is not None and self.engine is not None
                    and self.approvals(profile) is True, 'nlp_release_unapproved')
            validate_resource_policy(profile, self.policy)
            if self.preparation_admission is not None:
                self.preparation_admission.require(profile, self.policy)
            return bool(self.engine.current(profile.components[0].engine)) and digest in self.available
        except (ValueError, OSError, TypeError):
            return False

    def presentation_resolver(self, profile):
        return self.presentation(profile)[1]

    def presentation(self, profile):
        """Freeze display data without requiring an engine or executing pack code."""
        from app.nlp.presentation import load_presentation
        return load_presentation(profile, lambda artifact_id: self.artifacts.read_configuration(
            profile, artifact_id, cancellation_check=self._running))

    def _require_execution_owner(self, profile):
        if self.preparation_admission is not None:
            from app.services.installed_text_analysis_selection import InstalledLicenseSelection
            selected = self.preparation_admission.execution
            require(selected is not None and type(getattr(self.execution_owner,'selection',None)) is InstalledLicenseSelection
                    and self.execution_owner.selection.installed_authorities.release == selected
                    and profile.identity_digest() == selected.profile_sha256, 'nlp_preparation_only')

    @contextmanager
    def publication(self, profile):
        # Short authority gate spans the actual analytics commit. No model job holds it.
        self._require_execution_owner(profile)
        require(self.preparation_admission is None, 'nlp_authenticated_command_required')
        with self.gate:
            require(self.ready(profile), 'nlp_dependency_unavailable')
            yield

    @contextmanager
    def retain(self, profile, *, binding=None, attempt=None, allowance=None, connections=None):
        """Keep one lazy worker and at most one prepared component in this scope."""
        self._require_execution_owner(profile)
        require_findings_execution()
        def authorize():
            if self.preparation_admission is None:
                return
            from app.models.text_analysis_preview_execution import PreviewFindingsBinding
            from app.services.text_analysis_execution import LicensedFindingsBinding
            if type(binding) is LicensedFindingsBinding:
                require(binding.profile == profile and attempt is None, 'nlp_execution_scope_invalid')
                self.execution_owner.authorize_binding(binding, binding.locator.creator_account_id, connections=connections)
                with binding.execution._fence('resume', connections=connections):
                    pass
            elif type(binding) is PreviewFindingsBinding:
                from app.services.text_analysis_preview import preview_service
                service = preview_service()
                require(service is not None and service.dependencies is self and binding.profile == profile
                        and attempt is not None, 'nlp_execution_scope_invalid')
                service.check(binding, attempt)
            else:
                raise DependencyRejected('nlp_authenticated_command_required')

        authorize()
        with self._retention(profile, ready=True):
            stack = ExitStack()
            session = prepared = scope_deadline = dispatch_deadline = current_cancelled = None
            broken = closed = False
            dispatch = threading.Lock()
            allowance = RecheckAllowance(self.monotonic) if allowance is None else allowance

            def full_form():
                return getattr(current_cancelled, 'admit', current_cancelled)

            def admitted():
                if current_cancelled is not None and full_form()():
                    return True
                with self.gate:
                    local = connections if connections and connections.thread is threading.current_thread() else None
                    self._admit(profile, connections=local)
                return False

            def stopped(capped):
                self._running()
                require(self.monotonic() < dispatch_deadline, 'nlp_deadline')
                return allowance.run(admitted, getattr(current_cancelled, 'poll', None), capped=capped)

            def check(capped=False):
                require(not stopped(capped), 'nlp_cancelled')

            def source_cancelled():
                # A source with a full form reads memory after the reply. Others keep their full run.
                if hasattr(current_cancelled, 'admit'):
                    allowance.counts.cheap_reads += 1
                    return current_cancelled()
                return allowance.run(current_cancelled, capped=False)

            def source_polled():
                self._running()
                return allowance.run(full_form(), current_cancelled.poll)

            def remembered():
                # The stop flags this process holds, with no full run: the source's own poll.
                self._running()
                cheap = getattr(current_cancelled, 'poll', None)
                if cheap is None:
                    return False
                allowance.counts.cheap_reads += 1
                return cheap()

            check.poll = lambda: check(True)
            check.memory = lambda: require(not remembered(), 'nlp_cancelled')
            source_cancelled.poll, source_cancelled.admit = source_polled, lambda: stopped(False)
            source_cancelled.memory = remembered

            def execute(request, cancelled):
                nonlocal session, prepared, scope_deadline, dispatch_deadline, current_cancelled, broken
                require_findings_execution()
                require(dispatch.acquire(blocking=False), 'nlp_channel_busy')
                try:
                    if not hasattr(cancelled, 'admit'):
                        # A source's full form authorizes at the writer's admission.
                        authorize()
                    require(not closed, 'nlp_execution_scope_closed')
                    require(not broken, 'nlp_execution_scope_broken')
                    from app.nlp import v2
                    v2.validate_request(profile, request.model_dump_json().encode())
                    offered = self.monotonic() + min(120_000, request.deadline_ms) / 1000
                    scope_deadline = offered if scope_deadline is None else min(scope_deadline, offered)
                    dispatch_deadline = scope_deadline
                    current_cancelled = cancelled
                    # A worker session starts only after a full run.
                    check(session is not None)
                    if session is None:
                        available = self.artifacts.reopen(profile, cancellation_check=check.poll)
                        session = stack.enter_context(self.engine.open(profile, available, check.poll, deadline=scope_deadline))
                        hello = adapter.HandshakeRequest(request_id=uuid4().hex, expected_engine=profile.components[0].engine)
                        adapter.validate_handshake(profile, hello, session.handshake(hello, deadline=dispatch_deadline))
                    component = profile.component(request.component_id)
                    if prepared is not None and prepared.component_id != component.component_id:
                        previous, prepared = prepared, None
                        self._unload(profile, previous, session, deadline=dispatch_deadline)
                    if prepared is None:
                        self._prepare_component(profile, component, session, check, dispatch_deadline)
                        prepared = component
                    check.poll()
                    remaining = int((dispatch_deadline - self.monotonic()) * 1000)
                    require(remaining >= 1, 'nlp_deadline')
                    dispatched = request.model_copy(update={'deadline_ms': min(request.deadline_ms, remaining)})
                    # A callback without a poll variant reaches the reply wait unchanged.
                    waited = source_cancelled if hasattr(cancelled, 'poll') else cancelled
                    raw = session.analyze(dispatched, waited, deadline=dispatch_deadline)
                    v2.validate_response(profile, dispatched, raw)
                    check.poll()
                    return raw
                except BaseException:
                    broken = True
                    raise
                finally:
                    current_cancelled = None
                    dispatch.release()

            execute.rechecks = allowance.counts
            refusal = None
            try:
                yield execute
            except NlpBoundaryError as error:
                if str(error) in ('nlp_cancelled', 'nlp_deadline'):
                    refusal = error
                raise
            finally:
                closed = True
                with dispatch:
                    current_cancelled = None
                    try:
                        if session is not None and prepared is not None:
                            self._unload(profile, prepared, session)
                    except NlpBoundaryError:
                        if refusal is None:
                            raise
                    finally:
                        if refusal is None:
                            stack.close()
                        else:
                            # The provider must see the refused call. A failed drain still raises.
                            stack.__exit__(type(refusal), refusal, refusal.__traceback__)

    @contextmanager
    def _retention(self, profile, *, ready):
        with self.gate:
            self._admit(profile)
            require(not ready or self.ready(profile), 'nlp_dependency_unavailable')
            require(any(p.identity_digest() == profile.identity_digest() and state == 'available'
                        for p, _, state in self.persistence.profiles()), 'nlp_profile_unavailable')
            operation = {'id': uuid4().hex, 'kind': 'pin', 'owner': self.owner,
                         'profile': profile.identity_digest(), 'state': 'running'}
            self.persistence.operation(operation)
            self.pins[operation['id']] = (operation, profile, True)
        try:
            yield
        finally:
            with self.gate:
                self.pins[operation['id']] = (operation, profile, False)
                self._release_pins()
                self.active.notify_all()
            if not self.stopping.is_set():
                self.collect()

    def _release_pins(self):
        for key, (operation, profile, active) in tuple(self.pins.items()):
            if not active and self.engine.drained(profile):
                operation['state'] = 'complete'
                self.persistence.operation(operation)
                self.pins.pop(key)

    def status(self, account=None):
        # A cached observation; read endpoints never refresh or hash model data.
        with self.gate:
            if self.blocked:
                return {'configured': self.approvals is not None and self.engine is not None,
                    'available_profiles': [], 'failure': 'nlp_dependency_unavailable',
                    'profiles': [], 'selected': None, 'acquisitions': [],
                    'resume_granularity': self.resume_granularity}
            known, prepared = {}, []
            for p, closure, state in self.cached_profiles:
                digest = p.identity_digest()
                if state == 'available':
                    stamp = inventory_stamp(self.artifacts.root, p, closure)
                    if stamp is None or digest in self.available and self.prepared_stamps.get(digest) != stamp:
                        state = 'absent'
                    elif digest in self.available:
                        prepared.append(digest)
                known[digest] = p, state
            entries = list(self.catalog.profiles) if self.catalog is not None else []
            summaries = []
            # At most 32 stored and 32 catalog entries; keep their full union.
            for digest in dict.fromkeys([e.profile_sha256 for e in entries] + list(known)):
                entry = next((e for e in entries if e.profile_sha256 == digest), None)
                profile, state = known.get(digest, (None, None))
                summaries.append({
                    'profile_id': entry.profile_id if entry else profile.profile_id,
                    'revision': entry.revision if entry else profile.revision,
                    'profile_sha256': digest, 'catalogued': entry is not None,
                    'installed': state == 'available', 'prepared': digest in prepared,
                    'withdrawn': digest in self.withdrawals,
                    'storage_state': state or 'absent',
                    'languages': sorted({c.language for c in profile.components}) if profile else None,
                    'tasks': sorted({b.task for b in profile.bindings}) if profile else None,
                    'resources': profile.resources.model_dump(mode='json') if profile else None})
            selected = None
            if account is not None:
                try:
                    row = self.findings.state(account)
                except ValueError:
                    pass
                else:
                    p = read_profile(row['profile_json'])
                    selected = {'profile_id': p.profile_id, 'revision': p.revision,
                        'profile_sha256': p.identity_digest(), 'mode': row['mode'],
                        'selection_epoch': row['selection_epoch'], 'admission_epoch': row['admission_epoch']}
            return {'configured': self.approvals is not None and self.engine is not None,
                    'available_profiles': sorted(prepared), 'failure': self.failure,
                    'profiles': summaries, 'selected': selected,
                    'acquisitions': [self._observation(op) for op in self.persistence.operations()
                                     if op['kind'] == 'acquire'],
                    'resume_granularity': self.resume_granularity}

    def _operation(self, operation_id):
        matches = [op for op in self.persistence.operations() if op['id'] == operation_id]
        require(len(matches) == 1, 'nlp_operation_unknown')
        return matches[0]

    def observation(self, operation_id):
        with self.gate:
            return self._observation(self._operation(operation_id))

    def _observation(self, op):
        sizes = op.get('data_member_sizes')
        total = op.get('plan_costs', {}).get('incremental_data_download_bytes')
        saved = None
        if total == 0:
            saved = 0
        elif sizes is not None and sum(sizes.values()) == total:
            # Prefixes count only up to the durable checkpoint. Verified files
            # have already discarded their prefix and count once at signed size.
            saved = sum(sizes[key] for key in op.get('verified', {}) if key in sizes)
            saved += sum(part['bytes'] for key, part in op.get('partials', {}).items()
                         if key in sizes and key not in op.get('verified', {}))
        return {'id': op['id'], 'kind': op['kind'], 'state': op['state'],
                'profile_sha256': op.get('profile'),
                'profile_id': op.get('entry', {}).get('profile_id'),
                'revision': op.get('entry', {}).get('revision'),
                'verified_files': len(op.get('verified', {})),
                'saved_bytes': saved, 'total_bytes': total,
                'transfer_issue': op.get('transfer_issue') if op['state'] == 'interrupted' else None,
                'retry_scheduled': op['id'] == self._scheduled_retry and op['state'] == 'interrupted',
                'in_flight': op.get('in_flight', False),
                'resume_granularity': self.resume_granularity}

    def plan(self, profile_id, revision):
        """Explicit metadata preflight; no data download or engine preparation."""
        with self.gate:
            entry = self._entry(profile_id, revision)
            require(self.distribution is not None and self.approvals is not None, 'nlp_unavailable')
        raw = self.distribution.read('profiles/' + entry.profile_sha256, min(MAX_ENVELOPE_BYTES, self.policy.download_bytes),
            check=self._running, deadline=self.monotonic() + ACQUISITION_SECONDS)
        profile = authenticate_profile(raw, trusted_nlp_keys=self.keys, expected_profile_sha256=entry.profile_sha256,
                                       resource_policy=self.policy).profile
        adapter.validate_compatibility(profile, entry.compatibility)
        require(self.approvals(profile) is True, 'nlp_release_unapproved')
        if self.preparation_admission is not None:
            self.preparation_admission.require(profile, self.policy)
        from app.nlp.profiles import artifact_closure_digest
        members = tuple(a for a in profile.artifacts if a.role in DATA_ROLES)
        closure = artifact_closure_digest(members)
        total = sum(a.size_bytes for a in members)
        receipt = len(canonical([a.model_dump(mode='json') for a in sorted(members,key=lambda a:a.artifact_id)]))
        try:
            self.artifacts.reopen(profile, cancellation_check=self._running)
            incremental = 0
        except FileNotFoundError:
            incremental = total
        temporary_bytes = 2 * incremental + receipt if incremental else 0
        required_free_bytes = self._download_space_needed(temporary_bytes)
        require(required_free_bytes <= MAX_SAFE_INTEGER, 'nlp_temporary_limit')
        with self.gate:
            require(self._entry(profile_id, revision) == entry, 'nlp_operation_stale')
            self._not_removing(closure)
            self.persistence.install(profile, closure, planned=True)
            self.cached_profiles = self.persistence.profiles()
            op = {'id': uuid4().hex, 'kind': 'plan', 'state': 'complete', 'profile': profile.identity_digest(),
                'entry': entry.model_dump(mode='json'), 'policy_sha256': hashlib.sha256(canonical(self.policy)).hexdigest(),
                'costs': {'declared_full_artifact_download_bytes': profile.resources.download_bytes,
                    'data_download_bytes': total, 'incremental_data_download_bytes': incremental,
                    'profile_metadata_bytes': len(raw), 'installed_bytes': profile.resources.installed_bytes,
                    'rollback_bytes': profile.resources.rollback_bytes,
                    'acquisition_temporary_bytes': temporary_bytes, 'required_free_space_bytes': required_free_bytes,
                    'transition_peak_memory_bytes': profile.resources.transition_peak_memory_bytes,
                    'inference_threads': profile.resources.inference_threads}}
            self.persistence.operation(op)
        return {'operation_id': op['id'], 'profile_sha256': op['profile'], **op['costs']}

    def acquire(self, profile_id, revision, *, plan_id):
        with self.gate:
            self._running()
            entry = self._entry(profile_id, revision)
            quote = self._operation(plan_id)
            require(quote['kind'] == 'plan' and quote['entry'] == entry.model_dump(mode='json')
                    and quote['policy_sha256'] == hashlib.sha256(canonical(self.policy)).hexdigest(), 'nlp_plan_stale')
            costs = quote['costs']
            if 'required_free_space_bytes' in costs:
                require(costs['required_free_space_bytes'] == self._download_space_needed(costs['acquisition_temporary_bytes']),
                        'nlp_plan_stale')
            require(self.approvals is not None and self.engine is not None and self.distribution is not None,
                    'nlp_unavailable')
            require(self.thread is None or not self.thread.is_alive(), 'nlp_acquisition_busy')
            op = {'id': uuid4().hex, 'kind': 'acquire', 'state': 'running', 'owner': self.owner,
                  'entry': entry.model_dump(mode='json'), 'profile': entry.profile_sha256,
                  'verified': {}, 'files': {}, 'storage': None, 'in_flight': True, 'plan_id': plan_id,
                  'plan_costs': copy.deepcopy(costs)}
            self.persistence.operation(op)
            self._launch(op)
            return op['id']

    def pause(self, operation_id, *, cancel=False):
        with self.gate:
            self._running()
            op = self._operation(operation_id)
            require(op['kind'] == 'acquire')
            if op['state'] in ('running', 'paused', 'interrupted'):
                op['state'] = 'cancelled' if cancel else 'paused'
                self.persistence.operation(op)
                if self._scheduled_retry == operation_id:
                    self._retry_wakeup.set()
                if cancel and not op.get('in_flight'):
                    directory = self.spool / op['id']
                    if directory.exists():
                        self._clean_spool(directory, op)
                    op.update(files={}, verified={}, partials={})
                    self.persistence.operation(op)

    def _storage_released(self, op):
        journal = op.get('storage')
        if not journal:
            return True
        require(list(self._directory_identity(self.artifacts.root)) == journal['root_id'], 'nlp_store_changed')
        lock = reject_path_aliases(self.artifacts.root / '.write.lock')
        stage = journal.get('stage')
        if lock.exists() or (stage and reject_path_aliases(self.artifacts.root / stage['name']).exists()):
            return False
        op['storage'] = None
        return True

    def resume(self, operation_id):
        with self.gate:
            self._running()
            require(self.thread is None or not self.thread.is_alive(), 'nlp_acquisition_busy')
            op = self._operation(operation_id)
            require(op['kind'] == 'acquire' and op['state'] in ('paused', 'interrupted'))
            entry = self._entry(op['entry']['profile_id'], op['entry']['revision'])
            require(entry.model_dump(mode='json') == op['entry'], 'nlp_operation_stale')
            require(self._storage_released(op), 'nlp_storage_recovery_required')
            op.update(state='running', owner=self.owner, in_flight=True)
            self.persistence.operation(op)
            self._launch(op)

    def _launch(self, operation):
        self._retry_wakeup.clear()
        self.thread = threading.Thread(target=self._download, args=(operation,), name='nlp-acquisition', daemon=False)
        self.thread.start()

    def _download(self, op):
        deadline = self.monotonic() + ACQUISITION_SECONDS
        operation_id = op['id']
        try:
            for delay in (*TRANSFER_RETRY_DELAYS, None):
                self._download_attempt(op, deadline)
                with self.gate:
                    op = self._operation(operation_id)
                    remaining = deadline - self.monotonic()
                    if (delay is None or self.stopping.is_set() or remaining <= 0
                            or op['state'] != 'interrupted' or op.get('transfer_issue') not in ('connection', 'disk_space')
                            or not self._storage_released(op)):
                        return
                    # Leave a final opportunity to continue within the original approval.
                    delay = min(delay, remaining, max(1, remaining // 2))
                    self._scheduled_retry = operation_id
                self._retry_wakeup.wait(delay)
                with self.gate:
                    self._scheduled_retry = None
                    op = self._operation(operation_id)
                    if self.stopping.is_set() or self._retry_wakeup.is_set() or self.monotonic() >= deadline or op['state'] != 'interrupted':
                        return
                    if not self._storage_released(op):
                        return
                    op['state'] = 'running'
                    self.persistence.operation(op)
                    if self.failure == 'nlp_acquisition_interrupted':
                        self.failure = None
        finally:
            with self.gate:
                self._scheduled_retry = None
                current = self._operation(operation_id)
                if current['state'] == 'cancelled':
                    directory = self.spool / operation_id
                    try:
                        if directory.exists():
                            self._clean_spool(directory, current)
                        current.update(files={}, verified={}, partials={})
                    except (ValueError, OSError):
                        current['state'] = 'cleanup_required'
                current['in_flight'] = False
                self.persistence.operation(current)

    def _download_attempt(self, op, deadline):
        digest = op['entry']['profile_sha256']
        directory = self.spool / op['id']

        def check():
            self._running()
            with self.gate:
                self._running()
                state, operations = self.persistence.acquisition_snapshot()
                matches = [current for current in operations if current['id'] == op['id']]
                require(len(matches) == 1 and matches[0]['kind'] == 'acquire'
                        and matches[0]['state'] == 'running', 'nlp_cancelled')
                state, _ = self._validate_authority(state, fresh=True)
                require(digest not in state['withdrawals'], 'nlp_profile_withdrawn')
            self._running()
            require(self.monotonic() < deadline, 'nlp_acquisition_deadline')
            return operations

        def save():
            with self.gate:
                current = self._operation(op['id'])
                # A pause/cancellation written by another caller is never overwritten.
                self.persistence.operation({**op, 'state': current['state']})

        try:
            check()
            profile = next(p for p, _, state in self.persistence.profiles()
                           if p.identity_digest() == digest and state in ('planned', 'available'))
            require((profile.profile_id, profile.revision) == (op['entry']['profile_id'], op['entry']['revision']))
            require(profile.identity_digest() == op['profile'] == digest, 'nlp_operation_stale')
            from app.nlp.release_catalog import ReleaseEntry
            adapter.validate_compatibility(profile, ReleaseEntry.model_validate_json(canonical(op['entry'])).compatibility)
            self._observe(profile, check, deadline=deadline, fresh=True)
            try:
                self.spool.mkdir(mode=0o700)
                created = True
            except FileExistsError:
                created = False
            apply_private_directory_security(self.spool, repair_permissions=created)
            if not directory.exists():
                directory.mkdir(mode=0o700)
                apply_private_directory_security(directory)
                op['directory_identity'] = list(self._directory_identity(directory))
                op['spool_identity'] = list(self._directory_identity(self.spool))
                save()
            self._check_spool(directory, op)
            with self.gate:
                self._admit(profile, fresh=True)
            members = [a for a in profile.artifacts if a.role in DATA_ROLES]
            require(set(op.get('partials', {})) <= {a.artifact_id for a in members}, 'nlp_spool_changed')
            from app.nlp.profiles import artifact_closure_digest
            with self.gate:
                op['closure'] = artifact_closure_digest(tuple(members))
                op['data_member_sizes'] = {a.artifact_id: a.size_bytes for a in members}
                self._not_removing(op['closure'])
                save()
            spool_bytes = sum(a.size_bytes for a in members)
            receipt_bytes = len(canonical([a.model_dump(mode='json') for a in sorted(members, key=lambda a:a.artifact_id)]))
            try:
                available = self.artifacts.reopen(profile, cancellation_check=check)
            except FileNotFoundError:
                available = None
            if available is None:
                staging_bytes = spool_bytes + receipt_bytes
                require(spool_bytes + staging_bytes <= profile.resources.temporary_bytes, 'nlp_temporary_limit')
                require(op['plan_costs']['incremental_data_download_bytes'] == spool_bytes, 'nlp_plan_stale')
                if not op['files']:
                    self._require_download_space(spool_bytes + staging_bytes)
                pending = []
                for asset in members:
                    name = hashlib.sha256(asset.artifact_id.encode()).hexdigest() + '.part'
                    path = directory / name
                    if asset.artifact_id in op['verified']:
                        check()
                        require(self._verified(path, asset, op['files'][name]), 'nlp_spool_changed')
                    else:
                        pending.append((asset, path))
                remaining_bytes = sum(asset.size_bytes for asset, _ in pending)
                for asset, path in pending:
                    check()
                    self._download_artifact(path, asset, op, check, deadline, save, staging_bytes, remaining_bytes)
                    remaining_bytes -= asset.size_bytes
                    op['verified'][asset.artifact_id] = path.name
                    op['partials'].pop(asset.artifact_id, None)
                    save()

                def ownership(event):
                    if event['event'] == 'lock':
                        op['storage'] = {k: event[k] for k in ('root_id', 'lock_id')}
                    elif event['event'] == 'stage':
                        op['storage']['stage'] = {'name': event['name'], 'identity': event['identity'], 'owned': {}}
                    elif event['event'] == 'member':
                        op['storage']['stage']['owned'][event['name']] = event['identity']
                    save()

                with ExitStack() as handles:
                    streams = [(a.artifact_id, handles.enter_context((directory / op['verified'][a.artifact_id]).open('rb'))) for a in members]
                    available = self.artifacts.stage(profile, streams, cancellation_check=check, ownership=ownership)
            check()
            self._prepare(profile, available, check, deadline=min(deadline, self.monotonic() + 120))
            with self.gate:
                self._admit(profile, fresh=True)
                check()
                self.persistence.install(profile, available.data_closure_sha256)
                self.cached_profiles = self.persistence.profiles()
                self.prepared_stamps[digest] = inventory_stamp(self.artifacts.root, profile, available.data_closure_sha256)
                self.available[digest] = available
                op['state'], op['storage'] = 'complete', None
                self.persistence.operation(op)
            self._clean_spool(directory, op)
        except Exception as error:
            with self.gate:
                current = self._operation(op['id'])
                op['state'] = current['state'] if current['state'] in ('paused', 'cancelled') else 'interrupted'
                op['transfer_issue'] = None
                if isinstance(error, (httpx.NetworkError, httpx.TimeoutException)):
                    op['transfer_issue'] = 'connection'
                elif (isinstance(error, DependencyRejected) and error.args == ('nlp_disk_reserve',)
                      or isinstance(error, ArtifactStoreError) and error.args == ('artifact_store_disk_reserve',)
                      or isinstance(error, OSError) and (error.errno == errno.ENOSPC or getattr(error, 'winerror', None) == 112)):
                    op['transfer_issue'] = 'disk_space'
                self.persistence.operation(op)
                self.failure = 'nlp_acquisition_interrupted'

    @contextmanager
    def _artifact_stream(self, asset, offset, check, deadline):
        check()
        stream = getattr(self.distribution, 'stream_artifact', None)
        if callable(stream):
            with stream('data/' + asset.sha256, offset=offset, size=asset.size_bytes,
                        check=self._running, deadline=deadline) as result:
                yield result
        else:
            with self.distribution.stream('data/' + asset.sha256, check=self._running, deadline=deadline) as blocks:
                yield 0, blocks
        check()

    def _download_space_needed(self, additional_bytes):
        return self.artifacts.limits.minimum_free_bytes + additional_bytes

    def _require_download_space(self, additional_bytes):
        require(shutil.disk_usage(self.spool).free >= self._download_space_needed(additional_bytes), 'nlp_disk_reserve')

    def _download_artifact(self, path, asset, op, check, deadline, save, staging_bytes, remaining_bytes):
        partials = op.setdefault('partials', {})
        partial = partials.get(asset.artifact_id)
        name = path.name
        if name in op['files'] and partial is None:
            require(list(private_file_identity(path, repair_permissions=False)) == op['files'][name], 'nlp_spool_changed')
            path.unlink()
        if partial is None:
            self._check_spool(path.parent, op, missing=name)
            with path.open('xb') as output:
                apply_private_file_security(path)
                output.flush()
                os.fsync(output.fileno())
            op['files'][name] = list(private_file_identity(path, repair_permissions=False))
            partial = {'bytes': 0, 'sha256': hashlib.sha256().hexdigest(),
                       'artifact_sha256': asset.sha256, 'size_bytes': asset.size_bytes}
            partials[asset.artifact_id] = partial
            sync_directory(path.parent)
            save()
        require(type(partial) is dict and set(partial) == {'bytes', 'sha256', 'artifact_sha256', 'size_bytes'}
                and type(partial['bytes']) is int and 0 <= partial['bytes'] <= asset.size_bytes
                and partial['artifact_sha256'] == asset.sha256 and partial['size_bytes'] == asset.size_bytes
                and type(partial['sha256']) is str and re.fullmatch(r'[a-f0-9]{64}', partial['sha256']),
                'nlp_spool_changed')
        require(list(private_file_identity(path, repair_permissions=False)) == op['files'][name], 'nlp_spool_changed')
        with path.open('r+b', buffering=0) as output:
            opened = os.fstat(output.fileno())
            def unchanged():
                current = path.stat()
                require((current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)
                        and os.fstat(output.fileno()).st_nlink == current.st_nlink == 1
                        and list(private_file_identity(path, repair_permissions=False)) == op['files'][name],
                        'nlp_spool_changed')
            unchanged()
            committed = partial['bytes']
            require(committed <= opened.st_size <= asset.size_bytes, 'nlp_spool_changed')
            count, sha = 0, hashlib.sha256()
            while count < committed:
                check()
                block = output.read(min(BLOCK_BYTES, committed - count))
                require(bool(block), 'nlp_spool_changed')
                count += len(block)
                sha.update(block)
            require(sha.hexdigest() == partial['sha256'], 'nlp_spool_changed')
            unchanged()
            # A process may have written beyond the last durable journal checkpoint.
            output.truncate(committed)
            # Reuse only the prefix just read back. The complete store copy still needs space.
            self._require_download_space(staging_bytes + remaining_bytes - committed)

            def checkpoint():
                nonlocal committed
                unchanged()
                output.flush()
                os.fsync(output.fileno())
                partial.update(bytes=count, sha256=sha.hexdigest())
                save()
                committed = count

            try:
                if count < asset.size_bytes:
                    with self._artifact_stream(asset, count, check, deadline) as (start, blocks):
                        require(start in (0, count), 'nlp_distribution_range')
                        if start != count:
                            count, sha = 0, hashlib.sha256()
                            checkpoint()
                            output.seek(0)
                            output.truncate(0)
                            self._require_download_space(staging_bytes + remaining_bytes)
                        for block in blocks:
                            operations = check()
                            require(type(block) is bytes and 0 < len(block) <= BLOCK_BYTES, 'nlp_distribution_block')
                            require(count + len(block) <= asset.size_bytes, 'nlp_artifact_size')
                            require(self._spool_used(operations) + len(block) + staging_bytes <= self.policy.temporary_bytes,
                                    'nlp_temporary_limit')
                            self._require_download_space(len(block))
                            require(output.write(block) == len(block), 'nlp_spool_write')
                            count += len(block)
                            sha.update(block)
                            if committed == 0 or count - committed >= PARTIAL_CHECKPOINT_BYTES:
                                checkpoint()
                require(count == asset.size_bytes, 'nlp_artifact_size')
                if sha.hexdigest() != asset.sha256:
                    count, sha = 0, hashlib.sha256()
                    checkpoint()
                    output.seek(0)
                    output.truncate(0)
                    output.flush()
                    os.fsync(output.fileno())
                    raise DependencyRejected('nlp_artifact_hash')
                checkpoint()
            finally:
                if count != committed:
                    checkpoint()

    @staticmethod
    def _verified(path, asset, identity):
        require(list(private_file_identity(path, repair_permissions=False)) == identity, 'nlp_spool_changed')
        with path.open('rb') as stream:
            sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        return path.stat().st_size == asset.size_bytes and sha == asset.sha256

    def _clean_spool(self, directory, op):
        # Cleanup may resume after some owned members were already removed.
        # Ordinary download/resume still requires the complete exact membership.
        names = self._check_spool(directory, op, cleanup=True)
        for name in names:
            (directory / name).unlink()
        directory.rmdir()
        sync_directory(self.spool)

    @staticmethod
    def _directory_identity(path):
        reject_path_aliases(path)
        value = path.stat()
        require(path.is_dir(), 'nlp_spool_directory')
        return value.st_dev, value.st_ino

    def _check_spool(self, directory, op, *, missing=None, cleanup=False):
        require(re.fullmatch(r'[a-f0-9]{32}', op['id']) and directory == self.spool / op['id'], 'nlp_spool_directory')
        require(list(self._directory_identity(self.spool)) == op['spool_identity']
                and list(self._directory_identity(directory)) == op['directory_identity'], 'nlp_spool_changed')
        names = set()
        for path in directory.iterdir():
            require(len(names) < 256 and re.fullmatch(r'[a-f0-9]{64}\.part', path.name), 'nlp_spool_foreign')
            names.add(path.name)
            require(path.name in op['files'] and path.stat().st_nlink == 1
                    and list(private_file_identity(path, repair_permissions=False)) == op['files'][path.name], 'nlp_spool_changed')
        expected = set(op['files']) - ({missing} if missing else set())
        require(names <= expected if cleanup else names == expected, 'nlp_spool_foreign')
        return names

    def _spool_used(self, operations=None):
        if operations is None:
            operations = self.persistence.operations()
        operations = {op['id']: op for op in operations if op['kind'] == 'acquire'}
        total, count = 0, 0
        for directory in self.spool.iterdir():
            count += 1
            require(count <= 32 and directory.name in operations, 'nlp_spool_foreign')
            self._check_spool(directory, operations[directory.name])
            total += sum(p.stat().st_size for p in directory.iterdir())
            require(total <= self.policy.temporary_bytes, 'nlp_temporary_limit')
        return total

    def _prepare(self, profile, available, check, *, deadline=None):
        self._require_preparation(profile)
        with self.gate:
            self._admit(profile)
        deadline = self.monotonic() + 120 if deadline is None else deadline
        request = adapter.HandshakeRequest(request_id=uuid4().hex, expected_engine=profile.components[0].engine)
        with self.engine.open(profile, available, getattr(check, 'poll', check), deadline=deadline) as session:
            adapter.validate_handshake(profile, request, session.handshake(request, deadline=deadline))
            for component in profile.components:
                self._prepare_component(profile, component, session, check, deadline)
                self._unload(profile, component, session, deadline=deadline)
        require(self.monotonic() < deadline, 'nlp_deadline')

    def _prepare_component(self, profile, component, session, check, deadline):
        getattr(check, 'poll', check)()
        self._require_preparation(profile)
        with self.gate:
            self._admit(profile)
        require(self.monotonic() < deadline, 'nlp_deadline')
        artifacts = tuple(a for a in profile.artifacts if a.artifact_id in component.artifact_ids or a.role in ('engine', 'runtime'))
        request = adapter.PrepareRequest(request_id=uuid4().hex, profile_sha256=profile.identity_digest(),
            component_id=component.component_id, component_sha256=component.identity_digest(), artifacts=artifacts,
            max_memory_bytes=profile.resources.transition_peak_memory_bytes, inference_threads=profile.resources.inference_threads)
        adapter.validate_prepare_request(profile, request.model_dump_json().encode(), resource_policy=self.policy)
        def polled():
            getattr(check, 'poll', check)()
            return False

        def admitted():
            check()
            return False

        # The writer admits the request after a full run. The wait and the reply read the poll.
        polled.admit = admitted
        if hasattr(check, 'memory'):
            def remembered():
                check.memory()
                return False
            # The queued wait and the read after the admission run no full check.
            polled.memory = remembered
        result = adapter.validate_preparation(request, session.prepare(request, deadline=deadline, cancelled=polled))
        require(result.outcome == 'ready', 'nlp_prepare_failed')

    def _unload(self, profile, component, session, *, deadline=None):
        request = adapter.UnloadRequest(request_id=uuid4().hex,
            profile_sha256=profile.identity_digest(), component_sha256=component.identity_digest())
        deadline = self.monotonic() + 5 if deadline is None else min(deadline, self.monotonic() + 5)
        result = adapter.validate_lifecycle(request, session.unload(request, deadline=deadline))
        require(result.outcome == 'completed' and result.health == 'unloaded', 'nlp_unload_failed')

    def reconcile(self):
        with self.gate:
            state, _ = self._authority()
            for digest in state['withdrawals']:
                self.findings.withdraw_profile(digest)
            # Restart never reuses a preparation observation or performs warmup automatically.
            for op in self.persistence.operations():
                if op['kind'] == 'select' and op['state'] == 'pending':
                    self._finish_selection(op)

    def prepare_installed(self, digest, *, cancellation_check=None):
        observed_cancel = False
        callback_error = None
        allowance = RecheckAllowance(self.monotonic)

        def checked(callback):
            nonlocal observed_cancel, callback_error
            self._running()
            if callback_error is not None:
                raise callback_error
            if observed_cancel:
                raise ValueError('nlp_cancelled')
            try:
                cancelled = callback is not None and callback()
            except Exception as error:
                callback_error = error
                raise
            if cancelled:
                observed_cancel = True
                raise ValueError('nlp_cancelled')

        def check():
            allowance.run(lambda: checked(cancellation_check), capped=False)

        # Each chunk reads the callback's poll between its full runs. A callback without one runs in full.
        cheap = getattr(cancellation_check, 'poll', None)
        check.poll = check if cheap is None else (
            lambda: allowance.run(lambda: checked(cancellation_check), lambda: checked(cheap)))
        if cheap is not None:
            check.memory = lambda: checked(cheap)
        try:
            check()
            profile = self._profile(digest)
            deadline = self.monotonic() + 120
            self._observe(profile, check.poll, deadline=deadline, fresh=False)
            with self._retention(profile, ready=False):
                check.poll()
                available = self.artifacts.reopen(profile, cancellation_check=check.poll)
                check()
                try:
                    self._prepare(profile, available, check, deadline=deadline)
                finally:
                    if callback_error is not None:
                        raise callback_error
                with self.gate:
                    check()
                    self._admit(profile)
                    require(self.monotonic() < deadline, 'nlp_deadline')
                    self.prepared_stamps[digest] = inventory_stamp(self.artifacts.root, profile, available.data_closure_sha256)
                    self.available[digest] = available
        except BaseException:
            with self.gate:
                self.available.pop(digest, None)
            raise

    def _profile(self, digest):
        rows = [p for p, _, state in self.persistence.profiles() if p.identity_digest() == digest and state == 'available']
        require(len(rows) == 1, 'nlp_profile_unavailable')
        return rows[0]

    def _source_token(self, account):
        require(self.source.account_exists(account), 'nlp_account_absent')
        return self.source.erasure_source_identity(account)

    def select(self, account, profile_id, revision, *, rollback=False):
        require(self.preparation_admission is None, 'nlp_preparation_only')
        with self.gate:
            require(self.execution_owner is None, 'nlp_authenticated_command_required')
            if rollback:
                previous = self.findings.state(account).get('previous_profile_json')
                require(previous is not None, 'nlp_rollback_unavailable')
                profile = read_profile(previous)
            else:
                profile = self._profile(self._entry(profile_id, revision).profile_sha256)
            self._admit(profile, fresh=True)
            require(self.ready(profile), 'nlp_dependency_unavailable')
            op = {'id': uuid4().hex, 'kind': 'select', 'state': 'pending', 'account': account,
                  'source_token': self._source_token(account), 'expected': self.findings.selection_token(account),
                  'profile': profile.identity_digest()}
            self.persistence.operation(op)
            self._finish_selection(op)
            return op['id']

    def _finish_selection(self, op):
        try:
            require(self.preparation_admission is None, 'nlp_preparation_only')
            require(self.execution_owner is None, 'nlp_authenticated_command_required')
            require(op['source_token'] == self._source_token(op['account']), 'nlp_selection_stale')
            profile = self._profile(op['profile'])
            self._admit(profile, fresh=True)
            require(self.ready(profile), 'nlp_dependency_unavailable')
            with self.source.dependency_selection_guard(op['account'], op['source_token']):
                if not self.findings.selection_completed(op['account'], op['id'], op['profile']):
                    self.findings.select(op['account'], profile, expected=op['expected'], preserve_previous=True, intent=op['id'])
            op['state'] = 'complete'
        except ValueError:
            # Never replay a stale delayed callback into a recreated account.
            op['state'] = 'refused'
        self.persistence.operation(op)

    def remove(self, account, profile_id=None, revision=None):
        with self.gate:
            require(profile_id is not None or self.execution_owner is None, 'nlp_authenticated_command_required')
            self._running()
            if profile_id is not None:
                matches = [p for p, _, _ in self.persistence.profiles() if (p.profile_id, p.revision) == (profile_id, revision)]
                require(len(matches) == 1, 'nlp_profile_unknown')
                targets = [matches[0].identity_digest()]
            else:
                state = self.findings.state(account)
                targets = [read_profile(state[k]).identity_digest()
                           for k in ('profile_json', 'previous_profile_json') if state[k]]
                self.findings.mode(account, 'removed')
            self.persistence.operation({'id': uuid4().hex, 'kind': 'gc', 'state': 'pending', 'profiles': targets})
        # Cancellation becomes visible before any wait for in-flight retention pins.
        return self.collect()

    def account_mode(self, account, mode):
        """Explicit processing controls, independent of acquisition pause."""
        require(mode in ('paused', 'enabled'))
        require(mode != 'enabled' or self.preparation_admission is None, 'nlp_preparation_only')
        with self.gate:
            self._running()
            token = self._source_token(account)
            require(self.execution_owner is None, 'nlp_authenticated_command_required')
            with self.source.dependency_selection_guard(account, token):
                row = self.findings.state(account)
                require(row['mode'] in ('paused', 'enabled'), 'nlp_account_unavailable')
                if mode == 'enabled':
                    profile = read_profile(row['profile_json'])
                    require(self.ready(profile), 'nlp_dependency_unavailable')
                self.findings.mode(account, mode)

    def _not_removing(self, closure):
        require(not any(op['kind'] == 'remove' and op['state'] == 'pending' and op['closure'] == closure
                        for op in self.persistence.operations()), 'nlp_closure_removing')

    def _removed(self, operation):
        for profile, closure, _ in self.persistence.profiles():
            if closure == operation['closure']:
                self.persistence.removed(profile.identity_digest())
        operation.update(state='complete', storage=None)
        self.persistence.operation(operation)
        self.cached_profiles = self.persistence.profiles()
        states = {p.identity_digest(): state for p, _, state in self.persistence.profiles()}
        for request in self.persistence.operations():
            if request['kind'] == 'gc' and request['state'] == 'pending' and all(states.get(d) == 'removed' for d in request['profiles']):
                request['state'] = 'complete'
                self.persistence.operation(request)

    def collect(self):
        with self.gate:
            referenced = set()
            for row in self.findings.selected_profiles():
                if row['mode'] != 'removed':
                    for key in ('profile_json', 'previous_profile_json'):
                        if row[key]:
                            referenced.add(read_profile(row[key]).identity_digest())
            for op in self.persistence.operations():
                if op['kind'] == 'pin' and op['state'] == 'running' and not self.owners.absent(op['owner']):
                    referenced.add(op['profile'])
            rows = self.persistence.profiles()
            closures = {closure for profile, closure, _ in rows if profile.identity_digest() in referenced}
            requested = {digest for op in self.persistence.operations() if op['kind'] == 'gc' and op['state'] == 'pending'
                         for digest in op['profiles']}
            for op in self.persistence.operations():
                if op['kind'] == 'acquire' and op.get('in_flight') and not self.owners.absent(op['owner']):
                    if op.get('closure'):
                        closures.add(op['closure'])
            candidates = []
            for profile, closure, state in rows:
                if state in ('planned', 'available') and profile.identity_digest() in requested and closure not in closures:
                    for key, value in list(self.available.items()):
                        if value.data_closure_sha256 == closure:
                            self.available.pop(key)
                    if closure not in {c for _, c in candidates}:
                        candidates.append((profile, closure))
                        operation = {'id': uuid4().hex, 'kind': 'remove', 'state': 'pending',
                                     'owner': self.owner, 'closure': closure, 'storage': None}
                        self.persistence.operation(operation)
                        self.persistence.removing(closure)
        for profile, closure in candidates:
            op = next(op for op in self.persistence.operations() if op['kind'] == 'remove'
                      and op['state'] == 'pending' and op['closure'] == closure)
            self._perform_remove(profile, op)
        return {'retained_closures': len(closures), 'removed_closures': len(candidates)}

    def _perform_remove(self, profile, op):
        def ownership(event):
            if event['event'] == 'lock':
                op['storage'] = {k: event[k] for k in ('root_id', 'lock_id')}
            elif event['event'] == 'remove':
                op['storage']['stage'] = {'name': event['name'], 'identity': event['identity'],
                                         'owned': event['owned'], 'removing': True}
            self.persistence.operation(op)

        target = reject_path_aliases(self.artifacts.root / op['closure'])
        if target.exists():
            self.artifacts.remove(profile, cancellation_check=self._running, ownership=ownership)
        with self.gate:
            self._removed(op)

    def close(self, timeout=5):
        deadline = self.monotonic() + max(0, timeout)
        self.stopping.set()
        self._retry_wakeup.set()
        engine_drained = self.engine is None or self.engine.close(max(0, deadline - self.monotonic()))
        if self.thread is not None:
            self.thread.join(timeout=max(0, deadline - self.monotonic()))
        with self.active:
            while any(active for _, _, active in self.pins.values()) and self.monotonic() < deadline:
                self.active.wait(min(.02, max(0, deadline - self.monotonic())))
            self._release_pins()
            return engine_drained and not self.pins and (self.thread is None or not self.thread.is_alive())


# No origin, keys, approval or engine provider is supplied by default construction.
_service = None


def dependency_service():
    return _service


def configure_dependency_service(service):
    global _service
    require(_service is None or service is None, 'nlp_service_already_configured')
    _service = service
