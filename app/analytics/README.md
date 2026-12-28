# Analytics

The canonical store owns the messages. The encrypted analytics store holds per-message results, totals and saved reports. The inbox has its own read model.

## Live reads

- `runtime.py` starts the follower and connects it to the message store, local authorization and the scheduler. Opening a store or recovering an earlier selection grants no permission to run an analysis.
- `message_analysis/` follows committed changes, maintains totals and compares both files before serving a result. See [continuous processing](../../docs/analytics/continuous-processing.md).
- `enrichment.py` and `analyzers.py` implement the sentiment, topic, entity and engagement interfaces. `metrics.py` calculates conversation and account metrics.
- `query_service.py` executes [bounded questions](../../docs/analytics/questions.md). The [endpoints](../../docs/analytics/question-endpoints.md) return the evidence that supports an answer. [Source evidence](../../docs/analytics/evidence.md) describes how to look up that evidence again.
- `nlp_report_maintenance.py` updates saved reports separately. [Local analysis](../../docs/analytics/local-analysis.md) describes the model and package limits.

## Offline graph

The [rebuild command](rebuild.md) reads one snapshot without changing the source file. `graph_export.py` computes the metrics, builds the relationship graph and validates the document. The graph uses opaque references and derived properties. It contains no message bodies. The command does not change what a live reader sees.

## Related

- [Brain](../README.md)
- [Storage decision](../../docs/adr/0061-analysis-rows-that-follow-the-messages.md)
- [Testing](../../docs/testing.md)
