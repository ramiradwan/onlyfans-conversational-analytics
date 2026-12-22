CREATE TABLE pending_pairing_progress (creator_account_id TEXT PRIMARY KEY NOT NULL, configuration_pin TEXT);
INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads;

CREATE TRIGGER configuration_echo_only BEFORE UPDATE OF first_configuration_at ON agent_pairings
WHEN NEW.first_configuration_at IS NOT OLD.first_configuration_at AND NOT EXISTS (
    SELECT 1 FROM pending_pairing_progress WHERE creator_account_id=NEW.creator_account_id AND configuration_pin=NEW.pairing_id
)
BEGIN SELECT RAISE(ABORT, 'Missing verified configuration'); END;
CREATE TRIGGER no_initial_echo BEFORE INSERT ON agent_pairings WHEN NEW.first_configuration_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'Missing verified configuration'); END;

CREATE TRIGGER evidence_pairing_heads_insert AFTER INSERT ON pairing_heads
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) VALUES (NEW.creator_account_id) ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_pairing_heads_update AFTER UPDATE OF revision ON pairing_heads
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) VALUES (NEW.creator_account_id) ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_provisioning_claim_submissions_insert AFTER INSERT ON provisioning_claim_submissions
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_provisioning_claim_submissions_update AFTER UPDATE ON provisioning_claim_submissions
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_provisioning_claim_submissions_delete AFTER DELETE ON provisioning_claim_submissions
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_verified_grant_references_insert AFTER INSERT ON verified_grant_references
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_verified_grant_references_update AFTER UPDATE ON verified_grant_references
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_verified_grant_references_delete AFTER DELETE ON verified_grant_references
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_installation_key_reference_insert AFTER INSERT ON installation_key_reference
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_installation_key_reference_update AFTER UPDATE ON installation_key_reference
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_provisioning_candidates_insert AFTER INSERT ON provisioning_candidates
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_provisioning_candidates_update AFTER UPDATE ON provisioning_candidates
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_auth_revocation_state_update AFTER UPDATE OF revoked_at ON auth_revocation_state
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;
CREATE TRIGGER evidence_auth_revocation_state_delete AFTER DELETE ON auth_revocation_state
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) SELECT creator_account_id FROM pairing_heads WHERE 1 ON CONFLICT DO NOTHING; END;

CREATE TRIGGER evidence_pin_update AFTER UPDATE OF confirmation_principal_id, confirmation_session_id,
    pairing_digest, principal_id, agent_installation_id, companion_organization_id, companion_installation_key_id,
    companion_installation_key_jkt, external_issuer, external_subject ON agent_pairings
BEGIN INSERT INTO pending_pairing_progress(creator_account_id) VALUES (NEW.creator_account_id) ON CONFLICT DO NOTHING; END;
