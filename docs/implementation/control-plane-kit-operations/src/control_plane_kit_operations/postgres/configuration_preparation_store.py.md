Source: [configuration_preparation_store.py](../../../../../../control-plane-kit-operations/src/control_plane_kit_operations/postgres/configuration_preparation_store.py).
Maintain this companion alongside its source.

#2072 shares the pure accepted-activity material-node selector with runtime
projection. For native connector-connected observation it validates the pinned
graph pair, selected graph and connector runtime, then reaches the existing
accounted point reads for that connector's ingress resource, authority and
generated token reference. Previously the ordinary node-only selector returned
before those reads. Guard, plan verification, evidence ledger, ownership checks
and caller transaction remain unchanged. This reads stored reference/version
metadata, not secret values; signed observations still select no node material.

#1977 checks current verifier-refresh authority in fresh `_material`, both for
the optimistic coordinator proposal and the start owner's locked rederivation.
The shared selector holds ordered purpose locks until that caller's UoW ends;
drift after proposal therefore refuses before replacement attempt/provenance
writes. Only the selected retained Reconcile with changed wrapper verifiers
reads key authority. Original replay, ordinary content/image/selection updates,
other activities and teardown do not acquire new refresh key reads. Existing
configuration evidence accounting and limits are unchanged; the separately
bounded key-owner reads are not claimed as a newly measured global bound.

#1923 adds original configuration provenance inside Operations. Own original configuration refs and protective claims inside the existing first-start transaction.

The first-start owner rederives selected material under the existing lifecycle lock before IDs or writes. Exact original replay reads retained intent and protective claims without selecting current catalogs. Public evidence states are complete, unavailable, or capacity; none authorize dispatch, reuse, acceptance, deletion, or release.

Transport reservations include statements, scalar markers, returned values and relational identities. Failed reads retain their reservation. Caches stay within one UoW; command accounting can span the coordinator and nested start while fresh mutable authority is reread.

B1's accepted integration is the baseline. B2's initial exact accepted-ref reuse
connection passed independent review and focused validation: 48 whole passes in
the mixed 51-test gate, then five corrected/control tests plus compilation/import.
The mixed result and fixture corrections remain separate evidence.

The future read reservation keeps the full 8,192-byte outcome domain. Per ref,
192 KiB includes an 80,032-byte compact-source fetch, a 32,768-byte ref row,
480-byte claim coordinates, the 8,192-byte outcome, two 16,384-byte event bodies,
and eight 2,048-byte ancillary coordinates (170,624 value bytes). The reserved
24 relational identities, 384 scalar markers and 24 statements add 15,360
accounted bytes, leaving 10,624 bytes of slack in that per-ref allowance. These
are conservative limits, not a claim that all maxima are fetched on every read.
The separate 3 MiB snapshot plus 512 KiB plan allowance includes 264 additional
relational identities; its row cost is deducted from available value bytes.
The current command's already-used footprint is added without resetting it.
Any later consumer must still obey the global 40 MiB accounted-byte limit;
preparation grants no cleanup authority.

B2's advancement evidence scope roots the existing command ledger before the
first locator read and includes original replay. It translates closed capacity
or unavailable failures after the handler into bounded advancement conflict;
there is no connection wrapper, independent commit or acceptance authority.

B2 extracts the existing pure complete ref/claim material check as `_decode_ref`.
The existing `_decode` still performs the original compact source proof afterward;
its result and callers retain their contract. Acceptance can validate complete
manifest material before selecting source provenance work.

Both optimistic and under-lock proposal paths verify authoritative current/base
agreement and complete manifest for every fresh configuration start, including a never-used node.
Only both original streams absent plus verified empty E7 origin can provide
genesis authority. Existing configured nodes additionally prove requested
source/direct birth; one pure selector compares full desired
material with complete accepted refs before fingerprinting. Exact replay remains
before this fresh selection path. The reviewed universal entrance passed its
46-test consumer/regression gate plus compilation/import.

