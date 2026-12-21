Source: [receiver_execution_scopes.py](../../../../../../control-plane-kit-operations/src/control_plane_kit_operations/postgres/receiver_execution_scopes.py).
Maintain this companion alongside its source.

This existing complete-history owner can accept the active configuration
reader. Its graph, plan, event, action, scope and acceptance validators remain
authoritative while bounded transport joins one logical command budget.
Candidates and transaction guard probes also charge that reader. Without an
active configuration command, the original transport ledger remains unchanged.
Length probes, sentinels, complete membership and exact immutable cache keys
are retained; no fresh mutable authority is inferred from retained history.

Receiver scope evidence joins the active configuration reader when invoked by
advancement. Repeated prepare/finish reads retain their actual costs in the
same command ledger; a fresh storage instance does not reset accounting.

## Evidence accounting in #2174

Candidate discovery intersects its native candidate cardinality with the remaining transport bytes and the shared accounted-byte allowance. A full shortened prefix refuses before deduplication so a partial candidate list cannot authorize execution.

Candidate discovery permits up to 4,096 candidates. A receiver lookup has its own 16 MiB returned-value limit. When it joins a command, it also reserves against that command’s remaining 40 MiB accounted-byte allowance.

## Cancelled runs in #2210

After an approved observation changes the worker, a cancellation still needs
the original worker sequence to identify retained work. Reconstruct that
sequence under the same lifecycle guard. The nested store reads use the
receiver's remaining byte allowance. A refusal yields `capacity` with no
partial request list. A valid cancellation after dispatch still identifies
the conflicting request and run.
