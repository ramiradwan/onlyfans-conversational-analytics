CREATE TABLE pairing_heads (
    creator_account_id TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    expired_through TEXT NOT NULL DEFAULT ''
);

CREATE VIEW pairing_changed AS SELECT creator_account_id FROM pairing_heads;
CREATE TRIGGER pairing_advance INSTEAD OF INSERT ON pairing_changed BEGIN
    INSERT INTO pairing_heads(creator_account_id, revision) VALUES (NEW.creator_account_id, 1)
    ON CONFLICT(creator_account_id) DO UPDATE SET revision = revision + 1;
END;

CREATE VIEW pairing_grant_owners AS
    SELECT creator_account_id, grant_reference_id FROM authorized_account_binding_grants
    UNION ALL SELECT creator_account_id, grant_reference_id FROM agent_pairing_grants JOIN agent_pairings USING(pairing_id)
    UNION ALL SELECT creator_account_id, installation_grant_reference_id FROM companion_pairing_windows
    UNION ALL SELECT creator_account_id, creator_account_binding_reference_id FROM companion_pairing_windows;

CREATE VIEW pairing_deadlines AS
    SELECT creator_account_id, expires_at FROM companion_pairing_windows
        WHERE state IN ('open','offered','awaiting_confirmation')
    UNION ALL SELECT o.creator_account_id, g.expires_at FROM pairing_grant_owners o
        JOIN verified_grant_references g ON reference_id=grant_reference_id WHERE g.revoked_at IS NULL;

INSERT INTO pairing_changed
    SELECT creator_account_id FROM companion_pairing_windows UNION SELECT creator_account_id FROM agent_pairings
    UNION SELECT creator_account_id FROM authorized_account_bindings;

CREATE TRIGGER pairing_head_companion_pairing_windows_insert AFTER INSERT ON companion_pairing_windows
BEGIN INSERT INTO pairing_changed SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_companion_pairing_windows_update AFTER UPDATE ON companion_pairing_windows
WHEN OLD.version IS NOT NEW.version
BEGIN INSERT INTO pairing_changed SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_companion_pairing_windows_delete AFTER DELETE ON companion_pairing_windows
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id; END;

CREATE TRIGGER pairing_head_agent_pairings_insert AFTER INSERT ON agent_pairings
BEGIN INSERT INTO pairing_changed SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_agent_pairings_update AFTER UPDATE ON agent_pairings
WHEN OLD.creator_account_id IS NOT NEW.creator_account_id OR OLD.pairing_id IS NOT NEW.pairing_id OR
     OLD.installation_id IS NOT NEW.installation_id OR OLD.revoked_at IS NOT NEW.revoked_at OR
     OLD.protected_brain_noise_static_private_key IS NOT NEW.protected_brain_noise_static_private_key OR OLD.companion_window_version IS NOT NEW.companion_window_version OR
     OLD.companion_window_expires_at IS NOT NEW.companion_window_expires_at OR
     OLD.confirmed_at IS NOT NEW.confirmed_at OR OLD.first_configuration_at IS NOT NEW.first_configuration_at OR
     OLD.pairing_generation IS NOT NEW.pairing_generation OR OLD.companion_confirmation_method IS NOT NEW.companion_confirmation_method
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id UNION SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_agent_pairings_delete AFTER DELETE ON agent_pairings
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id; END;

CREATE TRIGGER pairing_head_agent_pairing_grants_insert AFTER INSERT ON agent_pairing_grants
BEGIN INSERT INTO pairing_changed SELECT creator_account_id FROM agent_pairings WHERE pairing_id IN (NEW.pairing_id); END;
CREATE TRIGGER pairing_head_agent_pairing_grants_update AFTER UPDATE ON agent_pairing_grants
WHEN OLD.pairing_id IS NOT NEW.pairing_id OR OLD.grant_reference_id IS NOT NEW.grant_reference_id
BEGIN INSERT INTO pairing_changed SELECT creator_account_id FROM agent_pairings WHERE pairing_id IN (OLD.pairing_id,NEW.pairing_id); END;
CREATE TRIGGER pairing_head_agent_pairing_grants_delete AFTER DELETE ON agent_pairing_grants
BEGIN INSERT INTO pairing_changed SELECT creator_account_id FROM agent_pairings WHERE pairing_id IN (OLD.pairing_id); END;

CREATE TRIGGER pairing_head_authorized_account_bindings_insert AFTER INSERT ON authorized_account_bindings
BEGIN INSERT INTO pairing_changed SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_authorized_account_bindings_update AFTER UPDATE ON authorized_account_bindings
WHEN OLD.creator_account_id IS NOT NEW.creator_account_id OR OLD.installation_id IS NOT NEW.installation_id OR
     OLD.association_request_id IS NOT NEW.association_request_id OR OLD.revoked_at IS NOT NEW.revoked_at OR
     OLD.grant_bundle_sha256 IS NOT NEW.grant_bundle_sha256
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id UNION SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_authorized_account_bindings_delete AFTER DELETE ON authorized_account_bindings
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id; END;

CREATE TRIGGER pairing_head_authorized_account_binding_grants_insert AFTER INSERT ON authorized_account_binding_grants
BEGIN INSERT INTO pairing_changed SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_authorized_account_binding_grants_update AFTER UPDATE ON authorized_account_binding_grants
WHEN OLD.creator_account_id IS NOT NEW.creator_account_id OR OLD.grant_reference_id IS NOT NEW.grant_reference_id
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id UNION SELECT NEW.creator_account_id; END;
CREATE TRIGGER pairing_head_authorized_account_binding_grants_delete AFTER DELETE ON authorized_account_binding_grants
BEGIN INSERT INTO pairing_changed SELECT OLD.creator_account_id; END;

CREATE TRIGGER pairing_head_verified_grant_references_insert AFTER INSERT ON verified_grant_references
BEGIN INSERT INTO pairing_changed SELECT DISTINCT creator_account_id FROM pairing_grant_owners WHERE grant_reference_id IN (NEW.reference_id); END;
CREATE TRIGGER pairing_head_verified_grant_references_update AFTER UPDATE ON verified_grant_references
WHEN OLD.reference_id IS NOT NEW.reference_id OR OLD.grant_type IS NOT NEW.grant_type OR
     OLD.expires_at IS NOT NEW.expires_at OR OLD.valid_from IS NOT NEW.valid_from OR
     OLD.revoked_at IS NOT NEW.revoked_at OR OLD.compact_jws IS NOT NEW.compact_jws OR
     OLD.grant_digest IS NOT NEW.grant_digest OR OLD.creator_account_id IS NOT NEW.creator_account_id OR
     OLD.issuer IS NOT NEW.issuer OR OLD.subject IS NOT NEW.subject OR OLD.verified_at IS NOT NEW.verified_at OR
     OLD.organization_id IS NOT NEW.organization_id OR OLD.installation_key_id IS NOT NEW.installation_key_id OR
     OLD.installation_id IS NOT NEW.installation_id OR OLD.installation_key_jkt IS NOT NEW.installation_key_jkt
BEGIN INSERT INTO pairing_changed SELECT DISTINCT creator_account_id FROM pairing_grant_owners WHERE grant_reference_id IN (OLD.reference_id,NEW.reference_id); END;
CREATE TRIGGER pairing_head_verified_grant_references_delete AFTER DELETE ON verified_grant_references
BEGIN INSERT INTO pairing_changed SELECT DISTINCT creator_account_id FROM pairing_grant_owners WHERE grant_reference_id IN (OLD.reference_id); END;
