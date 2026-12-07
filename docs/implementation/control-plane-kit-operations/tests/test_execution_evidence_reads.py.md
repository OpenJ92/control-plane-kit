# Actual evidence read laws

The focused tests exercise the real evidence reader for actual row transport, repeated reads, malformed fetched rows, uncertain fetches and bounded attribution. Small cursor fixtures test transport instrumentation only; they do not emulate durable semantics. Real PostgreSQL coordinator fixtures prove measurement completion, replay stability, partial acknowledged failure and absence of external effects on that failure. Existing payload capacity is protected by fitting the optional sample or leaving it unknown.

Target red: six explicit missing-measurement assertions. Three unrelated collection errors came from the concurrently removed old cap import; they earned no target credit and were corrected by the projection owner before green. Additional partial-persistence coverage was added during implementation.
