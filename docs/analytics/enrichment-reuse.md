# Reuse verified analyzer results

> Historical design. [Message analysis rows](../adr/0061-analysis-rows-that-follow-the-messages.md) replaced this storage path. See [continuous processing](continuous-processing.md) for current behavior and tests.

A build can reuse a predecessor's typed analyzer output after checking its publication, stored facts, analyzer identities, and input policies. The message and the declared context must agree with the canonical inputs. An ordinal change affects the emitted graph and metrics. It does not by itself change an analyzer's input.

A version or configuration change invalidates the affected output when the previous input policies can still be established. If the previous configuration cannot be established, the build recomputes. An analyzer with no declared input policy always runs on inputs in a rebuilt conversation. Full rebuilds provide an independent reference.

A retained fact can supply metrics and canonical digest fields without constructing a public message. Requesting the complete projection constructs those models from the verified selected facts. Run `python -m pytest tests/test_enrichment_reuse.py tests/test_enrichment_cache_contract.py tests/test_enrichment_input_batches.py tests/test_append_materialization_work.py`.
