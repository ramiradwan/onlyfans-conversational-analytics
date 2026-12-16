CREATE TRIGGER analytics_change_receipt_state AFTER UPDATE OF state ON text_analysis_intents
WHEN NEW.state IS NOT OLD.state AND NEW.authority_kind='license'
 AND (OLD.state IN ('committed','failed','result_deleted') OR NEW.state IN ('committed','failed','result_deleted'))
 AND NOT EXISTS(SELECT 1 FROM knowledge_retiring WHERE job_id=NEW.job_id)
BEGIN
 INSERT INTO analytics_change_requests
 SELECT creator_account_id,'message',message_id,2,OLD.state='committed' FROM knowledge_sources WHERE job_id=NEW.job_id
 UNION
 SELECT creator_account_id,'message',message_id,2,OLD.state='committed' FROM knowledge_results WHERE job_id=NEW.job_id;
END;

UPDATE analytics_change_limits SET tracking_sha256='6e5db0bd55513ae6b56a71128c0e6c47faf3695ad262a123ec17888a2f4d035f'
 WHERE singleton=1;
