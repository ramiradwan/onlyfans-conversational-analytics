"""Measure synthetic local analytics work without claiming laptop qualification."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def measurement_checks_passed(report: dict) -> bool:
    """Source diagnostics need successful questions and cleanup, not just completion."""
    expected = ["cold", "unchanged_read", "one_new_message"]
    query = report.get("query", {})
    return (report.get("complete") is True and report.get("cleanup_complete") is True
            and report.get("clean_rebuild_equal") is True and not report.get("error_type")
            and [phase.get("phase") for phase in report.get("phases", [])] == expected
            and type(query.get("samples")) is int and query["samples"] > 0
            and query.get("failures") == {} and query.get("warmup_failures") == {})


def peak_memory_bytes():
    if sys.platform != 'win32':
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    import ctypes
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
            'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
            'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
    values = Counters()
    values.cb = ctypes.sizeof(values)
    kernel, psapi = ctypes.WinDLL('kernel32'), ctypes.WinDLL('psapi')
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(values), values.cb):
        raise OSError('process_memory_measurement_failed')
    return values.PeakWorkingSetSize


def process_io_counters():
    """Return native Windows process transfer counters, not database-only I/O."""

    if os.name != 'nt':
        return None
    import ctypes
    class Counters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in
            ('ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
             'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters)]
    kernel.GetProcessIoCounters.restype = ctypes.c_int
    value = Counters()
    if not kernel.GetProcessIoCounters(kernel.GetCurrentProcess(), ctypes.byref(value)):
        return None
    return {name: int(getattr(value, name)) for name, _ in value._fields_}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--messages', type=int, default=1000)
    parser.add_argument('--query-samples', type=int, default=100)
    args = parser.parse_args()
    if not 100 <= args.messages <= 100_000 or not 1 <= args.query_samples <= 100:
        parser.error('Use 100 to 100000 messages and 1 to 100 query samples.')
    args.output.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(ROOT))
    import tests.conftest  # Isolated test keys and paths; no customer stores are opened.
    from app.analytics.query_runtime import QuestionResources
    from app.analytics.errors import AnalyticsError
    from tools import analytics_qualification as q
    from tools.analytics_qualification_fixture import Workload, question_plan
    from tools.analytics_qualification_workloads import policy
    manifest = q.source_manifest(q.read_json(ROOT / "docs/analytics/acceptance-manifest.json"), {"created": q.stamp()})
    work = Workload(args.output / "data", manifest, args.messages)
    report = {'schema': 'analytics-continuous.v3', 'synthetic': True, 'complete': False,
        'cleanup_complete': False, 'measurement_checks_passed': False, 'checkout_base_revision': subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'working_tree': subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True),
        'platform': platform.platform(), 'python': sys.version, 'processor': platform.processor(),
        'logical_cpus': os.cpu_count(), 'messages': args.messages, 'conversations': 101,
        'layout': 'half_in_one_conversation_remainder_across_100', 'evaluation_clock': work.clock.isoformat(),
        'phases': [], 'laptop_qualified': False,
        'measurement': 'commit_to_complete_row_read',
        'reference_representation': 'canonical_export_rows_and_summary',
        'unmeasured': ['installer_size', 'disk_type', 'power_mode', 'constrained_laptop_profiles']}
    output = args.output/'report.json'
    def save():
        output.write_text(json.dumps(report, indent=2)+'\n', encoding='utf-8')
    save()
    try:
        def phase(name):
            before_io = process_io_counters()
            started = time.monotonic()
            if name == 'cold':
                work.f.rows.start()
            if name == 'one_new_message':
                committed = work.add()
                report['ingest_seconds'] = committed - started
                started = committed
            current = work.wait_current()
            after_io = process_io_counters()
            item = {'phase': name, 'total_seconds': current['at'] - started,
                    'source_revision': current['source_revision'],
                    'source_snapshot_digest': current['source_snapshot_digest'],
                    'process_peak_bytes': peak_memory_bytes()}
            item['process_io_delta'] = ({key: after_io[key] - before_io[key] for key in before_io}
                if before_io is not None and after_io is not None else None)
            report['phases'].append(item)
            save()
            print(json.dumps(item), flush=True)
            return current

        cold = phase('cold')
        if cold['source_snapshot_digest'] != phase('unchanged_read')['source_snapshot_digest']:
            raise ValueError('unchanged_snapshot_moved')
        updated = phase('one_new_message')
        if updated['source_snapshot_digest'] == cold['source_snapshot_digest']:
            raise ValueError('added_message_missing')
        report['row_read_peak_bytes'] = peak_memory_bytes()
        principal = policy(work.account)
        resources = QuestionResources(work.f.source, work.f.rows)
        plan = question_plan(manifest, "populated")
        elapsed, failures, undetermined = [], Counter(), []
        warmup_failures = Counter()
        try:
            for index in range(args.query_samples+5):
                started = time.perf_counter()
                error = None
                try:
                    result = resources.execute(principal, plan)
                    if result.question.snapshot.source_snapshot_digest != updated["source_snapshot_digest"]:
                        raise ValueError("stale_question")
                except AnalyticsError as exception:
                    error = exception.code
                if index < 5 and error is not None:
                    warmup_failures[error] += 1
                if index >= 5:
                    elapsed.append(time.perf_counter()-started)
                    if error is not None:
                        failures[error] += 1
                    else:
                        undetermined.append(result.page.undetermined_conversation_count)
        finally:
            resources.close()
        ordered = sorted(elapsed)
        report['query'] = {'samples': len(elapsed), 'failures': dict(failures),
            'warmup_failures': dict(warmup_failures),
            'p95_seconds_including_failures': ordered[math.ceil(0.95*len(ordered))-1],
            'max_seconds': max(elapsed), 'undetermined_counts': sorted(set(undetermined)),
            'production_message_types_qualified': False}
        save()
        report['verification'] = work.verify()
        report['clean_rebuild_equal'] = True
        report['process_peak_bytes'] = peak_memory_bytes()
        report['complete'] = True
        save()
        print(json.dumps(report['query']), flush=True)
    except Exception as error:
        report['error_type'] = type(error).__name__
        save()
        raise
    finally:
        try:
            work.close()
        except BaseException as error:
            report['error_type'] = type(error).__name__
            report['cleanup_complete'] = False
            report['measurement_checks_passed'] = False
            save()
            raise
        report['cleanup_complete'] = True
        report['measurement_checks_passed'] = measurement_checks_passed(report)
        save()
    return 0 if report['measurement_checks_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
