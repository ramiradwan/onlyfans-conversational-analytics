UPDATE nlp_erasure_state
SET cursor = '[]', record_cursor = ''
WHERE phase = 'complete' AND (cursor <> '[]' OR record_cursor <> '');
