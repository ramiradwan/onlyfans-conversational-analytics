-- Earlier publications could discard message locations. A reader behind the
-- last such publication in this epoch must rebuild from the source.
-- Older schemas could also leave marks ahead of a rewound account.
DELETE FROM canonical_revision_marks AS m
WHERE m.revision > (SELECT canonical_revision FROM account_heads WHERE creator_account_id=m.creator_account_id)
   OR m.revision < (
    SELECT c.revision FROM canonical_consumed_locations c
    JOIN canonical_change_epochs e USING (creator_account_id,epoch)
    WHERE c.creator_account_id=m.creator_account_id
);

DROP TRIGGER canonical_consumed_locations_note;
DROP TRIGGER canonical_change_consume_locations;
DROP TRIGGER canonical_revision_mark_rename;
DROP TRIGGER canonical_revision_mark_delete;
DROP TABLE canonical_consumed_locations;

-- A new epoch invalidates every earlier mark. Preserve the new head regardless
-- of trigger order. On deletion there is no head, so every mark goes.
CREATE TRIGGER canonical_change_reset_marks AFTER UPDATE OF epoch ON canonical_change_epochs
BEGIN
    DELETE FROM canonical_revision_marks WHERE creator_account_id=NEW.creator_account_id
        AND revision IS NOT (SELECT canonical_revision FROM account_heads WHERE creator_account_id=NEW.creator_account_id);
END;

-- Seek straight to the oldest locations, skipping chat stamps.
DROP INDEX canonical_change_locations;

CREATE INDEX canonical_change_locations
    ON canonical_change_record(creator_account_id,revision)
    WHERE pending_from IS NULL AND locator!='';
