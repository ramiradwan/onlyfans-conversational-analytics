"""Exercise local delivery against the temporary browser fixture."""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.persistence.auth import ClaimSubmission, SQLiteAuthenticationStore
from app.persistence.database import AuthSQLite
from app.provisioning.progress_reporting import OnboardingProgressCoordinator
from seed_webauthn_grants import INSTALLATION_ID, ORGANIZATION_ID

action, path = sys.argv[1:]
if action == "seed":
    store = SQLiteAuthenticationStore(path)
    now = datetime.now(timezone.utc)
    store.record_claim_submission(ClaimSubmission(
        "fixture-claim", "e2e-onboarding-transaction", ORGANIZATION_ID, INSTALLATION_ID, now
    ))
    assert store.resolve_claim_submission("fixture-claim", outcome=None, resolved_at=now)
elif action in ("check", "drain"):
    with AuthSQLite(path).read() as db:
        rows = db.execute("SELECT milestone, event_id, state, attempts FROM onboarding_progress_outbox").fetchall()
        assert sorted(row["milestone"] for row in rows) == [
            "account-bound", "enrolled", "first-capture-ready", "installed"
        ]
        assert all(row["state"] == "pending" and row["attempts"] == 0 for row in rows)
    if action == "drain":
        seen = []

        class Sink:
            def report_onboarding_progress(self, event):
                seen.append(event.event_id)
                return "delivered"

        store = SQLiteAuthenticationStore(path)
        coordinator = OnboardingProgressCoordinator(lambda: store, lambda _: Sink())
        coordinator.flush()
        coordinator.flush()
        assert sorted(seen) == sorted(row["event_id"] for row in rows)
else:
    raise ValueError("Unknown fixture operation")
