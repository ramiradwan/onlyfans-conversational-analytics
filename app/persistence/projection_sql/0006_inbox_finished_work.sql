-- An update replays what its slot has not applied. projection_accounts.projected_revision tells where that starts.
DROP TABLE projection_work_applied;

-- Readers compare the views of one process, so a migrated store has no reader for earlier changes.
DELETE FROM projection_change_log;
