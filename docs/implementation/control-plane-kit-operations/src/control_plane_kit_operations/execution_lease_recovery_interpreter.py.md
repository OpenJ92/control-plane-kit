Source: [execution_lease_recovery_interpreter.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/execution_lease_recovery_interpreter.py).
Maintain this companion alongside its source.

Renewal/takeover retains its existing approval/journal owner and fence/eligibility laws. Receiver validation is separate; final approval and receiver rereads use the newly persisted request before commit. Gateway parent/child association depends on original receipts, not mutable rotation progress. Exact replay stays before fresh permission, and evidence-only abandonment does not gain lifecycle L or dispatch authority.

No schema, provider, public token or caller bypass is introduced. These changes
remain unvalidated until the released owning Operations Docker gate passes.

## Worker history in #2210

At a health observation restart, the approved successor can change the worker
between two ordinary renewals. Reconstruct each change at its journal position.
The prior owner must match the previous claim and every generation must be
consecutive. A failed signed read establishes who performed it. Only a verified
success can cover the earlier unresolved attempt for a running renewal. Check
outstanding invocations independently, even on a covered attempt.

For an ingress allocation, check the provider result, resource ownership and
exact custody registration against the original invocation. Only the terminal
event of that allocation is covered. Replay uses the journal prefix at the
original decision so later work cannot legitimize an invalid checkpoint.
