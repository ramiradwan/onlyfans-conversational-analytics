"""Row visibility and mutation collectors behind the versioned baseline command."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import time

from tools.analytics_qualification_fixture import question_plan


def policy(account):
    from app.security.runtime_policy import AuthContext, AuthorizationEpoch, RuntimePolicy
    return RuntimePolicy(AuthContext("synthetic-principal", account, "creator"), AuthorizationEpoch(1))


def observed_question(work, resources, target):
    from app.analytics.errors import AnalyticsError
    started = time.monotonic()
    try:
        result = resources.execute(policy(work.account), question_plan(work.manifest, "populated"))
        snapshot = result.question.snapshot
        if snapshot.source_revision != target["revision"] or snapshot.source_message_count != target["messages"]:
            raise ValueError("stale_answer_after_commit")
        return {"at": time.monotonic(), "seconds": time.monotonic() - started,
                "source_snapshot_digest": snapshot.source_snapshot_digest, "error": None, "current": True}
    except AnalyticsError as error:
        return {"at": time.monotonic(), "seconds": time.monotonic() - started,
                "error": error.code, "current": False}


async def phase(work, journal, resources, name, before, started, committed, *, case=None, **extra):
    target = work.counts()
    observations, outcomes = [], set()

    async def visible_result():
        deadline = time.monotonic() + work.manifest["limits"]["whole_worker_seconds"]
        while time.monotonic() < deadline:
            result = await asyncio.to_thread(observed_question, work, resources, target)
            observations.append(result)
            outcome = (result["error"], result["current"])
            if outcome not in outcomes and (len(outcomes) < 16 or result["current"]):
                journal.save("visibility-observation", dict(result, phase=name, case=case))
                outcomes.add(outcome)
            if result["current"]:
                return result["at"]
            await asyncio.sleep(work.manifest["measurement"]["visibility_poll_seconds"])
        return None

    # A successful query and a complete row read can finish in either order.
    observer = asyncio.create_task(visible_result()) if case or name in {
        "one_committed_message", "100_edits", "100_creator_deletions"} else None
    try:
        current = await asyncio.to_thread(work.wait_current)
        journal.save("rows-current", dict(current, phase=name))
        if observer is None:
            result = await asyncio.to_thread(observed_question, work, resources, target)
            observations.append(result)
            visible = result["at"] if result["current"] else None
        else:
            visible = await observer
    finally:
        if observer is not None and not observer.done():
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
    reference = current["source_snapshot_digest"]
    if visible is not None and observations[-1]["source_snapshot_digest"] != reference:
        raise ValueError("visible_snapshot_mismatch")
    if committed is not None:
        previous = work.reference
        if previous["source_revision"] >= current["source_revision"] or previous["source_snapshot_digest"] == reference:
            raise ValueError("stale_snapshot_after_commit")
        extra["stale_reference_rejected"] = True
    work.reference = current
    item = {"phase": name, "source_before": before, "source_after": target, "source_snapshot_digest": reference,
            "clocks": {"operation_started": started, "durable_canonical_commit": committed,
                "rows_current": current["at"], "first_valid_visible_result": visible,
                "operation_finished": time.monotonic()},
            "valid_current_result": visible is not None,
            "availability_observations": observations, "observation": observations[-1], **extra}
    if case:
        item["case"] = case
    journal.save("operation", item)
    work.profile_phase = None
    verified_at = time.monotonic()
    item.update(await asyncio.to_thread(work.verify))
    item["independent_verification_seconds"] = time.monotonic() - verified_at
    journal.save("phase", item)
    return item


async def direct(work, journal, resources, name):
    before, started = work.counts(), time.monotonic()
    journal.save("operation-started", {"phase": name, "source_before": before, "at": started})
    work.profile_phase = name
    if name == "cold":
        work.f.rows.start()
    return await phase(work, journal, resources, name, before, started, None)


async def scheduled(work, journal, resources, name, mutation, *, case=None):
    work.profile_phase = case or name
    before, started = work.counts(), time.monotonic()
    journal.save("operation-started", {"phase": name, "source_before": before, "at": started, "case": case})
    committed = await asyncio.to_thread(mutation)
    journal.save("canonical-commit", {"phase": name, "at": committed, "source_after": work.counts()})
    return await phase(work, journal, resources, name, before, started, committed, case=case)


async def historical(work, journal, resources):
    from tests.continuous_analytics_fixture import insert_message, advance
    before, started = work.counts(), time.monotonic()
    name = "10000_historical_interleaved_with_100_live"
    work.profile_phase = name
    journal.save("operation-started", {"phase": name, "source_before": before, "at": started})
    commits = []
    for batch in range(work.manifest["history"]["batches"]):
        def ingest():
            with work.f.repositories.database.transaction() as db:
                for offset in range(work.manifest["history"]["messages_per_batch"]):
                    number = batch * work.manifest["history"]["messages_per_batch"] + offset
                    insert_message(db, "chat-0", f"matrix-history-{number}",
                        work.clock - timedelta(days=30) + timedelta(seconds=number), number)
                insert_message(db, f"chat-{1 + batch}", f"matrix-interleaved-live-{batch}",
                    work.clock - timedelta(microseconds=100 - batch), batch)
                advance(db)
            return time.monotonic()
        committed = await asyncio.to_thread(ingest)
        revision = work.counts()["revision"]
        commits.append({"revision": revision, "at": committed})
        await asyncio.sleep(work.manifest["history"]["producer_pause_seconds"])
    return await phase(work, journal, resources, name, before, started, commits[0]["at"],
                       commits=commits, producer_finished=time.monotonic(),
                       historical_messages=len(commits) * work.manifest["history"]["messages_per_batch"],
                       live_messages=len(commits))


async def finish_runtime(work, resources, scheduler, report, journal, label):
    """Keep the fixture intact if any part of the application fails to join."""
    from app.analytics.runtime import AnalyticsRuntime, shutdown_analytics_runtime
    runtime = AnalyticsRuntime(work.f.source, work.f.rows, scheduler, resources)
    started = time.monotonic()
    report["scheduler_closed"] = False
    try:
        report["scheduler_closed"] = await shutdown_analytics_runtime(runtime, started + 10)
        if report["scheduler_closed"] and not scheduler.detached_worker_count:
            work.close()
    except BaseException:
        report["complete"] = False
        raise
    finally:
        report["shutdown_seconds"] = time.monotonic() - started
        report["detached_workers"] = scheduler.detached_worker_count
        if not report["scheduler_closed"] or report["detached_workers"] or report.get("backlog") != 0:
            report["complete"] = False
        journal.save(label, report)


async def matrix(work, journal):
    from app.analytics.query_runtime import QuestionResources
    from app.analytics.scheduling import InProcessProjectionScheduler
    resources = QuestionResources(work.f.source, work.f.rows)
    scheduler = InProcessProjectionScheduler(work.f.rows, worker_count=1)
    report = {"phases": [], "complete": False}
    try:
        resources.start()
        await scheduler.start()
        report["phases"].append(await direct(work, journal, resources, "cold"))
        report["phases"].append(await direct(work, journal, resources, "unchanged_read"))
        for name, mutation in (("one_committed_message", work.add), ("100_edits", work.edit),
                               ("100_creator_deletions", work.delete)):
            report["phases"].append(await scheduled(work, journal, resources, name, mutation))
        report["phases"].append(await historical(work, journal, resources))
        report["no_unpermitted_orphans"] = all(item["no_unpermitted_orphans"] for item in report["phases"])
        report["backlog"] = work.pending_rows()
        report["complete"] = True
    finally:
        await finish_runtime(work, resources, scheduler, report, journal, "matrix")
    return report
