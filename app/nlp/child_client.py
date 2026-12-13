"""Single-flight calls over an explicitly owned private worker channel."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import queue
import threading
import time
from uuid import uuid4

from app.nlp import adapter, v2
from app.nlp.child_protocol import (BootstrapRequest, BootstrapResult, CloseRequest, CloseResult,
    TransportFailure, decode_envelope, encode_envelope, read_frame, validate_generation, write_frame)
from app.nlp.contracts import NlpBoundaryError
from app.nlp.profiles import canonical_bytes


ADMITTED_OPERATIONS = ('prepare', 'analyze', 'generate')


@dataclass
class _Pending:
    validate: object
    key: tuple = ()
    event: threading.Event = field(default_factory=threading.Event)
    body: bytes | None = None
    failed: bool = False
    # queued, admitting, written or dropped, changed only under the channel condition.
    state: str = 'queued'
    admitted: bool = True
    # The caller's deadline, set with the admission's verdict. The writer drops the item once it has passed.
    deadline: float = float('inf')


class ChildClient:
    """The channel owner must join its process tree before releasing its files."""

    def __init__(self, profile, owner, nonce, *, timeout=20, monotonic=time.monotonic, bind=True):
        self.profile, self.owner, self.monotonic = profile, owner, monotonic
        self._condition = threading.Condition()
        self._pending = {}
        self._writes = queue.Queue(maxsize=2)
        self._failed = False
        self._closing = False
        self._stopping = threading.Event()
        self._close_lock = threading.Lock()
        self._drained = False
        self.graceful = False
        self._reader = threading.Thread(target=self._read, name='nlp-reader', daemon=False)
        self._writer = threading.Thread(target=self._write, name='nlp-writer', daemon=False)
        self._reader.start()
        self._writer.start()
        if bind:
            self.bind(nonce, timeout=timeout)

    def bind(self, nonce, *, timeout=20):
        try:
            request = BootstrapRequest(channel_nonce=nonce, profile_json=canonical_bytes(self.profile).decode('ascii'),
                artifact_ids=tuple(a.artifact_id for a in self.profile.artifacts))

            def validate(body):
                result = v2._decode(BootstrapResult, body, 'bootstrap')
                if (result.channel_nonce != nonce or result.profile_sha256 != self.profile.identity_digest()
                        or result.outcome != 'bound'):
                    raise NlpBoundaryError('nlp_bootstrap_mismatch')

            self._rpc('bootstrap', request, validate, self.monotonic() + timeout)
        except BaseException:
            self._fail()
            self.close(timeout=5)
            raise

    @property
    def healthy(self):
        with self._condition:
            return not self._failed and not self._closing and not self._stopping.is_set()

    def request_stop(self):
        self._stopping.set()
        with self._condition:
            self._condition.notify_all()

    def _drop(self, pending):
        # The caller holds the condition. A dropped item never reaches the worker.
        if pending.state != 'written':
            pending.state = 'dropped'
            if self._pending.get(pending.key) is pending:
                self._pending.pop(pending.key)
            pending.event.set()
            self._condition.notify_all()

    def _fail(self):
        with self._condition:
            self._failed = True
            for pending in self._pending.values():
                pending.failed = True
                pending.event.set()
            self._condition.notify_all()

    def _read(self):
        try:
            while True:
                operation, body = decode_envelope(read_frame(self.owner.stdout))
                if operation == 'transport_failure':
                    v2._decode(TransportFailure, body, 'transport_failure')
                    raise NlpBoundaryError('nlp_transport_failure')
                # Typed validation below rejects coercions, duplicate and extra members.
                payload = json.loads(body)
                key = (operation, None if operation == 'bootstrap' else payload.get('request_id'))
                with self._condition:
                    pending = self._pending.get(key)
                    if pending is None or pending.event.is_set():
                        raise NlpBoundaryError('nlp_unsolicited_response')
                    pending.validate(body)
                    self._pending.pop(key)
                    pending.body = body
                    pending.event.set()
                    self._condition.notify_all()
        except EOFError:
            with self._condition:
                expected_eof = self._closing and not self._pending
            if not expected_eof:
                self._fail()
        except Exception:
            self._fail()

    def _write(self):
        try:
            while True:
                item = self._writes.get()
                if item is None:
                    return
                pending, operation, body = item
                with self._condition:
                    if pending.state == 'queued':
                        pending.state = 'admitting'
                        self._condition.notify_all()
                    # The caller runs the check without this lock and passes its verdict here.
                    while (pending.state == 'admitting' and not pending.admitted and not self._failed
                           and not self._closing and not self._stopping.is_set()):
                        self._condition.wait()
                    exempt = operation in ('cancel', 'close')
                    if (pending.state != 'admitting' or not pending.admitted or self._failed
                            or not exempt and (self._closing or self._stopping.is_set())
                            or self.monotonic() >= pending.deadline):
                        self._drop(pending)
                        continue
                    pending.state = 'written'
                write_frame(self.owner.stdin, body)
        except Exception:
            self._fail()

    def _submit(self, operation, request, validate, *, closing=False):
        body = encode_envelope(operation, request)
        key = (operation, None if operation == 'bootstrap' else request.request_id)
        with self._condition:
            if self._failed or (self._closing and not closing):
                raise NlpBoundaryError('nlp_channel_closed')
            active = {op for op, _ in self._pending}
            if self._pending and not (operation == 'cancel' and active in ({'analyze'}, {'prepare'}, {'generate'})):
                raise NlpBoundaryError('nlp_channel_busy')
            pending = _Pending(validate, key, admitted=operation not in ADMITTED_OPERATIONS)
            self._pending[key] = pending
            try:
                self._writes.put_nowait((pending, operation, body))
            except queue.Full:
                self._pending.pop(key)
                self._fail()
                raise NlpBoundaryError('nlp_channel_busy') from None
            return pending

    def _refusal(self, pending, deadline, stop=False):
        # The caller holds the condition.
        self._drop(pending)
        if stop:
            return NlpBoundaryError('nlp_cancelled')
        if pending.failed or self._failed:
            return NlpBoundaryError('nlp_transport_failure')
        return NlpBoundaryError('nlp_deadline' if self.monotonic() >= deadline else 'nlp_cancelled')

    def _admission(self, pending, admit, deadline, memory=None):
        """Give the writer a verdict once it holds the item. The checks run with no channel lock held."""
        if admit is not None:
            try:
                stop = False
                while not stop:
                    with self._condition:
                        if (pending.state == 'queued' and not self._failed and not self._stopping.is_set()
                                and self.monotonic() < deadline):
                            self._condition.wait(min(.02, max(0, deadline - self.monotonic())))
                        if (pending.state != 'queued' or self._failed or self._stopping.is_set()
                                or self.monotonic() >= deadline):
                            break
                    # Between its waits a queued item reads the callback's cheapest form. The full form waits for
                    # the writer.
                    stop = memory is not None and memory()
                with self._condition:
                    if (stop or pending.state != 'admitting' or self._failed or self._stopping.is_set()
                            or self.monotonic() >= deadline):
                        raise self._refusal(pending, deadline, stop=bool(stop))
                # The cheapest form, read again after the check, sees a stop that arrived while it ran.
                stop = (self._stopping.is_set() or admit()
                        or (memory is not None and memory is not admit and memory()))
            except BaseException:
                with self._condition:
                    self._drop(pending)
                raise
        with self._condition:
            if admit is not None and (stop or pending.state != 'admitting' or self._failed
                                      or self.monotonic() >= deadline):
                raise self._refusal(pending, deadline, stop=bool(stop))
            pending.admitted, pending.deadline = True, deadline
            self._condition.notify_all()
            # The reply wait starts once the writer has written or dropped the item.
            while pending.state in ('queued', 'admitting') and not self._failed and self.monotonic() < deadline:
                self._condition.wait(min(.02, max(0, deadline - self.monotonic())))
            if pending.state == 'dropped':
                raise self._refusal(pending, deadline)

    def _rpc(self, operation, request, validate, deadline, *, cancelled=None, closing=False):
        if self.monotonic() >= deadline:
            raise NlpBoundaryError('nlp_deadline')
        # A callback without a full form for the writer's admission is called before anything is submitted.
        if not closing and not hasattr(cancelled, 'admit') and (
                self._stopping.is_set() or (cancelled is not None and cancelled())):
            raise NlpBoundaryError('nlp_cancelled')
        pending = self._submit(operation, request, validate, closing=closing)
        # The wait uses the callback's poll. The writer's admission runs the callback's full form. The queued
        # wait and the read after the admission use its memory form, else its poll, else the callback itself.
        polled = getattr(cancelled, 'poll', cancelled)
        if not pending.admitted:
            self._admission(pending, getattr(cancelled, 'admit', cancelled), deadline,
                            getattr(cancelled, 'memory', polled))
        stop_reason = None
        settlement = deadline
        while not pending.event.wait(min(.02, max(0, settlement - self.monotonic()))):
            if stop_reason is None:
                try:
                    stop = not closing and (self._stopping.is_set() or (polled is not None and polled()))
                except Exception:
                    stop = True
                expired = self.monotonic() >= deadline
                if stop or expired:
                    stop_reason = 'nlp_deadline' if expired else 'nlp_cancelled'
                    with self._condition:
                        self._drop(pending)
                        written = pending.state == 'written'
                    if not written:
                        # Nothing reached the worker, so no cancel message follows.
                        break
                    settlement = self.monotonic() + 2
                    if operation == 'generate':
                        settlement = min(settlement, deadline)
                    if operation in ('prepare', 'analyze', 'generate'):
                        cancel = adapter.CancelRequest(request_id=uuid4().hex,
                            target_request_id=request.request_id, profile_sha256=request.profile_sha256,
                            component_sha256=request.component_sha256)
                        try:
                            ack = self._submit('cancel', cancel, lambda b: adapter.validate_lifecycle(cancel, b),
                                               closing=closing)
                            # The worker may finish the request before acknowledging cancel.
                            if not ack.event.wait(max(0, settlement - self.monotonic())):
                                self._fail()
                        except ValueError:
                            self._fail()
                    else:
                        self._fail()
            if self.monotonic() >= settlement:
                self._fail()
                break
        if stop_reason is not None:
            raise NlpBoundaryError(stop_reason)
        if pending.failed or pending.body is None:
            raise NlpBoundaryError('nlp_cancelled' if pending.state == 'dropped' and not pending.failed
                                   and not self._failed else 'nlp_transport_failure')
        if self.monotonic() >= deadline:
            raise NlpBoundaryError('nlp_deadline')
        if cancelled is not None:
            try:
                stop = self._stopping.is_set() or cancelled()
            except Exception:
                stop = True
            if stop:
                raise NlpBoundaryError('nlp_cancelled')
        return pending.body

    def handshake(self, request, *, deadline=None):
        return self._rpc('handshake', request,
            lambda b: adapter.validate_handshake(self.profile, request, b),
            deadline if deadline is not None else self.monotonic() + 20)

    def prepare(self, request, *, deadline=None, cancelled=None):
        return self._rpc('prepare', request, lambda b: adapter.validate_preparation(request, b),
            deadline if deadline is not None else self.monotonic() + 120, cancelled=cancelled)

    def analyze(self, request, cancelled, *, deadline=None):
        return self._rpc('analyze', request, lambda b: v2.validate_response(self.profile, request, b),
            deadline if deadline is not None else self.monotonic() + request.deadline_ms / 1000,
            cancelled=cancelled)

    def generate(self, request, *, deadline, cancelled):
        body = self._rpc('generate', request, lambda b: validate_generation(request, b), deadline,
                         cancelled=cancelled)
        return validate_generation(request, body)

    def unload(self, request, *, deadline=None):
        return self._rpc('unload', request, lambda b: adapter.validate_lifecycle(request, b),
            deadline if deadline is not None else self.monotonic() + 5)

    def _stop_writer(self, deadline):
        if not self._writer.is_alive():
            return True
        try:
            self._writes.put_nowait(None)
        except queue.Full:
            self._fail()
        if self._writer is not threading.current_thread():
            self._writer.join(max(0, deadline - self.monotonic()))
        return not self._writer.is_alive()

    def close(self, timeout=5):
        deadline = self.monotonic() + max(0, timeout)
        if not self._close_lock.acquire(timeout=max(0, deadline - self.monotonic())):
            return False
        try:
            if self._drained:
                return True
            self._stopping.set()
            with self._condition:
                first_close = not self._closing
                self._closing = True
                self._condition.notify_all()
                while self._pending and not self._failed and self.monotonic() < deadline:
                    self._condition.wait(min(.02, max(0, deadline - self.monotonic())))
            graceful = False
            if first_close and not self._failed and not self._pending and self.monotonic() < deadline:
                request = CloseRequest(request_id=uuid4().hex)
                try:
                    body = self._rpc('close', request,
                        lambda b: v2._decode(CloseResult, b, 'close'), deadline, closing=True)
                    result = v2._decode(CloseResult, body, 'close')
                    graceful = result.request_id == request.request_id and result.outcome == 'drained'
                except ValueError:
                    self._fail()
            if graceful:
                # The worker can acknowledge the frame before our final flush returns.
                graceful = self._stop_writer(deadline)
            remaining = max(0, deadline - self.monotonic())
            physical = self.owner.close(remaining) if graceful else self.owner.abort(remaining)
            if not graceful:
                self._stop_writer(deadline)
            if self._reader is not threading.current_thread():
                self._reader.join(max(0, deadline - self.monotonic()))
            self.graceful = graceful and physical and self.owner.graceful and not self._failed
            self._drained = physical and not self._reader.is_alive() and not self._writer.is_alive()
            return self._drained
        finally:
            self._close_lock.release()
