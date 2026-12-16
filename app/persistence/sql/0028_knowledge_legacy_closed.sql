CREATE TRIGGER knowledge_legacy_closed BEFORE INSERT ON knowledge_contributions
BEGIN SELECT RAISE(ABORT,'knowledge_legacy_closed'); END;
