"""What the program tells about a failure, and what it never tells."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
from unittest.mock import Mock

import jsonschema
import pytest

from app.core import failure_report

pytestmark = [pytest.mark.ci_tier("fast")]
SHARED = Path(__file__).resolve().parents[1] / "shared/bootstrap-status"
SCHEMA = json.loads((SHARED / "failure.schema.json").read_text(encoding="utf-8"))
HERS = ("Jane Example", "jane@example.com", "u4815162342", "chat-90210", "See you at eight, love",
        r"C:\Users\jane\AppData\Local\app\canonical.sqlite3", "sk-0123456789abcdef")


class SpeakingError(RuntimeError):
    """An error whose text, arguments and notes hold everything that a report must leave out."""

    def __init__(self):
        super().__init__(*HERS)
        self.filename = HERS[5]
        self.add_note(" ".join(HERS))


def raised(error: Exception) -> Exception:
    try:
        raise error
    except Exception as caught:
        return caught


@pytest.fixture
def told():
    lines: list[bytes] = []
    with failure_report.connected(lines.append, Mock()):
        yield lines


def reports(lines) -> list[dict]:
    return [json.loads(line) for line in lines]


def test_a_report_follows_the_shared_contract():
    jsonschema.validate(json.loads((SHARED / "failure.ndjson").read_text(encoding="utf-8")), SCHEMA)


def test_a_report_holds_nothing_of_an_error_but_its_class_and_place(told, caplog):
    error = raised(SpeakingError())
    error.__cause__ = raised(ValueError(*HERS))
    with caplog.at_level(logging.DEBUG):
        failure_report.report("messages", "messages_unavailable", error)
        failure_report.end("messages", "messages_unreadable", error, needs=5)
    for line in told:
        assert line.endswith(b"\n") and len(line) <= 512 and line.startswith(b'{"schema":"ofca-failure/v1",')
        jsonschema.validate(json.loads(line), SCHEMA)
    written = b"".join(told).decode() + caplog.text + "".join(str(record.__dict__) for record in caplog.records)
    for value in HERS:
        assert value not in written and json.dumps(value)[1:-1] not in written
    first, last = reports(told)
    assert (first["error"], first["module"], first["ends"]) == ("SpeakingError", __name__, False)
    assert (last["code"], last["ends"], last["needs"]) == ("messages_unreadable", True, 5)


def test_a_name_that_is_no_plain_name_is_left_out(told):
    strange = type("Jane Example " * 9, (RuntimeError,), {})
    failure_report.report("messages", "messages_unavailable", raised(strange()))
    assert reports(told)[0]["error"] == "unknown"


def test_repeats_are_counted_under_one_reference(told, caplog):
    def fail():
        raise OSError("disk")

    for _ in range(9):
        try:
            fail()
        except OSError as error:
            failure_report.report("analytics", "analytics_unavailable", error)
    assert [report["count"] for report in reports(told)] == [1, 2, 4, 8]
    [reference] = {report["ref"] for report in reports(told)}
    assert caplog.text.count(f"ref={reference}") == 4
    failure_report.report("inbox", "inbox_unavailable", raised(OSError("disk")))
    assert reports(told)[-1]["count"] == 1 and reports(told)[-1]["ref"] != reference


def test_only_so_many_different_failures_are_told_and_the_end_always_is(told):
    for number in range(failure_report.MAX_KINDS + 5):
        failure_report.report("analytics", "analytics_unavailable", raised(type(f"E{number}", (RuntimeError,), {})()))
    assert len(told) == failure_report.MAX_KINDS
    failure_report.end("inbox", "inbox_damaged", raised(RuntimeError()))
    assert reports(told)[-1]["code"] == "inbox_damaged" and reports(told)[-1]["ends"]


def test_the_program_ends_once_for_its_first_reason():
    lines, stop = [], Mock()
    with failure_report.connected(lines.append, stop):
        assert not failure_report.ending()
        for code in ("inbox_damaged", "program_failed"):
            failure_report.end("inbox", code, raised(RuntimeError()))
        assert failure_report.ending()
    stop.assert_called_once_with()
    assert [(report["code"], report["ends"]) for report in reports(lines)] == [
        ("inbox_damaged", True), ("program_failed", False)]


def test_the_open_messages_are_told_in_the_shared_words(told):
    failure_report.opened()
    assert told == [(SHARED / "opened.ndjson").read_bytes()]


def test_a_program_that_nobody_starts_again_goes_on():
    """A server without the window has nothing that would start it again."""
    failure_report.end("inbox", "inbox_damaged", raised(RuntimeError()))
    failure_report.opened()
    assert not failure_report.ending()


def test_the_record_goes_with_everything_that_is_saved(tmp_path):
    folder = tmp_path / "diagnostics"
    folder.mkdir()
    for name in ("failures.log", "failures.1.log", "sign-in-timing.log"):
        (folder / name).write_text("entry")
    failure_report.remove_record()
    assert len(list(folder.iterdir())) == 3
    with failure_report.connected(Mock(), Mock()):
        failure_report.recorded_in(tmp_path)
        for _ in range(2):
            failure_report.remove_record()
            assert [file.name for file in folder.iterdir()] == ["sign-in-timing.log"]


def test_reports_of_many_threads_stay_whole():
    lines, start = [], threading.Barrier(8)

    def tell():
        start.wait()
        for _ in range(64):
            failure_report.report("analytics", "analytics_unavailable", raised(OSError()))

    with failure_report.connected(lines.append, Mock()):
        threads = [threading.Thread(target=tell) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert sorted(report["count"] for report in reports(lines)) == [2 ** power for power in range(10)]