The recurrence connection now discovers complete same-runtime node history using
the existing workspace/runtime/node slot-index prefix and a 257 sentinel, before
any source joins or grouping. It includes historical artifact IDs omitted from
the desired selection. The locked owner groups bounded candidates by allocation,
requires exact agreement with complete reciprocal allocation evidence, and proves
each historical use against its OWN original accepted material and direct success.
Unknown/unaccepted/uncertain neighbors remain refused. Every actual repeat query
is charged; no candidate set or live guard crosses UoWs.

After historical node removal, a fresh proposal requires a complete accepted Q
and exact current/base graph/projection agreement with the node absent. A new
allocation must be distinct from every historical allocation and self-birth under
the new attempt. Later reuse selects only the exact current allocation/direct
root; older accepted allocations remain protected without being reselected.
Four recurrence targets reached causal missing-birth red after genuine accepted
removal. The reviewed source then passed all 20 selected recurrence, reuse,
preparation, coordinator replay and carry tests plus compilation/import.
Two focused renamed-artifact targets passed validation in that same recurrence
fixture: accepted departure permits a new renamed birth with old claims retained;
a genuine successful-but-unaccepted predecessor cannot hide behind entirely
different desired artifact IDs. No additional fixture chain or production change
is introduced. The first gate passed ten prior tests but hit two catalog-identity
setup errors. A distinct new test-product identity preserved the catalog policy;
the two-test retry and compilation/import passed. Those earlier setup errors do
not earn renamed-history evidence.

All historical node claims and proposed new keys count toward 256 for the logical
set; 64 is enforced separately per exact allocation, including the proposed claim
on a reused allocation. The shared ledger and future envelope also apply. Exact root links
come only from this proof and are bound to the identical store-issued start value.
Insertion adds a nonbirth ref and reciprocal claim for each reuse; all previous
claims remain protective. No new lock, independent transaction or provider call
is introduced. Allocation proof caches stay inside the same UoW and count actual
repeat queries. Current observations alone never authorize release or cleanup.

The positive B1 preparation fixture now uses real creation and namespaced approved
runtime execution/acceptance before its original configuration run. A 12-test gate
passed 11 whole tests; four corrupt-current subcases exposed the no-history
shortcut's missing authority, while the pointer/base control already refused.
The source now removes that shortcut; all six converted-fixture consumer classes
plus recurrence/reuse passed (46 tests, compilation/import). One psycopg unclosed
connection ResourceWarning remains an unattributed cleanup diagnostic. Three
isolated E7 targets passed after a one-line discarded context-template correction:
real empty creation, one approved
runtime-to-node plan, correlated simulated runtime success without advancement,
then positive first birth or missing/corrupt initialization refusal before time,
IDs or writes, retaining complete runtime outcomes; compilation/import passed.
The earlier three setup errors do not earn retroactive behavioral credit. Same-node
changed-material replacement, cross-runtime movement and configuration-free
successor safety are not established by this same-runtime recurrence slice.

The finite B2 capacity slice passed independent review. A compact one-node,
one-artifact producer accepted 64 genuine uses; use 65 hit the production
per-reference claim limit at guarded start, without IDs, provider dispatch or
mutation. Cold current/allocation reads, direct birth and original replay worked
with all64 claims retained. The three-test gate and compilation/import passed.

The remaining capacity evidence is layered: isolated local tests of unchanged
snapshot/cold-consumer/publication-envelope arithmetic, defensive node/manifest
257 sentinels over explicitly invalid retained history with constraints enabled,
and a labeled failure after real owner preflight proving pre-CAS refusal. Six
whole tests passed in the mixed seven-test gate. The extra known-birth optimizer
assertion was withdrawn after its actual allocation-index/is_birth-filter plan;
the corrected seven required lookup paths passed an index-only retry with
compilation/import. These witnesses do not establish naturally reachable
cold-budget exhaustion or promise an optimizer plan/latency bound.

