Source: [records.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/records.py).
Maintain this companion alongside its source.

`ActivityPlanRecord.derivation_profile` is an optional, keyword-only closed
`PlanDerivationProfile`. None represents legacy absence. Existing positional
constructors retain their meaning; strings and booleans cannot impersonate the
typed profile. Current planning services explicitly choose a profile instead of
relying on this compatibility default.

The field declares reproducible semantics for the existing pinned graph pair.
It does not replace graph lineage, plan identity, action evidence, status or
approval. Stores retain its presence; planning results and replay bind it to
the corresponding planning action before deriving a canonical plan. No existing
record, graph, action or uncertain attempt is rewritten.

## #2174 observed evidence reads

Optional `ExecutionEvidenceReads` uses existing receipt result/diagnostic persistence. The execution owner selects real activity attribution and seals completed or partial samples; replay preserves the retained sample. Legacy omission stays unknown. See [measurement contract](execution_read_measurement.py.md) for counting scope, payload fitting and the explicit old-reader rollback limitation. No schema or transaction-ownership change.
