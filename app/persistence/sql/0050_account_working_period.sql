-- A missing policy must not lengthen an existing account's working period.
ALTER TABLE archive_policies ADD COLUMN working_days INTEGER NOT NULL DEFAULT 30
    CHECK (working_days IN (30, 90));

-- Only account creation grants the longer period for monthly comparisons.
DROP TRIGGER archive_policy_default_on_account;
CREATE TRIGGER archive_policy_default_on_account
AFTER INSERT ON account_heads
BEGIN
    INSERT OR IGNORE INTO archive_policies(creator_account_id, updated_at, working_days)
    VALUES (NEW.creator_account_id, NEW.updated_at, 90);
END;
