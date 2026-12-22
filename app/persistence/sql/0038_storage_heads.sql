CREATE INDEX vault_outstanding ON managed_deletion_operations(creator_account_id, requested_at DESC)
    WHERE status!='complete';
CREATE INDEX vault_reseed ON projection_work(creator_account_id, created_at, work_id DESC)
    WHERE work_kind='reseed' AND conversation_id IS NULL;
