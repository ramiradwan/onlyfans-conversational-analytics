"""Bounded child-owned startup observations; these never admit a listener."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from contextvars import ContextVar
import json
import os
import re
import stat
import threading
import time

HANDLE_ENV = "BRAIN_BOOTSTRAP_STATUS_HANDLE"
SCHEMA = "ofca-bootstrap-status/v1"
MAX_FRAME_BYTES = 512
MAX_FRAMES = 256
MAX_TOTAL_BYTES = 65536
HEARTBEAT_SECONDS = 5
MAINTENANCE_PROGRESS_SECONDS = 4
_REPORT_PROGRESS = ContextVar("report_maintenance_progress", default=True)
PHASES = ("starting", "checking", "checkpointing", "migrating", "validating",
          "ready-to-check-listener")


def _descriptor(value: str) -> int:
    if re.fullmatch(r"[1-9][0-9]{0,19}", value) is None:
        raise ValueError("bootstrap status requires an inherited pipe")
    handle = int(value)
    if os.name == "nt":
        import ctypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetFileType.argtypes = [ctypes.c_void_p]
        kernel.GetFileType.restype = ctypes.c_uint32
        if kernel.GetFileType(handle) != 3:
            raise ValueError("bootstrap status requires an inherited pipe")
        descriptor = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    else:
        descriptor = handle
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            raise ValueError("bootstrap status requires an inherited pipe")
    try:
        os.set_inheritable(descriptor, False)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def poll_without_progress(should_cancel):
    """Observe cancellation during a retry without renewing the silence deadline."""
    token = _REPORT_PROGRESS.set(False)
    try:
        return should_cancel()
    finally:
        _REPORT_PROGRESS.reset(token)


class BootstrapStatus:
    def __init__(self, descriptor: int | None, stopped):
        self.descriptor = descriptor
        self.stopped = stopped
        self.phase = None
        self.sequence = 0
        self.total_bytes = 0
        self.last_emitted = 0.0
        self.terminal = False
        self.shutdown_emitted = False
        self._lock = threading.Lock()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

    def emit(self, phase: str) -> None:
        with self._lock:
            self._emit(phase)
        if self.terminal:
            self._stop_heartbeats()

    def failure(self, line: bytes) -> None:
        """Pass a failure line on. It is no frame: it moves no phase and renews no deadline."""
        with self._lock:
            if self.descriptor is not None:
                # Without a reader nobody is left to tell, and the lifetime pipe ends the program.
                with suppress(OSError):
                    os.write(self.descriptor, line)

    def _emit(self, phase: str) -> None:
        if (phase not in PHASES or self.terminal or (self.phase is not None and
                PHASES.index(phase) < PHASES.index(self.phase))):
            raise ValueError("bootstrap status transition refused")
        self.phase = phase
        self.last_emitted = time.monotonic()
        self.terminal = phase == "ready-to-check-listener"
        if self.descriptor is None:
            return
        self.sequence += 1
        frame = (json.dumps({"schema": SCHEMA, "seq": self.sequence, "phase": phase, "reason": None},
                            separators=(",", ":")) + "\n").encode("utf-8")
        self.total_bytes += len(frame)
        if len(frame) > MAX_FRAME_BYTES or self.sequence > MAX_FRAMES or self.total_bytes > MAX_TOTAL_BYTES:
            self.stopped.set()
            return
        try:
            if os.write(self.descriptor, frame) != len(frame):
                self.stopped.set()
        except OSError:
            self.stopped.set()

    def cancelled(self) -> bool:
        if self.terminal or not _REPORT_PROGRESS.get():
            return self.stopped.is_set()
        with self._lock:
            interval = min(HEARTBEAT_SECONDS, MAINTENANCE_PROGRESS_SECONDS)
            if (not self.terminal and not self.stopped.is_set() and self.phase is not None
                    and time.monotonic() - self.last_emitted >= interval):
                self._emit(self.phase)
        return self.stopped.is_set()

    @contextmanager
    def heartbeats(self):
        """Keep the current phase observable through unpolled startup work."""
        def pulse():
            while True:
                with self._lock:
                    if self.terminal or self.stopped.is_set():
                        break
                    delay = max(0.0, self.last_emitted + HEARTBEAT_SECONDS - time.monotonic())
                if self._heartbeat_stop.wait(delay):
                    break
                if self.cancelled():
                    break

        self._heartbeat_thread = threading.Thread(target=pulse, name="bootstrap-heartbeat", daemon=True)
        try:
            self._heartbeat_thread.start()
            yield
        finally:
            self._stop_heartbeats()

    def _stop_heartbeats(self) -> None:
        self._heartbeat_stop.set()
        if self._heartbeat_thread is not None and self._heartbeat_thread.ident is not None:
            self._heartbeat_thread.join()

    def maintenance_phase(self, phase: str) -> None:
        self.emit("validating" if phase == "complete" else phase)

    def shutdown_complete(self, drained: bool) -> None:
        """One final observation after ready; it cannot grant startup admission."""
        if (self.phase != "ready-to-check-listener" or self.shutdown_emitted
                or type(drained) is not bool):
            raise ValueError("runtime shutdown observation refused")
        self.shutdown_emitted = True
        if self.descriptor is None:
            return
        frame = (json.dumps({"schema": "ofca-runtime-shutdown/v1",
            "after_seq": self.sequence, "drained": drained}, separators=(",", ":")) + "\n").encode("utf-8")
        if len(frame) > MAX_FRAME_BYTES:
            raise ValueError("runtime shutdown observation too large")
        try:
            if os.write(self.descriptor, frame) != len(frame):
                self.stopped.set()
        except OSError:
            # Ordinary Quit may already have closed the parent's reader.
            self.stopped.set()

    def close(self) -> None:
        self._stop_heartbeats()
        with self._lock:
            if self.descriptor is not None:
                os.close(self.descriptor)
                self.descriptor = None


@contextmanager
def bootstrap_status(stopped):
    value = os.environ.pop(HANDLE_ENV, None)
    status = BootstrapStatus(_descriptor(value) if value is not None else None, stopped)
    try:
        status.emit("starting")
        yield status
    finally:
        status.close()
