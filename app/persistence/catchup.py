"""Durable observation gaps and leased evidence checks."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from app.persistence.database import CHECKS_REMOVED
from app.persistence.deletion_scope import retention_utc_us, was_deleted
from app.persistence.retention import account_kept_days, due_until


@dataclass
class CatchupPolicy:
    catchup_enabled: bool = True
    catchup_canary_interval_minutes: int = 60
    catchup_daily_page_cap: int = 1000
    catchup_grant_min_interval_minutes: int = 10
    catchup_lease_seconds: int = 300
    catchup_grant_page_chunk: int = 200
    catchup_skew_margin_minutes: int = 15
    capture_report_max_age_seconds: int = 90
    agent_lease_timeout_seconds: int = 60


class CatchupEvidenceError(ValueError):
    pass


PAUSED = {
    "paused": "user_paused", "consent_needed": "consent_needed",
    "capture_off": "capture_off", "account_mismatch": "account_changed",
    "storage_locked": "applying_settings", "no_onlyfans_tab": "no_onlyfans_tab",
    "tab_frozen": "onlyfans_sleeping", "tab_discarded": "onlyfans_sleeping",
}
# The row of an account that has none yet, as far as its state is read from it.
UNSEEN = dict(
    gap_open=1, gap_epoch=1, uncertain_since=None, last_closed_at=None, observing_since=None, last_report_at=None,
    active_check_id=None, observing=0, reported_observing=0, session_present=0, last_heartbeat_at=None, disconnected_at=None,
)
COUNTERS = ("canary_list", "catchup_list", "catchup_messages", "history_list",
            "history_messages", "identity", "retries", "expired", "rejected")


def instant(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def earlier(left, right):
    if left is None:
        return right
    if right is None:
        return left
    return min((left, right), key=instant)


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class CatchupLedger:
    def __init__(self, database, policy=None, *, reconcile=None):
        self.reconcile = reconcile
        self.database = database
        self.policy = policy or CatchupPolicy()

    @staticmethod
    def _reading(c, account):
        return c.execute(
            """SELECT g.generation_id,g.as_of,g.closed_at,g.total,g.complete,g.refused
               FROM reading_progress g JOIN account_coverage_heads h
                 ON g.creator_account_id=h.creator_account_id AND g.generation_id=h.active_generation_id
               JOIN history_settings s ON s.creator_account_id=h.creator_account_id
                  AND s.consent_revision=g.authorization_revision
               WHERE h.creator_account_id=? AND g.inventory_ended_at IS NOT NULL AND g.closed_at IS NOT NULL
                 AND s.authorized_platform_creator_id IS NOT NULL AND s.desired_state IN ('running','paused')""",
            (account,),
        ).fetchone()

    @staticmethod
    def _proven_until(reading, r):
        if reading is None:
            return None
        return max((reading["as_of"], r.get("confirmed_through") or reading["as_of"]), key=instant)

    @staticmethod
    def reading_changed(c, account, now):
        """A grant and its proof belong to a single reading, including across restart."""
        c.execute("""UPDATE message_checks SET state='abandoned',reason='reading_changed'
                     WHERE creator_account_id=? AND state IN ('active','suspended')""", (account,))
        c.execute("""UPDATE message_catchup SET active_check_id=NULL,confirmed_through=NULL,
                     gap_open=1,gap_epoch=gap_epoch+1,uncertain_since=?,pending_uncertain_since=NULL,
                     last_closed_at=NULL,blind_catchup_done=0 WHERE creator_account_id=?""", (now, account))

    @staticmethod
    def _existing(c, account):
        row = c.execute("SELECT * FROM message_catchup WHERE creator_account_id=?", (account,)).fetchone()
        return None if row is None else dict(row)

    def _load(self, c, account):
        r = self._existing(c, account)
        if r is None:
            c.execute("INSERT INTO message_catchup(creator_account_id) VALUES (?)", (account,))
            r = self._existing(c, account)
        return self._seed(c, r)

    def _seed(self, c, r):
        if r["last_closed_at"] is None and (reading := self._reading(c, r["creator_account_id"])) is not None:
            r["last_closed_at"] = reading["closed_at"]
            r["uncertain_since"] = earlier(r["uncertain_since"], reading["as_of"])
        return r

    def _stable_row(self, c, account, now):
        """A snapshot can answer only when no durable transition is needed."""
        original = self._existing(c, account)
        if original is None:
            return None
        r = self._seed(c, original.copy())
        self._tick(c, r, now, persist=False)
        return r if r == original else None

    @staticmethod
    def _save(c, r):
        columns = [name for name in r if name != "creator_account_id"]
        c.execute("UPDATE message_catchup SET " + ",".join(f"{name}=?" for name in columns)
                  + " WHERE creator_account_id=?",
                  (*[r[name] for name in columns], r["creator_account_id"]))

    @staticmethod
    def _active(c, r):
        if r["active_check_id"] is None:
            return None
        row = c.execute("SELECT * FROM message_checks WHERE check_id=? AND creator_account_id=? AND state IN ('active','suspended')",
                        (r["active_check_id"], r["creator_account_id"])).fetchone()
        return None if row is None else dict(row)

    def _trigger(self, c, r, boundary):
        check = self._active(c, r)
        if not r["gap_open"]:
            r.update(gap_open=1, gap_epoch=r["gap_epoch"] + 1, uncertain_since=boundary)
        elif check is not None:
            if check["epoch"] == r["gap_epoch"]:
                r["gap_epoch"] += 1
            r["pending_uncertain_since"] = earlier(r["pending_uncertain_since"], boundary)
        else:
            r["uncertain_since"] = earlier(r["uncertain_since"], boundary)

    def _live(self, r, now):
        last = r["last_heartbeat_at"] if r["session_present"] else r["disconnected_at"]
        return last is not None and (now - instant(last)).total_seconds() <= self.policy.agent_lease_timeout_seconds

    def _tick(self, c, r, now, *, persist=True):
        """Update the row. Gap diagnostics distinguish reads from durable transitions via persist."""
        live = self._live(r, now)
        if not live and r["last_heartbeat_at"] is not None and not r["loss_recorded"]:
            self._trigger(c, r, r["last_heartbeat_at"])
            r["loss_recorded"] = 1
        report_fresh = r["last_report_at"] is not None and (now - instant(r["last_report_at"])).total_seconds() <= self.policy.capture_report_max_age_seconds
        observing = bool(live and r["reported_observing"] and report_fresh)
        if r["observing"] and not observing:
            if not r["reported_observing"] or not report_fresh:
                self._trigger(c, r, r["last_observing_report_at"])
            r["observing_since"] = None
        if observing and not r["observing"]:
            r["observing_since"] = now.isoformat()
            r["blind_catchup_done"] = 0
        r["observing"] = int(observing)

    def admit(self, account, *, installation, stream, supported, now):
        with self.database.transaction() as c:
            if self.reconcile:
                self.reconcile(c, account, now.isoformat())
            r = self._load(c, account)
            self._tick(c, r, now)
            r.update(session_present=1, disconnected_at=None, last_heartbeat_at=now.isoformat(),
                     agent_installation_id=installation, agent_stream_id=stream, supported=int(supported), loss_recorded=0)
            self._tick(c, r, now)
            self._save(c, r)

    def heartbeat(self, account, *, now):
        with self.database.transaction() as c:
            r = self._load(c, account)
            self._tick(c, r, now)
            r.update(last_heartbeat_at=now.isoformat(), session_present=1, disconnected_at=None, loss_recorded=0)
            self._tick(c, r, now)
            self._save(c, r)

    def disconnect(self, account, *, now):
        with self.database.transaction() as c:
            r = self._load(c, account)
            if r["session_present"]:
                r.update(session_present=0, disconnected_at=now.isoformat())
            self._save(c, r)

    def record_refused(self, account, *, now):
        """Later messages wait behind a refused record. The last check doesn't cover them."""
        with self.database.transaction() as c:
            r = self._load(c, account)
            self._tick(c, r, now)
            r["incomplete"] = 1
            self._save(c, r)

    def epoch_changed(self, account, *, now, connection=None):
        def apply(c):
            r = self._load(c, account)
            self._trigger(c, r, now.isoformat())
            self._save(c, r)
        if connection is not None:
            apply(connection)
        else:
            with self.database.transaction() as c:
                apply(c)

    def restart(self, *, now):
        with self.database.transaction() as c:
            for account, in c.execute("SELECT creator_account_id FROM message_catchup").fetchall():
                r = self._load(c, account)
                self._trigger(c, r, r["last_report_at"] or r["uncertain_since"] or now.isoformat())
                r.update(session_present=0, disconnected_at=None, observing=0, observing_since=None, reported_observing=0, loss_recorded=1)
                self._save(c, r)

    def expire(self, *, now):
        accounts = "SELECT creator_account_id FROM message_catchup"

        def read(c):
            return all(self._stable_row(c, account, now) is not None
                       for account, in c.execute(accounts).fetchall()) or None

        def write(c):
            for account, in c.execute(accounts).fetchall():
                r = self._load(c, account)
                self._tick(c, r, now)
                self._save(c, r)
            return True

        self.database.read_or_transaction(read, write)

    def report(self, account, value, *, now):
        with self.database.transaction() as c:
            r = self._load(c, account)
            previous = c.execute("SELECT report_seq FROM capture_report_receipts WHERE creator_account_id=? AND worker_instance_id=?",
                                 (account, value["worker_instance_id"])).fetchone()
            if previous is not None and previous[0] >= value["report_seq"]:
                return {"acknowledged_seq": value["report_seq"]}
            self._tick(c, r, now)
            if r["last_worker_instance_id"] is not None and r["last_worker_instance_id"] != value["worker_instance_id"]:
                self._trigger(c, r, r["last_report_at"] or now.isoformat())
            if sum(value["drops_since_last"].values()) > 0:
                self._trigger(c, r, r["last_report_at"] or now.isoformat())
            r.update(last_worker_instance_id=value["worker_instance_id"], last_report_at=now.isoformat(),
                     reported_observing=int(value["observing"]), report_reason=value["reason"])
            self._tick(c, r, now)
            if r["observing"]:
                r["last_observing_report_at"] = now.isoformat()
            counts = {**value["requests_since_last"], **value["drops_since_last"]}
            day = str(value["utc_day"])
            if day > now.date().isoformat():
                raise ValueError("capture report day is in the future")
            first = c.execute("INSERT OR IGNORE INTO capture_daily_counters(creator_account_id,utc_day) VALUES (?,?)",
                              (account, day)).rowcount
            if first and day == now.date().isoformat():
                # Only today's pages count against the cap, and every earlier report was about another day.
                # So a repeated one can't count against today, even without its receipt.
                c.execute("DELETE FROM capture_daily_counters WHERE creator_account_id=? AND utc_day<?", (account, day))
                c.execute("DELETE FROM capture_report_receipts WHERE creator_account_id=?", (account,))
            automatic = sum(counts[name] for name in ("canary_list", "catchup_list", "catchup_messages"))
            c.execute("UPDATE capture_daily_counters SET " + ",".join(f"{name}={name}+?" for name in COUNTERS)
                      + ",automatic_pages=MAX(automatic_pages+?,?) WHERE creator_account_id=? AND utc_day=?",
                      (*[counts[name] for name in COUNTERS], automatic, value["automatic_pages_today"], account, day))
            c.execute("INSERT INTO capture_report_receipts VALUES (?,?,?) ON CONFLICT(creator_account_id,worker_instance_id) DO UPDATE SET report_seq=excluded.report_seq",
                      (account, value["worker_instance_id"], value["report_seq"]))
            self._save(c, r)
        return {"acknowledged_seq": value["report_seq"]}

    def _remaining(self, c, account, now):
        row = c.execute("SELECT automatic_pages FROM capture_daily_counters WHERE creator_account_id=? AND utc_day=?",
                        (account, now.date().isoformat())).fetchone()
        return max(0, self.policy.catchup_daily_page_cap - (0 if row is None else row[0]))

    @staticmethod
    def _configuration(c, account):
        row = c.execute("SELECT * FROM history_settings WHERE creator_account_id=?", (account,)).fetchone()
        return {} if row is None else dict(row)

    def _paused(self, c, r, now, *, config=None):
        if config is None:
            config = self._configuration(c, r["creator_account_id"])
        desired = config.get("desired_state")
        if desired == "paused":
            return "user_paused"
        if desired in {None, "not_started", "revoked"}:
            return "history_off"
        if not self._live(r, now):
            return "extension_offline"
        if not r["supported"] or not self.policy.catchup_enabled:
            return "extension_outdated"
        if (config.get("effective_state") != "running"
            or config.get("required_config_revision") != config.get("effective_config_revision")
            or config.get("settings_revision") != config.get("effective_settings_revision")):
            return "applying_settings"
        if (r["last_report_at"] is not None
            and (now - instant(r["last_report_at"])).total_seconds() <= self.policy.capture_report_max_age_seconds
            and r["report_reason"] in PAUSED):
            return PAUSED[r["report_reason"]]
        return None

    def begin(self, account, value, *, now, required_config_revision=None):
        def read(c):
            r = self._stable_row(c, account, now)
            if r is not None:
                return self._begin(c, r, account, value, now, required_config_revision, read_only=True)
            return None

        def write(c):
            r = self._load(c, account)
            self._tick(c, r, now)
            return self._begin(c, r, account, value, now, required_config_revision)

        return self.database.read_or_transaction(read, write)

    def _begin(self, c, r, account, value, now, required_config_revision, *, read_only=False):
        def done(result):
            if not read_only:
                self._save(c, r)
            return result
        def deferred(reason, seconds=60):
            return done(dict(result="deferred", retry_after_seconds=max(1, seconds), reason=reason))
        if not self.policy.catchup_enabled or not r["supported"]:
            return done({"result": "not_needed"})
        config = self._configuration(c, account)
        required_revision = required_config_revision or config.get("effective_config_revision")
        if (self._paused(c, r, now, config=config) is not None or r["last_report_at"] is None
            or value["worker_instance_id"] != r["last_worker_instance_id"]
            or value["config_revision"] != required_revision):
            return deferred("not_runnable")
        reading = self._reading(c, account)
        if reading is None or value.get("coverage_generation_id") not in (None, reading["generation_id"]):
            return deferred("history_incomplete")
        active = self._active(c, r)
        renewal = active is not None and (value["active_check_id"] == active["check_id"] or value["request_id"] == active["request_id"])
        if active is not None and not renewal:
            if value["active_check_id"] is not None or now < instant(active["lease_expires_at"]):
                return deferred("check_active")
            if read_only:
                return None
            c.execute("UPDATE message_checks SET state='abandoned',reason='lease_expired' WHERE check_id=?", (active["check_id"],))
            r.update(active_check_id=None, incomplete=1)
        remaining = self._remaining(c, account, now)
        if remaining == 0:
            if renewal:
                if read_only:
                    return None
                c.execute("UPDATE message_checks SET state='suspended',suspended_day=? WHERE check_id=?", (now.date().isoformat(), active["check_id"]))
            tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc)
            return deferred("daily_cap", int((tomorrow - now).total_seconds()))
        if renewal:
            if read_only:
                return None
            active["lease_expires_at"] = (now + timedelta(seconds=self.policy.catchup_lease_seconds)).isoformat()
            c.execute("UPDATE message_checks SET state='active',suspended_day=NULL,lease_expires_at=?,agent_installation_id=?,agent_stream_id=? WHERE check_id=?",
                      (active["lease_expires_at"], r["agent_installation_id"], r["agent_stream_id"], active["check_id"]))
        else:
            if r["gap_open"]:
                if not r["observing"] and r["blind_catchup_done"]:
                    return done({"result": "not_needed"})
                # A replacement worker can report before the page starts observing.
                # A blind inventory cannot close this gap and would spend the next grant.
                if (not r["observing"] and r["last_grant_at"] and r["last_observing_report_at"]
                        and (now - instant(r["last_observing_report_at"])).total_seconds()
                        <= self.policy.capture_report_max_age_seconds):
                    return deferred("not_runnable", 1)
                if r["last_grant_at"] is not None:
                    wait = self.policy.catchup_grant_min_interval_minutes * 60 - (now - instant(r["last_grant_at"])).total_seconds()
                    if wait > 0:
                        return deferred("grant_interval", int(wait + 0.999))
                kind = "catch_up"
            else:
                if not r["observing"] or (r["next_canary_at"] is not None and now < instant(r["next_canary_at"])):
                    return done({"result": "not_needed"})
                # Legacy peers cannot certify omitted chats. Keep their hourly canary.
                daily = value.get("include_owed_chats") and now - instant(r["last_closed_at"]) >= timedelta(days=1)
                kind = "catch_up" if daily else "canary"
            if read_only:
                return None
            active = dict(check_id=str(uuid4()), creator_account_id=account, kind=kind, epoch=r["gap_epoch"],
                          coverage_generation_id=reading["generation_id"] if value.get("include_owed_chats") else None,
                          complete_at_grant=reading["complete"] if value.get("include_owed_chats") else None,
                          uncertain_since=self._proven_until(reading, r), granted_at=now.isoformat(), blind=int(not r["observing"]),
                          lease_expires_at=(now + timedelta(seconds=self.policy.catchup_lease_seconds)).isoformat(),
                          state="active", request_id=value["request_id"], agent_installation_id=r["agent_installation_id"], agent_stream_id=r["agent_stream_id"])
            # Only the active check is ever read, so the finished ones end here. Their chats go with them.
            c.execute("""DELETE FROM message_checks WHERE check_id IN (SELECT check_id FROM message_checks
                         WHERE creator_account_id=? AND state IN ('completed','abandoned') LIMIT ?)""",
                      (account, CHECKS_REMOVED))
            c.execute("INSERT INTO message_checks(" + ",".join(active) + ") VALUES (" + ",".join("?" for _ in active) + ")", tuple(active.values()))
            r.update(active_check_id=active["check_id"], last_grant_at=now.isoformat())
        grant = dict(result="granted", check_id=active["check_id"], kind=active["kind"], gap_epoch=active["epoch"],
                     uncertain_since=active["uncertain_since"], granted_at=active["granted_at"], blind=bool(active["blind"]),
                     page_budget=min(remaining, self.policy.catchup_grant_page_chunk), lease_expires_at=active["lease_expires_at"], resume=renewal)
        if value.get("include_owed_chats"):
            grant["owed_chats"] = [dict(chat) for chat in c.execute(
                """SELECT m.conversation_id,a.platform_user_id FROM coverage_members m
                   JOIN account_chats a ON m.creator_account_id=a.creator_account_id AND m.conversation_id=a.chat_id
                   WHERE m.creator_account_id=? AND m.generation_id=? AND a.is_deleted=0 AND a.lifecycle_origin='ordinary'
                     AND (m.history_started_at IS NULL OR m.head_reconciled_through IS NULL)
                     AND m.unread_reason IS NOT 'gone'
                   ORDER BY m.unread_reason IS NOT NULL,m.conversation_id LIMIT 100""",
                (account, reading["generation_id"]),
            )]
        return done(grant)

    def state(self, account, *, now=None):
        """Return the state at `now`. The transitions that are due by then are left for the writers to store."""
        now = now or datetime.now(timezone.utc)

        def read(c):
            r = self._seed(c, self._existing(c, account) or {**UNSEEN, "creator_account_id": account})
            self._tick(c, r, now, persist=False)
            return self._state(c, r, self._active(c, r), account, now)

        return self.database.read_or_transaction(read)

    def _state(self, c, r, active, account, now):
        paused = self._paused(c, r, now)
        reading = self._reading(c, account)
        refused = reading["refused"] if reading else 0
        status, reason = "current", None
        if paused is not None:
            status, reason = "paused", paused
        elif reading is None:
            status, reason = "never_checked", None
        elif (r["gap_open"] and active is not None and active["state"] == "active"
              and now < instant(active["lease_expires_at"])):
            status, reason = "checking", active["kind"]
        elif r["gap_open"] or not r["observing"]:
            status = "behind"
            reason = ("daily_cap" if self._remaining(c, account, now) == 0 else
                      "not_observing" if not r["observing"] else
                      "check_incomplete" if r["incomplete"] else "awaiting_check")
        elif r["incomplete"] or reading["total"] > reading["complete"] + refused:
            status, reason = "behind", "check_incomplete"
        elif refused:
            reason = "chats_unreadable"
        return dict(status=status, reason=reason, gap_epoch=r["gap_epoch"], uncertain_since=r["uncertain_since"],
                    proven_until=self._proven_until(reading, r), unreadable_chats=refused,
                    check_id=r["active_check_id"], last_closed_at=r["last_closed_at"],
                    observing_since=r["observing_since"], evaluated_at=now.isoformat())

    def supported(self, account):
        with self.database.read() as c:
            r = c.execute("SELECT supported FROM message_catchup WHERE creator_account_id=?", (account,)).fetchone()
            return bool(r is not None and r[0])

    def counters(self, *, now=None):
        now = now or datetime.now(timezone.utc)
        names = ("automatic_pages", *COUNTERS)
        with self.database.read() as c:
            row = c.execute("SELECT " + ",".join(f"COALESCE(SUM({name}),0)" for name in names)
                            + " FROM capture_daily_counters WHERE utc_day=?", (now.date().isoformat(),)).fetchone()
            return dict(zip(names, row))

    @staticmethod
    def attribute_insert(c, account, check_id, sent_at):
        if check_id is None:
            return
        check = c.execute("""SELECT k.granted_at FROM message_checks k
            JOIN message_catchup g ON g.creator_account_id=k.creator_account_id AND g.active_check_id=k.check_id
            WHERE k.creator_account_id=? AND k.check_id=? AND k.state IN ('active','suspended')""", (account, str(check_id))).fetchone()
        if check is not None and instant(sent_at) <= instant(check[0]) - timedelta(seconds=120):
            c.execute("UPDATE message_checks SET inserted_old=inserted_old+1 WHERE check_id=?", (str(check_id),))

    @staticmethod
    def _named_heads_stored(c, account, check_id, now):
        """A page boundary cannot prove a named message the store never saw."""
        missing = c.execute(
            """WITH heads AS (
                   SELECT chat_id,json_extract(evidence_json,'$.target_head.message_id') AS target,
                          json_extract(evidence_json,'$.target_head.sent_at') AS sent
                     FROM message_check_chats WHERE check_id=?
               )
               SELECT chat_id,target,sent FROM heads h WHERE target IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM account_messages m WHERE m.creator_account_id=?
                     AND m.message_id=h.target AND m.chat_id=h.chat_id AND m.is_deleted=0)
                 AND NOT EXISTS (SELECT 1 FROM entity_tombstones t WHERE t.creator_account_id=?
                     AND t.entity_kind='message' AND t.entity_id=h.target AND t.chat_id=h.chat_id)
                 AND NOT EXISTS (SELECT 1 FROM entity_tombstones t WHERE t.creator_account_id=?
                     AND t.entity_kind='chat' AND t.entity_id=h.chat_id)""",
            (check_id, account, account, account),
        )
        expired = due_until(account_kept_days(c, account), instant(now))
        return all((sent is not None and retention_utc_us(sent) <= expired)
                   or was_deleted(c, account, chat, at=sent, message=target)
                   for chat, target, sent in missing)

    def apply_evidence(self, c, account, evidence, now, *, key=None, checkpoint=0, snapshot=False):
        if snapshot:
            return False
        r = self._load(c, account)
        self._tick(c, r, instant(now))
        check = self._active(c, r)
        if (check is None or check["check_id"] != str(evidence["generation_id"])
            or key is None or (check["agent_installation_id"], check["agent_stream_id"]) != key.sql()[1:]):
            raise CatchupEvidenceError("check evidence does not belong to the active source")
        kind = evidence["type"]
        if evidence.get("final_source_seq", 0) > checkpoint:
            raise CatchupEvidenceError("check evidence precedes its committed source fence")
        if kind == "check.chat_reconciled":
            prior = c.execute("SELECT evidence_json FROM message_check_chats WHERE check_id=? AND chat_id=?", (check["check_id"], evidence["chat_id"])).fetchone()
            if prior is not None and prior[0] != packed(evidence):
                raise CatchupEvidenceError("reconciled chat evidence conflicts")
            c.execute("INSERT OR IGNORE INTO message_check_chats VALUES (?,?,?)", (check["check_id"], evidence["chat_id"], packed(evidence)))
        elif kind == "check.inventory_closed":
            if check["inventory_json"] is not None and check["inventory_json"] != packed(evidence):
                raise CatchupEvidenceError("check inventory evidence conflicts")
            c.execute("UPDATE message_checks SET inventory_json=? WHERE check_id=?", (packed(evidence), check["check_id"]))
        elif kind == "check.abandoned":
            c.execute("UPDATE message_checks SET state='abandoned',reason=? WHERE check_id=?", (evidence["reason"], check["check_id"]))
            r.update(active_check_id=None, incomplete=1,
                     next_canary_at=(instant(now) + timedelta(minutes=self.policy.catchup_canary_interval_minutes)).isoformat())
        elif kind == "check.completed":
            if evidence["kind"] != check["kind"]:
                raise CatchupEvidenceError("check completion kind conflicts")
            inventory = json.loads(check["inventory_json"]) if check["inventory_json"] is not None else None
            reconciled = c.execute("SELECT COUNT(*) FROM message_check_chats WHERE check_id=?", (check["check_id"],)).fetchone()[0]
            expected = (0 if inventory is None else
                        inventory["changed"] + inventory["movers"] + inventory.get("omitted_chat_count", 0)
                        - inventory.get("omitted_deferred_count", 0))
            if (check["kind"] == "catch_up" and inventory is None) or reconciled != expected:
                raise CatchupEvidenceError("check completion lacks reconciled inventory")
            cutoff = instant(check["granted_at"]) - timedelta(seconds=120)
            if check["kind"] == "canary":
                mismatch = check["inserted_old"] > 0
                expired = due_until(account_kept_days(c, account), instant(now))
                for head in evidence.get("heads", []):
                    sent = head.get("head_sent_at")
                    if sent is not None and (instant(sent) > cutoff or retention_utc_us(sent) <= expired):
                        continue
                    if was_deleted(c, account, head["chat_id"], at=head.get("head_sent_at"),
                                   message=head.get("head_message_id")):
                        continue
                    if head.get("head_message_id") is not None:
                        found = c.execute("SELECT 1 FROM account_messages WHERE creator_account_id=? AND chat_id=? AND message_id=? AND is_deleted=0",
                                          (account, head["chat_id"], head["head_message_id"])).fetchone()
                    elif head.get("head_sent_at") is not None:
                        found = c.execute("SELECT 1 FROM account_messages WHERE creator_account_id=? AND chat_id=? AND julianday(sent_at)>=julianday(?) AND is_deleted=0 LIMIT 1",
                                          (account, head["chat_id"], head["head_sent_at"])).fetchone()
                    else:
                        continue
                    mismatch |= found is None
                if mismatch:
                    self._trigger(c, r, r["last_closed_at"] or check["granted_at"])
            else:
                # Only a full inventory under this reading proves a later cutoff.
                # Count neither a later arrival against the old list nor a
                # withdrawn head against a check that handed it to the reading.
                reading = self._reading(c, account)
                if reconciled and not self._named_heads_stored(c, account, check["check_id"], now):
                    # Acknowledge the delivery, but keep the gap for a fresh inventory.
                    self._trigger(c, r, check["uncertain_since"] or check["granted_at"])
                elif (reading is not None and reading["generation_id"] == check["coverage_generation_id"]
                        and "omitted_chat_count" in inventory and inventory["changed"] <= inventory["scanned"]
                        and check["complete_at_grant"] is not None
                        and inventory["scanned"] + inventory["omitted_chat_count"] >= min(check["complete_at_grant"], reading["complete"])
                        and evidence["counts"]["list"] > 0
                        and (r["confirmed_through"] is None or cutoff > instant(r["confirmed_through"]))):
                    r["confirmed_through"] = cutoff.isoformat()
                if check["blind"]:
                    r["blind_catchup_done"] = 1
                elif r["gap_epoch"] == check["epoch"]:
                    r.update(gap_open=0, uncertain_since=None, pending_uncertain_since=None, last_closed_at=now)
                else:
                    r.update(uncertain_since=r["pending_uncertain_since"] or r["uncertain_since"], pending_uncertain_since=None)
            r.update(active_check_id=None, incomplete=0,
                     next_canary_at=(instant(now) + timedelta(minutes=self.policy.catchup_canary_interval_minutes)).isoformat())
            c.execute("UPDATE message_checks SET state='completed',completed_at=?,final_source_seq=?,completion_json=? WHERE check_id=?",
                      (now, evidence["final_source_seq"], packed(evidence), check["check_id"]))
        self._save(c, r)
        return False
