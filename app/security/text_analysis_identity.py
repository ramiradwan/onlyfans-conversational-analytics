"""Concrete identity snapshots for retained licensed enrollment scope."""
from app.models.text_analysis_enrollment import EnrollmentIdentity
from app.nlp.profiles import canonical_bytes
from app.persistence.auth import (
    AuthenticationStateError, RevocationKey, RevocationScopeType, SQLiteAuthenticationStore,
)
from app.security.grant_types import ACCOUNT_AUTHORITY_GRANT_TYPES
from app.security.runtime_policy import (
    AuthContext, IdentityAccountAuthority, RuntimeAuthorizationDenied, RuntimePolicy,
)


def _deny():
    raise RuntimeAuthorizationDenied('text_analysis_identity_unavailable')


def _scope(policy: RuntimePolicy) -> EnrollmentIdentity:
    identity, authority = policy.identity, policy.identity_authority
    if (type(identity) is not AuthContext or identity.role not in ('creator', 'operator')
            or type(authority) is not IdentityAccountAuthority
            or not set(ACCOUNT_AUTHORITY_GRANT_TYPES).issubset(authority.grant_types)):
        _deny()
    return EnrollmentIdentity(principal_id=identity.principal_id, creator_account_id=identity.creator_account_id,
        role=identity.role, organization_id=authority.organization_id, installation_id=authority.installation_id,
        installation_key_id=authority.installation_key_id, installation_key_jkt=authority.installation_key_jkt,
        grant_reference_ids=authority.grant_reference_ids)


class TextAnalysisIdentityOwner:
    """Rebuild original verified references without retaining a browser session.

    Background input comes from the integrity-checked canonical capsule. Its
    original local principal and role are not independently supplied by grants.
    Execution transitions still require their separate current authority fence.
    """

    def __init__(self, authentication: SQLiteAuthenticationStore):
        if type(authentication) is not SQLiteAuthenticationStore:
            raise ValueError('text_analysis_authentication_owner_required')
        self.authentication = authentication

    def require_current_session_in(self, db, policy: RuntimePolicy, identity: EnrollmentIdentity) -> None:
        """Recheck the captured session, key and grants on the held AUTH transaction."""
        auth = self.authentication
        if not auth.database.owns_connection(db) or not db.in_transaction:
            _deny()
        session = auth._require_session_current(db, policy.identity.session_id, auth._clock())
        key = auth.installation_key_reference(connection=db)
        if (key is None or (key.installation_key_id, key.installation_key_jkt) !=
                (identity.installation_key_id, identity.installation_key_jkt)
                or (session['principal_id'], session['creator_account_id'], session['role']) !=
                (identity.principal_id, identity.creator_account_id, identity.role)
                or set(auth._session_grants(db, policy.identity.session_id)) != set(identity.grant_reference_ids)):
            raise RuntimeAuthorizationDenied('text_analysis_delivery_unavailable')

    def _not_revoked(self, identity: EnrollmentIdentity) -> None:
        with self.authentication.database.read() as db:
            self._not_revoked_in(db, identity)

    def _not_revoked_in(self, db, identity: EnrollmentIdentity) -> None:
        scopes = ((RevocationScopeType.PRINCIPAL, identity.principal_id),
                  (RevocationScopeType.CREATOR_ACCOUNT, identity.creator_account_id),
                  (RevocationScopeType.INSTALLATION, identity.installation_id))
        if any(self.authentication._scope_is_revoked(db, RevocationKey(kind, value)) for kind, value in scopes):
            _deny()

    def capture_read_in(self, db, policy: RuntimePolicy, *, require_installed_key: bool) -> EnrollmentIdentity:
        """Check the unlocked durable session on an owned read snapshot."""
        auth = self.authentication
        if (type(policy) is not RuntimePolicy or type(policy.identity) is not AuthContext
                or not policy.identity.session_id or not auth.database.owns_connection(db) or not db.in_transaction):
            _deny()
        try:
            references = policy.signed_object_reference_ids
            if auth.desktop_lock_state(db)[1] or len(references) != len(set(references)):
                _deny()
            rebuilt = auth.build_runtime_policy_from_grants(policy.identity, references, connection=db)
            identity = _scope(rebuilt)
            if policy.identity_authority is not None and _scope(policy) != identity:
                _deny()
            if require_installed_key:
                self.require_current_session_in(db, policy, identity)
            else:
                row = auth._require_session_current(db, policy.identity.session_id, auth._clock())
                if ((row['principal_id'], row['creator_account_id'], row['role']) !=
                        (identity.principal_id, identity.creator_account_id, identity.role)
                        or set(auth._session_grants(db, policy.identity.session_id)) != set(references)):
                    _deny()
            if not auth.runtime_policy_is_current_in(db, policy, now=auth._clock()):
                _deny()
            self._not_revoked_in(db, identity)
        except (AuthenticationStateError, ValueError):
            _deny()
        return identity

    def rebuild_read_in(self, db, original: EnrollmentIdentity) -> RuntimePolicy:
        auth = self.authentication
        try:
            identity = AuthContext(original.principal_id, original.creator_account_id, original.role)
            policy = auth.build_runtime_policy_from_grants(identity, original.grant_reference_ids, connection=db)
            if _scope(policy) != original or not auth.runtime_policy_is_current_in(db, policy, now=auth._clock()):
                _deny()
            self._not_revoked_in(db, original)
        except (AuthenticationStateError, ValueError):
            _deny()
        return policy

    def capture(self, policy: RuntimePolicy) -> EnrollmentIdentity:
        """Capture one actual current durable Bridge session's identity subset."""
        if type(policy) is not RuntimePolicy or type(policy.identity) is not AuthContext:
            _deny()
        auth = self.authentication
        with auth.database.dependency_authority_gate:
            if not auth.bridge_session_is_current(policy):
                _deny()
            with auth.database.read() as db:
                references = auth._session_grants(db, policy.identity.session_id)
            supplied = policy.signed_object_reference_ids
            if len(supplied) != len(set(supplied)) or set(references) != set(supplied):
                _deny()
            try:
                rebuilt = auth.build_runtime_policy_from_grants(policy.identity, supplied)
                original = _scope(rebuilt)
                if policy.identity_authority is not None and _scope(policy) != original:
                    _deny()
            except (AuthenticationStateError, ValueError):
                _deny()
            self._not_revoked(original)
            if not auth.runtime_policy_is_current(policy) or not auth.runtime_policy_is_current(rebuilt):
                _deny()
            return original

    def rebuild(self, original: EnrollmentIdentity) -> RuntimePolicy:
        """Read baseline identity from exact retained lineage, without refreshing it."""
        if type(original) is not EnrollmentIdentity:
            _deny()
        try:
            original = EnrollmentIdentity.model_validate_json(canonical_bytes(original))
        except ValueError:
            _deny()
        auth = self.authentication
        with auth.database.dependency_authority_gate:
            self._not_revoked(original)
            identity = AuthContext(original.principal_id, original.creator_account_id, original.role)
            try:
                policy = auth.build_runtime_policy_from_grants(identity, original.grant_reference_ids)
                if _scope(policy) != original:
                    _deny()
            except (AuthenticationStateError, ValueError):
                _deny()
            self._not_revoked(original)
            if not auth.runtime_policy_is_current(policy):
                _deny()
            return policy
