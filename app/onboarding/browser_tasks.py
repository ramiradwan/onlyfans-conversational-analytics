"""Task-bound browser observations; only domain services can authorize Full work."""
from __future__ import annotations

import asyncio
import json
import re

from app.core.trusted_extensions import trusted_extensions
from app.onboarding import timing
from app.onboarding.admission import AdmissionRefused, ScopedAdmissions
from app.onboarding.contract import canonical
from app.persistence.companion_pairing import latest_paired_extension
from app.persistence.onboarding import require_journey
from app.provisioning.events import events

OBSERVATION_FIELDS = frozenset({"profile", "task_id", "journey_id", "admission_generation", "extension_id",
    "instance_id", "epoch", "revision", "account_generation", "consent_generation", "draft_scope_id",
    "disclosure_bundle_id", "state", "creator_account_id"})
BROWSER_STATES = frozenset({"unavailable", "needs-consent", "needs-permission", "needs-account", "ready", "paused"})
LABEL_FIELDS = {"creator_display_name": 80, "creator_username": 128}


def validate_observation(value):
    try:
        if (not isinstance(value, dict) or not OBSERVATION_FIELDS <= set(value)
                or not set(value) <= OBSERVATION_FIELDS | LABEL_FIELDS.keys() or value["profile"] != "browser-task-observation.v1"):
            raise ValueError()
        for name in ("task_id", "journey_id", "admission_generation", "instance_id", "epoch", "draft_scope_id"):
            require_journey(value[name])
        for name in ("revision", "account_generation", "consent_generation"):
            if type(value[name]) is not int or not 0 <= value[name] <= 9007199254740991:
                raise ValueError()
        if (re.fullmatch(r"[a-p]{32}", value["extension_id"]) is None
                or re.fullmatch(r"[a-f0-9]{64}", value["disclosure_bundle_id"]) is None
                or value["state"] not in BROWSER_STATES):
            raise ValueError()
        creator = value["creator_account_id"]
        if creator is not None and (not isinstance(creator, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}", creator) is None):
            raise ValueError()
        if (value["state"] in {"ready", "paused"}) != (creator is not None):
            raise ValueError()
        for name, limit in LABEL_FIELDS.items():
            if name in value and (creator is None or not isinstance(value[name], str)
                    or not 1 <= len(value[name]) <= limit or value[name] != value[name].strip().strip("\ufeff")
                    or any(ord(character) < 32 or 127 <= ord(character) <= 159
                        or 0x202a <= ord(character) <= 0x202e or 0x2066 <= ord(character) <= 0x2069
                        for character in value[name])):
                raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise AdmissionRefused("browser_observation_invalid") from None
    return value


def creator_label(observation, creator_id):
    if observation is None or creator_id is None or observation.get("creator_account_id") != creator_id:
        return None
    value = validate_observation(observation)
    name = value.get("creator_display_name")
    username = value.get("creator_username")
    if not name and not username:
        return None
    return {"creator_id": creator_id, "display_name": name, "username": username}


def saved_creator_label(store, creator_id):
    """Return display metadata only from this installation's completed account."""
    from app.persistence.continuation_selection import ContinuationSelectionStore, ContinuationSelectionUnavailable
    with store.database.read() as connection:
        try:
            target = ContinuationSelectionStore(store).select_in_transaction(connection)
        except ContinuationSelectionUnavailable:
            return None
        if target.candidate.creator_account_id != creator_id or target.binding_revoked_at is not None:
            return None
        rows = connection.execute("SELECT o.owner_scope_json,c.binding_json FROM desktop_setup_operations o "
            "JOIN desktop_browser_ceremonies c ON c.operation_id=o.operation_id "
            "WHERE o.action='account.connect' AND o.state='completed' LIMIT 129").fetchall()
    if len(rows) > 128:
        return None
    labels = []
    for row in rows:
        try:
            scope, binding = json.loads(row["owner_scope_json"]), json.loads(row["binding_json"])
            if (scope.get("creator_account_id") != creator_id
                    or binding.get("intended_creator_id") != creator_id
                    or binding.get("installation_id") != target.claim.installation_id
                    or binding.get("installation_key_id") != target.key.installation_key_id
                    or binding.get("installation_key_jkt") != target.key.installation_key_jkt
                    or binding.get("organization_id", target.claim.organization_id) != target.claim.organization_id
                    or scope.get("association_request_id") not in {None, target.candidate.association_request_id}):
                continue
            label = creator_label(scope.get("browser"), creator_id)
        except (ValueError, TypeError, AttributeError):
            continue
        if label is not None and label not in labels:
            labels.append(label)
    # Ambiguous labels cannot be selected by insertion order or age.
    return labels[0] if len(labels) == 1 else None


class BrowserTasks:
    def __init__(self, admissions: ScopedAdmissions, *, extension_id: str | None):
        if extension_id is not None and re.fullmatch(r"[a-p]{32}", extension_id) is None:
            raise ValueError("Invalid supported extension")
        self.admissions, self.extension_id = admissions, extension_id
        self.store = admissions.authentication
        from app.onboarding.helper_events import HelperStreams
        self.helpers = HelperStreams()
        # Set by the runtime companion router: sends an authentication task to the paired session.
        self.dispatcher = None
        self._launches = {}

    def launch_signal(self, operation_id):
        """An event set once an open request for this operation's task has returned its route."""
        if len(self._launches) >= 64 and operation_id not in self._launches:
            self._launches.pop(next(iter(self._launches))).set()
        return self._launches.setdefault(operation_id, asyncio.Event())

    def launched(self, operation_id):
        signal = self._launches.pop(operation_id, None)
        if signal is not None:
            signal.set()

    def prepare(self, operation, purpose, *, deadline=None):
        if self.extension_id is None:
            raise AdmissionRefused("browser_unavailable")
        task_id = self.admissions.prepare_accepted_task(operation["operation_id"], purpose=purpose,
            deadline=operation["expires_at"] if deadline is None else deadline)
        events.publish()
        return task_id

    def prepare_protected(self, connection, session, *, selection, recovery_id, attempt_id, deadline):
        # The protected owner has already made its exact open claim in this
        # transaction. Only the native fixed-entry launcher can use this code.
        return self.admissions.prepare_protected_task(connection,session,selection=selection,
            recovery_id=recovery_id,attempt_id=attempt_id,deadline=deadline)

    def consume_protected(self, code, *, resolve):
        result=self.admissions.consume_protected_entry(code,resolve=resolve)
        if result is not None:
            events.publish()
        return result

    def prepare_early(self, operation) -> bool:
        """Create an accepted sign-in's task before its ceremony exists, so a browser launch overlaps preparation.

        The task carries no ceremony until preparation adds one. A refusal leaves
        the task to the ordinary creation after preparation.
        """
        try:
            self.prepare(operation, "browser.authentication")
            return True
        except AdmissionRefused:
            return False

    def preparing(self, task) -> bool:
        """Whether a sign-in task without a ceremony is still waiting for its live operation.

        A selection can settle as waiting before a later read allows its browser step.
        """
        if task["purpose"] != "browser.authentication" or task["state"] != "pending":
            return False
        with self.store.database.read() as connection:
            row = connection.execute("SELECT state FROM desktop_setup_operations WHERE operation_id=?",
                                     (task["operation_id"],)).fetchone()
        return row is not None and row["state"] in {"accepted", "waiting"}

    def withdraw_preparing(self, operation_id):
        """Cancel a still-pending task whose preparation ended without a ceremony."""
        with self.store.database.transaction() as connection:
            changed = connection.execute("UPDATE desktop_browser_tasks SET state='cancelled' WHERE operation_id=? "
                "AND purpose='browser.authentication' AND state='pending'", (require_journey(operation_id),)).rowcount
        if changed:
            events.publish()

    def current_native(self, session):
        with self.store.database.read() as connection:
            row, parent = self.admissions._require(connection, session.identifier, role="desktop", generation=session.generation)
            tasks = connection.execute("SELECT t.* FROM desktop_browser_tasks t JOIN desktop_setup_operations o "
                "ON o.operation_id=t.operation_id WHERE t.journey_id=? AND t.expires_at>? "
                "AND t.state NOT IN ('cancelled','expired') AND o.state IN ('accepted','waiting','outcome_unknown') "
                "AND NOT EXISTS (SELECT 1 FROM protected_recovery_browser_dispatches d WHERE d.task_id=t.task_id) "
                "ORDER BY o.created_at,t.task_id", (parent["journey_id"], self.admissions._now())).fetchall()
            return [self.public(task) for task in tasks]

    def current_notices(self, session, *, scoped=False):
        # A completed browser task may still belong to a waiting native decision.
        # Its helper can no longer offer an actionable recovery.
        active = [task for task in self.current_native(session) if task["state"] != "completed"]
        return self.helpers.notices(active, scoped=scoped)

    def authentication_recheck(self, connection, session, scope):
        auth = scope.get("desktop_authentication")
        browser = scope.get("browser")
        if (session.stage != "setup" or auth is None or auth["state"] != "selected"
                or not auth["actions"]["open_browser"] or auth["authentication_attempt"] is None
                or browser is None or browser["state"] not in {"ready", "paused"}
                or browser["creator_account_id"] != scope["creator_account_id"] or scope["key"] is None):
            return None
        task = connection.execute(
            "SELECT t.*,o.owner_scope_json FROM desktop_browser_tasks t "
            "JOIN desktop_setup_operations o ON o.operation_id=t.operation_id "
            "WHERE t.operation_id=? AND t.journey_id=? AND t.desktop_generation=? AND t.stage='setup' "
            "AND t.purpose='browser.authentication' AND t.expires_at>? "
            "AND t.state IN ('pending','accepted','outcome_unknown') "
            "AND o.state IN ('accepted','waiting','outcome_unknown') "
            "AND NOT EXISTS (SELECT 1 FROM protected_recovery_browser_dispatches d WHERE d.task_id=t.task_id)",
            (auth["browser_operation_id"], browser["journey_id"], session.generation, self.admissions._now())).fetchone()
        if task is None or not self.helpers.needs_browser_recheck(task["task_id"], task["admission_generation"]):
            return None
        original = json.loads(task["owner_scope_json"])
        if (original.get("creator_account_id") != browser["creator_account_id"] or original.get("key") != scope["key"]
                or original.get("browser") is None or any(original["browser"][name] != browser[name]
                    for name in ("instance_id", "disclosure_bundle_id"))):
            return None
        return {name: task[name] for name in ("task_id", "operation_id", "admission_generation")} | {
            "parent_operation_id": auth["operation_id"],
            "attempt_id": auth["authentication_attempt"]["authentication_attempt_id"]}

    @staticmethod
    def public(task):
        return {name: task[name] for name in ("task_id", "journey_id", "operation_id", "purpose", "scope_digest",
            "source_revision", "admission_generation", "state", "expires_at")}

    def attachment(self, task):
        with self.store.database.read() as connection:
            root = connection.execute("SELECT entry_source FROM desktop_setup_journeys WHERE journey_id=?",
                (task["journey_id"],)).fetchone()
            operation = connection.execute("SELECT owner_scope_json FROM desktop_setup_operations WHERE operation_id=?",
                (task["operation_id"],)).fetchone()
        if root is None or operation is None:
            raise AdmissionRefused("browser_scope_changed")
        scope = json.loads(operation["owner_scope_json"])
        if scope.get("browser_recheck") is not None:
            # The desktop requested a read of the current draft. Pin the creator
            # and compare the browser and disclosure before accepting the observation.
            return {"entry_source": "desktop", "participant": None, "creator_account_id": scope["creator_account_id"]}
        browser = scope.get("browser")
        participant = None if browser is None else {key: browser[key] for key in (
            "instance_id", "draft_scope_id", "disclosure_bundle_id")}
        return {"entry_source": root["entry_source"], "participant": participant,
            "creator_account_id": scope.get("creator_account_id")}

    @staticmethod
    def _extension(scope):
        # A command older than the saved answer has only its recorded browser.
        return scope["extension_id"] if "extension_id" in scope else (scope.get("browser") or {}).get("extension_id")

    def decide_extension(self, connection, journey_id, scope, *, parent_id=None):
        """Decide which extension a new command belongs to. Its owner scope keeps the answer for every later step."""
        if parent_id is not None:
            # A sign-in has one return address, so all its commands share one extension.
            parent = connection.execute("SELECT owner_scope_json FROM desktop_setup_operations WHERE operation_id=?",
                (parent_id,)).fetchone()
            return None if parent is None else self._extension(json.loads(parent["owner_scope_json"]))
        return (self._extension(scope) or latest_paired_extension(connection, scope.get("creator_account_id"))
            or (self.progress(journey_id) or {}).get("extension_id"))

    def extensions(self, operation_id, purpose="browser.authentication"):
        """Read the extensions that may take a task, each with its browser, and the saved one's browser.

        A sign-in names one before it opens. So does a command whose browser has
        already answered. Any other task starts with the saved one and may move on.
        """
        trusted = {} if self.extension_id is None else trusted_extensions(self.extension_id)
        with self.store.database.read() as connection:
            operation = connection.execute("SELECT journey_id,owner_scope_json FROM desktop_setup_operations WHERE operation_id=?",
                (operation_id,)).fetchone()
        scope = json.loads(operation["owner_scope_json"])
        if scope.get("new_browser") and purpose in {"browser.pairing-confirmation", "browser.access"}:
            return trusted, None
        known = self._extension(scope)
        if known is None and purpose != "browser.authentication":
            # The first command of a setup has no answer yet. Its own task brings it.
            known = (self.progress(operation["journey_id"]) or {}).get("extension_id")
        first = known or next(iter(trusted), None)
        choices = [first] if scope.get("browser") or purpose == "browser.authentication" else [first, *trusted]
        return {choice: trusted[choice] for choice in choices if choice in trusted}, trusted.get(known)

    def sign_in_extension(self, operation_id):
        """Return the one extension that the return address, the waiting window and the task of a sign-in name."""
        return next(iter(self.extensions(operation_id)[0]), None)

    def observe(self, session, observation):
        """Receive permitted extension observations from this task's browser helper.

        This records presentation evidence. It neither records collection consent
        nor grants installation, account, capture, pairing or operator authority.
        """
        value = validate_observation(observation)
        with self.store.database.transaction() as connection:
            _, task = self.admissions._require(connection, session.identifier, role="browser_task", generation=session.generation)
            if (task["purpose"] not in {"browser.access", "browser.identity"}
                    or any(value[name] != task[name] for name in ("task_id", "journey_id", "admission_generation"))
                    or value["extension_id"] not in self.extensions(task["operation_id"], task["purpose"])[0]):
                raise AdmissionRefused("browser_scope_changed")
            if task["purpose"] == "browser.access":
                operation = connection.execute("SELECT owner_scope_json FROM desktop_setup_operations WHERE operation_id=?",
                    (task["operation_id"],)).fetchone()
                scope = {} if operation is None else json.loads(operation["owner_scope_json"])
                if scope.get("browser_recheck") is not None:
                    self._check_recheck_observation(connection, scope, value)
            prior = connection.execute("SELECT * FROM desktop_browser_observations WHERE task_id=?", (task["task_id"],)).fetchone()
            encoded = canonical(value).decode()
            if prior is not None and prior["admission_generation"] == task["admission_generation"]:
                previous = json.loads(prior["observation_json"])
                if (value["epoch"] != prior["epoch"] or value["revision"] < prior["revision"]
                        or any(value[name] != previous[name] for name in ("instance_id", "draft_scope_id", "disclosure_bundle_id"))
                        or any(value[name] < previous[name] for name in ("account_generation", "consent_generation"))):
                    raise AdmissionRefused("browser_scope_changed")
                if value["revision"] == prior["revision"]:
                    if encoded != prior["observation_json"]:
                        raise AdmissionRefused("browser_scope_changed")
                    return
            connection.execute("INSERT INTO desktop_browser_observations VALUES (?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "admission_generation=excluded.admission_generation,epoch=excluded.epoch,revision=excluded.revision,observation_json=excluded.observation_json",
                (task["task_id"], task["admission_generation"], value["epoch"], value["revision"], encoded))
            self._save_progress(connection, value)
            self.admissions._require(connection, session.identifier, role="browser_task", generation=session.generation)
        events.publish()

    def _check_recheck_observation(self, connection, scope, value):
        previous = scope["browser"]
        key = self.store.installation_key_reference(connection=connection)
        if (key is None or scope["key"] != {"installation_key_id": key.installation_key_id,
                "installation_key_jkt": key.installation_key_jkt}
                or value["state"] not in {"ready", "paused"} or value["creator_account_id"] != scope["creator_account_id"]
                or any(value[name] != previous[name] for name in ("journey_id", "extension_id", "instance_id", "disclosure_bundle_id"))):
            raise AdmissionRefused("browser_scope_changed")
        connection.execute("UPDATE desktop_browser_tasks SET state='cancelled' "
            "WHERE task_id=? AND admission_generation=? AND journey_id=? AND purpose IN ('browser.access','browser.identity') "
            "AND state NOT IN ('cancelled','expired')",
            (previous["task_id"], previous["admission_generation"], value["journey_id"]))

    def read(self, journey_id, *, operation_id=None):
        rows = self._observations(journey_id, operation_id=operation_id)
        if len(rows) != 1:
            return None
        return validate_observation(json.loads(rows[0]["observation_json"]))

    def _observations(self, journey_id, *, operation_id=None):
        if journey_id is None:
            return []
        with self.store.database.read() as connection:
            return connection.execute("SELECT o.observation_json FROM desktop_browser_observations o "
                "JOIN desktop_browser_tasks t ON t.task_id=o.task_id "
                "JOIN desktop_presentations p ON p.generation=t.desktop_generation "
                "WHERE t.journey_id=? AND t.admission_generation=o.admission_generation AND t.expires_at>? "
                "AND (? IS NULL OR t.operation_id=?) "
                "AND t.state NOT IN ('cancelled','expired') AND p.state='active' AND p.expires_at>?",
                (journey_id, self.admissions._now(), operation_id, operation_id, self.admissions._now())).fetchall()

    def _save_progress(self, connection, value):
        key = self.store.installation_key_reference(connection=connection)
        if key is None:
            return
        previous = connection.execute("SELECT * FROM desktop_browser_progress WHERE journey_id=?", (value["journey_id"],)).fetchone()
        if (previous is not None and (previous["installation_key_id"], previous["installation_key_jkt"]) != (
                key.installation_key_id, key.installation_key_jkt)
                and json.loads(previous["observation_json"])["task_id"] == value["task_id"]):
            return
        connection.execute("INSERT INTO desktop_browser_progress VALUES (?,?,?,?) ON CONFLICT(journey_id) DO UPDATE SET "
            "installation_key_id=excluded.installation_key_id,installation_key_jkt=excluded.installation_key_jkt,"
            "observation_json=excluded.observation_json", (value["journey_id"], key.installation_key_id,
                key.installation_key_jkt, canonical(value).decode()))

    def progress(self, journey_id):
        """Browser setup evidence for display, independent of task admission."""
        with self.store.database.read() as connection:
            row = connection.execute("SELECT * FROM desktop_browser_progress WHERE journey_id=?", (journey_id,)).fetchone()
            key = self.store.installation_key_reference(connection=connection)
            if row is not None and (key is None or (row["installation_key_id"], row["installation_key_jkt"]) != (
                    key.installation_key_id, key.installation_key_jkt)):
                return None
            live = self._observations(journey_id)
            if len(live) > 1:
                return None
            if not live and row is None:
                return None
            value = live[0]["observation_json"] if live else row["observation_json"]
            observed = validate_observation(json.loads(value))
            known = self.extension_id is not None and observed["extension_id"] in trusted_extensions(self.extension_id)
            return observed if known else None

    def _remember_progress(self, connection, operation_id):
        rows = connection.execute("SELECT o.observation_json FROM desktop_browser_observations o "
            "JOIN desktop_browser_tasks t ON t.task_id=o.task_id WHERE t.operation_id=? "
            "AND t.admission_generation=o.admission_generation AND t.expires_at>? "
            "AND t.state NOT IN ('cancelled','expired') "
            "AND t.purpose IN ('browser.access','browser.identity')", (require_journey(operation_id), self.admissions._now())).fetchall()
        if len(rows) == 1:
            self._save_progress(connection, validate_observation(json.loads(rows[0]["observation_json"])))

    def remember_progress(self, operation_id):
        with self.store.database.transaction() as connection:
            self._remember_progress(connection, operation_id)

    def complete(self, operation_id):
        """Called only after the coordinator reads the relevant domain outcome."""
        with self.store.database.transaction() as connection:
            self._remember_progress(connection, operation_id)
            connection.execute("UPDATE desktop_browser_tasks SET state='completed' WHERE operation_id=? AND state IN ('pending','accepted','outcome_unknown')",
                               (require_journey(operation_id),))
        timing.completed(operation_id)
        events.publish()

    def next_expiry(self):
        with self.store.database.read() as connection:
            row = connection.execute("SELECT min(expires_at) FROM desktop_browser_tasks WHERE expires_at>?",
                                     (self.admissions._now(),)).fetchone()
        return None if row[0] is None else max(0, row[0] - self.admissions._now())
