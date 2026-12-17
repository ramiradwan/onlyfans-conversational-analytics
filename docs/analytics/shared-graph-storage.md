# Selected analysis storage

Built-in SQLite generations store typed analysis facts. Selected blocks bind the account, conversation, participant, source inputs, and order. The logical graph reader reconstructs public nodes and edges from those facts. The owned graph tables serve caller-provided artifacts.

The full verifier checks block bytes, selection coverage, lookup routes, endpoint closure, metrics, and projection and graph digests. Both SQLite startup checks run before reconciliation. Summary and question preparation can share the verified startup binding while the canonical identity, completed publication witness, file and content stamp, and retention window agree.

Migration 0043 removes superseded storage and retires the dependent built-in generations. It keeps analysis-layout generations and caller-owned graphs. Optional references in the dropped tables are removed with those tables. Accounts missing a served built-in generation rebuild from authorized canonical data through normal scheduler admission when the source is available.

Both standalone and paired projection restore match the original backup manifest, retire the superseded data on the staged copy, and verify surviving generations before publication. Paired restore also checks the surviving projections against canonical account and message membership and source retention. Migration 0043 keeps compatible saved findings and choices during rebuild. Earlier migration rules still apply, including the report reset in migration 0039 for version 38 stores.

Run `python -m pytest tests/test_analysis_facts.py tests/test_graph_store_contract.py tests/test_projection_backup_restore_retention.py tests/test_integrity_upgrade_lifecycle.py`.
