CREATE INDEX projection_message_analysis_conversation
    ON projection_message_analysis (creator_account_id, projection_slot, conversation_id);
CREATE INDEX projection_lpg_nodes_conversation
    ON projection_lpg_nodes (creator_account_id, projection_slot, conversation_id);
CREATE INDEX projection_lpg_edges_conversation
    ON projection_lpg_edges (creator_account_id, projection_slot, conversation_id);
CREATE INDEX projection_messages_account_time
    ON projection_messages (creator_account_id, projection_slot, sent_at);
