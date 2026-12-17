# Store selected conversation facts

Built-in generations select ordered, immutable analysis blocks. A block binds the generation's account, the conversation, and the stored message facts. Its count and encoded size are checked independently. Unchanged blocks can be selected again while another generation still references them.

[Selected analysis storage](shared-graph-storage.md) describes the active format and upgrade. [ADR 0035](../adr/0035-paged-conversation-reuse.md) records the historical page format retired by migration 0043.
