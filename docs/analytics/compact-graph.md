# Build the logical graph from analysis facts

> Historical design. [Message analysis rows](../adr/0061-analysis-rows-that-follow-the-messages.md) replaced this storage path. See [continuous processing](continuous-processing.md) for current behavior and tests.

A built-in SQLite candidate derives selected message facts, conversation metrics, and the graph digest from the canonical snapshot. It uses the public constructors to hash logical records without constructing public nodes and edges. The typed reader reconstructs those records when requested. A caller-provided graph uses the owned tables and their normal validation.

Candidate and verifier hashing process ordered identity ranges. Each has a record budget, and a range that exceeds it is divided before retrying. Selected blocks contain up to 256 messages and 1 MiB of facts.

Run `python -m pytest tests/test_analysis_facts.py tests/test_graph_logical_records.py tests/test_graph_store_contract.py tests/test_bounded_publication.py`. The fixed fixture compares complete artifacts and bounded reads against the caller-owned layout. See [selected analysis storage](shared-graph-storage.md) for verification and upgrade behavior.
