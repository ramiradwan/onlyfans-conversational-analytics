"""Optional thread-local attribution; instrumented runs never qualify latency."""
from functools import wraps
from pathlib import Path
from threading import get_ident
import sys
import time

from tools import analytics_qualification as q

# Coarse call boundaries avoid retaining source values or tracing every record.
FUNCTIONS = frozenset({
    'step', '_register_analyzer', '_add_accounts', '_next', '_analyze', '_write', '_follow', '_applying',
    '_compare_chat', '_expire', '_retry', '_fill', '_check', 'read_messages', 'read_rows',
})


class ThreadFunctionProfile:
    def __init__(self, root):
        self.root, self.thread = root, get_ident()
        self.active, self.stats = {}, {}

    def observe(self, frame, event, argument):
        if get_ident() != self.thread:
            raise RuntimeError('attribution_thread_changed')
        if event not in ('call', 'return'):
            return
        code = frame.f_code
        if code.co_name not in FUNCTIONS and code is not self.root:
            return
        key = (code.co_filename, code.co_firstlineno, code.co_name)
        identity = id(frame)
        if event == 'call':
            self.active[identity] = (key, time.monotonic())
        else:
            entry = self.active.pop(identity, None)
            if entry is not None:
                previous = self.stats.get(key, (0, 0.0))
                self.stats[key] = (previous[0] + 1,
                    previous[1] + time.monotonic() - entry[1])

    def functions(self):
        return sorted(({'file': file, 'line': line, 'function': name,
            'calls': calls, 'cumulative_seconds': seconds}
            for (file, line, name), (calls, seconds) in self.stats.items()),
            key=lambda row: row['cumulative_seconds'], reverse=True)


def install(work, output: Path):
    work.profile_phase = None
    original = work.f.rows._work
    sequence = 0

    @wraps(original)
    def measured(*args, **kwargs):
        nonlocal sequence
        if sys.getprofile() is not None:
            raise RuntimeError('attribution_profiler_already_active')
        profiles = {}

        def observe(frame, event, argument):
            phase = work.profile_phase
            if phase is None:
                return
            if phase not in profiles:
                profiles[phase] = ThreadFunctionProfile(original.__code__)
            profiles[phase].observe(frame, event, argument)

        sys.setprofile(observe)
        try:
            return original(*args, **kwargs)
        finally:
            sys.setprofile(None)
            for phase, profile in profiles.items():
                sequence += 1
                q.write_once(output / 'profiles' / f'{sequence:04}-follow.json', {
                    'schema': 'analytics-attribution.v3', 'qualifies_latency': False,
                    'phase': phase, 'method': 'follow', 'thread_id': profile.thread,
                    'observed': q.stamp(), 'functions': profile.functions()})

    work.f.rows._work = measured
