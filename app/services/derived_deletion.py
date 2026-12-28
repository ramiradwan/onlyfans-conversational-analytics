"""Join durable deletion components without a cross-database transaction."""

import asyncio
import json
import logging
import time
from contextlib import suppress
from typing import NamedTuple

from app.persistence.deletion_operations import ManagedDeletionOperation

LOGGER = logging.getLogger(__name__)


class CleanUp(NamedTuple):
    """How far the clean-up of an account's removals has come. Only the removal of everything has an operation."""

    finished: bool
    operation: ManagedDeletionOperation | None


class DerivedDeletionService:
    def __init__(
        self,
        operations,
        *,
        project_committed,
        reconcile_findings,
        maintain_reports=None,
        max_steps=16,
        budget_seconds=2.0,
        monotonic=time.monotonic
    ):
        self.operations = operations
        self.project_committed = project_committed
        self.reconcile_findings = reconcile_findings
        self.maintain_reports = maintain_reports
        self.max_steps, self.budget_seconds, self.monotonic = (
            max_steps,
            budget_seconds,
            monotonic,
        )

    def reconcile(self, account_id, *, startup_cancel=None):
        """Do the steps of one pass. Return whether this pass acknowledged the removals. Another one may have."""
        target = self.operations.target(account_id, pending_only=True)
        if target is None:
            return True
        revision, wide = target
        deadline = self.monotonic() + self.budget_seconds
        receipt = None

        def acknowledge_absence(value):
            return self.operations.acknowledge(
                account_id,
                revision,
                value["store_identity"],
                json.dumps(value, sort_keys=True, separators=(",", ":")),
            )

        startup_options = {} if startup_cancel is None else {'startup': True}
        for _ in range(self.max_steps):
            if (
                (startup_cancel is not None and startup_cancel())
                or self.monotonic() >= deadline
                or self.operations.target(account_id, pending_only=True) != target
            ):
                return False
            try:
                receipt = self.reconcile_findings(
                    account_id,
                    revision,
                    account_wide=wide,
                    deadline=deadline,
                    acknowledge_absence=acknowledge_absence,
                    **startup_options,
                )
            except ValueError as error:
                if str(error) in {"nlp_erasure_source_changed", "nlp_findings_deadline"}:
                    return False
                raise
            if receipt is not None:
                break
        if receipt is None:
            return False
        from app.analytics.opaque_refs import account_ref

        if (
            receipt.get("account_ref") != account_ref(account_id)
            or receipt.get("target_revision") != revision
        ):
            raise ValueError("deletion_receipt_target_invalid")
        if (
            type(receipt.get("account_revision")) is not int
            or receipt["account_revision"] < wide
        ):
            raise ValueError("deletion_receipt_scope_invalid")
        if self.maintain_reports is not None:
            # Best effort before the acknowledgement clears the fence. If the request fails or takes
            # too long, the periodic check finds the change.
            try:
                self.maintain_reports(account_id)
            except Exception:
                LOGGER.warning("derived_deletion_event status=report_maintenance_request_failed")
        return self.operations.acknowledge(
            account_id,
            revision,
            receipt["store_identity"],
            json.dumps(receipt, sort_keys=True, separators=(",", ":")),
        )

    async def finish(self, account_id, operation_id=None, *, startup_cancel=None, background=False) -> CleanUp:
        """Do one pass, and answer from the store, because a request and the erasure worker can clean up beside each other."""
        # Saves go on between the steps.
        write = self.operations.database.writer.run
        failed = False
        try:
            if background:
                await asyncio.wait_for(self.project_committed(account_id), self.budget_seconds)
            else:
                await self.project_committed(account_id)
        except Exception:
            failed = True
        try:
            from app.services.retention_maintenance import _owned

            await _owned(asyncio.to_thread(self.reconcile, account_id, startup_cancel=startup_cancel))
        except Exception:
            LOGGER.warning(
                "derived_deletion_event status=incomplete reason_code=findings_cleanup_failed"
            )
        finished = False
        with suppress(Exception):
            finished = not failed and await asyncio.to_thread(self.operations.target, account_id, pending_only=True) is None
        reason = "dependent_state_cleanup_failed" if failed else "derived_cleanup_pending"
        if not finished:
            LOGGER.info("derived_deletion_event status=unfinished reason_code=%s", reason)
        if operation_id is None:
            operation = await write(self.operations.outstanding, account_id)
            operation_id = operation.operation_id if operation else None
        if operation_id is None:
            return CleanUp(finished, None)
        if finished:
            return CleanUp(True, await write(self.operations.get, account_id, operation_id))
        return CleanUp(False, await write(self.operations.mark_incomplete, account_id, operation_id, reason))

    async def run_pending(self, *, startup_cancel=None) -> bool:
        """Do one pass for the accounts that have waited longest. Return whether it finished them all."""
        limit = 4 if startup_cancel is None else -1
        accounts = await asyncio.to_thread(self.operations.pending_accounts, limit=limit)
        finished = True
        for account_id in accounts:
            if startup_cancel is not None and startup_cancel():
                return False
            finished &= (await self.finish(account_id, startup_cancel=startup_cancel, background=True)).finished
        return finished