PR #2010 explicitly supersedes the selected-plan acceptance method above, with
the user's approval recorded in the [criterion revision and replacement plan](https://github.com/OpenJ92/control-plane-kit/pull/2010#issuecomment-6271954268).
Acceptance now combines real-owner behavior (exact scope and reciprocal identity,
complete provenance, returned-evidence limits, closed refusal and unchanged truth)
with the exact PostgreSQL schema/index contract. The genuine current/use/allocation
read and reconciliation positive remains. Added regression cases distinguish each
reciprocal identity coordinate and configuration-index prefix/predicate drift.
They strengthen existing laws; they do not establish new production behavior.

Chosen index paths, join algorithms, and full-query index eligibility are no longer
required evidence for this slice. A semantically correct but expensive or
nonsargable query can escape these checks. This is an explicitly accepted evidence
limit, not equivalent proof of the previous plan assertions; workload performance
investigation is deferred and adds no #2010 acceptance gate. No production SQL,
schema, budgets, or transaction boundaries change. The unsuccessful `b80b4af5`
fixture-ANALYZE experiment is removed, with its failed evidence retained in the
[review record](https://github.com/OpenJ92/control-plane-kit/pull/2010#issuecomment-6268693915).

Two final concurrency targets reuse this accepted history: distinct-key
advancement must have one complete winner; a separate failed-run compensation
binding replay must hold only its own attempts, block on advancement's workspace,
then refuse changed lineage without IDs or SQL mutation. Live leases and normal
admission/lifecycle/compensation owners supply the setup. No raw pointer, lease,
status or accepted-history mutation is used. The initial seven-test gate passed
five existing controls but both new targets hit a command-field assertion typo.
The two-line correction uses `expected_desired_graph_revision`; the two-target
retry passed in 22.163s plus compilation/import, with exit0 and exact cleanup.
The original errors and corrected evidence remain distinct on PR #1926. Final
whole-package and locked-baseline integration results are tracked there.

D2A #1934 changes discovery to independently bounded refs and claims at both the
allocation (65 sentinel) and node (257 sentinel) entrances. Each side and its
distinct union must fit the unchanged 64/256 limits before decoding. Fresh
point reads validate reciprocal identity and scope, immutable source and direct
root; immutable caches never replace those current pairing reads. The root uses
the existing unique workspace/allocation birth entrance independently of set
membership, without traversing a predecessor chain or granting reuse permission.

The shared historical/acceptance/completion projection remains exactly 19 cells;
its validity predicate additionally requires matching claim runtime and node.
The ordinary start path consumes the private protective value, retaining its
accepted-success checks, lifecycle/lock order, future reservation and ID/write
boundary. Both indexed probes and all repeated paired/source reads use the same
ledger. All current claims remain protective; no closure, release or cleanup
execution is added. The stronger paired schema changes are empty-install-only;
current drift is refused without migration, repair, reset or backfill.

## Retained image profile continuation

Both managed-update-v1 and retained-image-ingress-v1 are explicit retained
continuations: base receiver origins must already be accepted; newly introduced
desired receivers must still be pending. The original-plan SQL reader recognizes
the new identity only in the existing version-1 envelope. Cleanup versions and
all original configuration-instance/source joins are unchanged.

This changes application query recognition, not a database enum/check or schema.
Existing JSONB plan rows are not rewritten. New-profile readers/workers must be
available before admitting new records; an older binary cannot resume them by
rewriting the profile. Caller-owned transaction, ledger, lock, retry and
uncertainty boundaries remain unchanged.

A retained-image replacement reuses the accepted configuration allocations. Preparation matches their source request to the prior runtime dispatch and its registration. Configuration and secret installation receipts must identify the same incumbent. The resulting intent carries the predecessor commitment for Docker to verify.

For a same-image configuration replacement, preparation verifies the accepted incumbent and carries forward each existing file allocation. It derives one new allocation for the added slot in the approved revision. The prepared request identifies both versions when a protected file changes. Execution needs current authority for each lookup. A completed replacement can advance Current after its declared checks and accepted installation evidence have been recorded.

## First management binding · Servers #471

For an approved first binding the zero-file side needs a proven original start
from the accepted installation bundle. The gateway uses the existing slot proof.
Both replacements require an admitted, returned dispatch under the selected
runtime registration. Preparation repeats under the existing lock before start.
