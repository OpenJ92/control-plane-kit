Source: [configuration_evidence.py](../../../../../../control-plane-kit-operations/src/control_plane_kit_operations/postgres/configuration_evidence.py).
Maintain this companion alongside its source.

#1923 adds original configuration provenance inside Operations. Bounded owner-declared SQL transport, outstanding reservations and UoW-local evidence caches.

The first-start owner rederives selected material under the existing lifecycle lock before IDs or writes. Exact original replay reads retained intent and protective claims without selecting current catalogs. Public evidence states are complete, unavailable, or capacity; none authorize dispatch, reuse, acceptance, deletion, or release.

Transport reservations include statements, scalar markers, returned values and relational identities. Failed reads retain their reservation. Caches stay within one UoW; command accounting can span the coordinator and nested start while fresh mutable authority is reread.

B1 source integration is implemented. The full owning Docker gate and independent whole-B1 review remain pending. B2 current-use evidence and provider behavior are outside this module's authority.

#1931 source checkpoint (unvalidated): D1 adds `_joined_read`: active owner accounting and connection/context are preserved while one read/cache is installed and restored. Standalone point reads retain their own composed context. A nested completion proof never replaces an active fold ledger or erases accumulated charges.

## #1993 shared record policy

The length probe accounts for the remaining command-wide records and weighted
bytes, the owner's query bound, and a separate 8,192-identity ceiling per
PostgreSQL statement. Each joined identity counts toward that ceiling. A full
shortened prefix cannot prove completeness. A per-query refusal can leave
room for a later small read on the same ledger.
