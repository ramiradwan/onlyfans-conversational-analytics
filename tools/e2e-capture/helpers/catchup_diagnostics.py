"""Prints the grants, check endings and gap triggers observed at the ledger.

A trigger is a call: it can move an open gap's boundary, and its transaction can still roll back.
A check that ends because its lease expired prints no line.
"""

from functools import wraps
import json
import sys


SOURCES = {
    "restart": "program_restarted",
    "epoch_changed": "authorization_changed",
    "apply_evidence": "canary_mismatch",
}
ENDINGS = {"check.completed": "completed", "check.abandoned": "abandoned"}


def _causes(caller, row):
    """Name each cause that holds in the ledger method that noticed the lost observation."""
    # The method may do its work in a nested function.
    method, local = caller.f_code.co_qualname.split(".")[1], caller.f_locals
    if method == "_tick":
        if not local["live"] and not row["loss_recorded"]:
            return ["heartbeat_lost"]
        holds = {"not_observing": not row["reported_observing"], "report_expired": not local["report_fresh"]}
    elif method == "report":
        value = local["value"]
        holds = {"worker_replaced": row["last_worker_instance_id"] not in (None, value["worker_instance_id"]),
                 "capture_dropped": sum(value["drops_since_last"].values()) > 0}
    else:
        return [SOURCES.get(method, "other")]
    return [name for name, held in holds.items() if held]


def _iso(value):
    return value if isinstance(value, str) else value.isoformat()


def install_catchup_diagnostics(ledger, *, emit=print):
    checks = {}

    def number(check_id):
        return None if check_id is None else checks.setdefault(str(check_id), len(checks) + 1)

    def observe(read):
        # An observation that fails cannot change what the ledger does.
        try:
            event = read()
            if event is not None:
                emit("e2e-catchup: " + json.dumps(event, separators=(",", ":")))
        except Exception:
            pass

    trigger, begin, apply_evidence = ledger._trigger, ledger.begin, ledger.apply_evidence

    @wraps(trigger)
    def _trigger(self, c, r, boundary):
        result = trigger(self, c, r, boundary)

        def read():
            # The ledger method called this wrapper, which called the guard, which called this function.
            caller = sys._getframe(3)
            # A read evaluates the same transitions without storing them.
            if caller.f_locals.get("persist", True):
                return {"event": "gap", "at": _iso(caller.f_locals["now"]), "causes": _causes(caller, r),
                        "since": boundary, "epoch": r["gap_epoch"], "check": number(r["active_check_id"])}
        observe(read)
        return result

    @wraps(begin)
    def _begin(self, account, value, *, now, **options):
        result = begin(self, account, value, now=now, **options)

        def read():
            if result["result"] == "granted" and not result["resume"]:
                return {"event": "granted", "at": _iso(now), "kind": result["kind"], "epoch": result["gap_epoch"],
                        "check": number(result["check_id"]), "blind": result["blind"]}
        observe(read)
        return result

    @wraps(apply_evidence)
    def _apply_evidence(self, c, account, evidence, now, **options):
        result = apply_evidence(self, c, account, evidence, now, **options)

        def read():
            if evidence["type"] in ENDINGS and not options.get("snapshot"):
                row = self._existing(c, account)
                return {"event": ENDINGS[evidence["type"]], "at": _iso(now), "epoch": row["gap_epoch"],
                        "check": number(evidence["generation_id"]), "gapOpen": bool(row["gap_open"])}
        observe(read)
        return result

    ledger._trigger, ledger.begin, ledger.apply_evidence = _trigger, _begin, _apply_evidence
