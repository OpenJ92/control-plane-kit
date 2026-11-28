Source: [plan_derivation.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/plan_derivation.py).
Maintain this companion alongside its source.

#2088 adds `MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1`, dispatched only to the new pure Core
entrypoint. `HttpVerificationPlanningIntent.AUTHENTICATED_SAMPLES` is caller intent,
not a raw profile override. The existing strict version1 stored envelope carries
the new closed profile without a schema migration. Old and absent profiles keep
their exact derivation. Recording the profile grants no execution authority.
One shared action-evidence predicate enforces exact sample intent/profile
congruence for both public result construction and persisted replay. Legacy
profiles cannot carry sample intent and the sample profile cannot omit it.

This pure Operations module declares which interpretation defines a stored plan.
`PlanDerivationProfile.STRUCTURAL_V1` calls Core's existing structural compiler on
`transition.diff`; `MANAGEMENT_GRAPH_PAIR_V1` calls Core's accepted compiler on
`transition.current` and `transition.desired`. Historical absence (`None`) has
explicit structural meaning. Selection happens before compilation; there is no
comparison-driven fallback. The existing `Deploy` language owns classification.

`MANAGED_UPDATE_V1` calls Core's closed managed-update compiler on the same two
validated graph values. It is a distinct stored semantic identity for A -> B and
B -> C update ordering; it does not change `MANAGEMENT_GRAPH_PAIR_V1`, structural
or absent-profile meaning. The profile alone grants no planning or execution
admission. Runtime-management guards enforce its registered-product eligibility
and canonical recorded plan independently.

`RETAINED_IMAGE_INGRESS_V1` calls the separate Core retained-image ingress
compiler. Only fresh nonempty eligible image preparation selects it; historical
V1 records continue to dispatch to V1. This identity uses the same strict v1
envelope, with no new Core wire shape or database migration. Workers/readers must
understand the new enum before new-profile actions are admitted: older binaries
reject it, and rewriting old/new profile markers is not rollback.

Typed APIs require the exact closed enum or historical None. Wire/action values
require plain declared strings. Action key presence matters: only absent record
profile plus an absent action key is legacy. Explicit null, unequal markers or
one-sided presence fail even when the compiled plans would be equal.

Legacy stored wire remains the exact bare Core activity-plan descriptor. Explicit
profiles use the Operations-owned envelope:

```json
{
  "schema": "control-plane-kit.operations.activity-plan-record",
  "version": 1,
  "derivation_profile": "structural-v1",
  "plan": {"schema": "control-plane-kit.activity-plan", "version": 1, "activities": []}
}
```

Schema, version, fields and profile are closed; boolean versions and nested
envelopes are invalid. The unchanged Core codec owns the nested plan. Unknown or
malformed envelope data never retries legacy decoding. Known malformed values
become fixed `PlanDerivationError` outside the parser exception context; unrelated
failures retain their identity. No candidate values enter the error message.

This module imports only Core and the existing pure Operations transition
language. It does not import records, stores, effects, credentials or providers.
The profile records semantics, not execution authority, freshness or authenticated
history. Matching independent record/action evidence detects inconsistency; it
does not prevent coordinated rewriting of all durable evidence.

New readers understand legacy and profiled records. Old readers reject the new
envelope, including empty plans. Reader support must precede profiled writes;
old-reader rollback after those writes requires separate reviewed work. Removing
markers or rewriting historical rows is not rollback. No schema change, backfill,
reset or live rollout occurs here. Historical #1837 introduced the structural
profile; current fresh selection belongs to runtime-management admission.
#2089 adds a distinct managed SQL+HTTP intent/profile. The caller value is
`managed_verification=authenticated-local-postgres-and-http`, stored profile
`managed-sql-http-bootstrap-v1`; mixed/missing/mismatched markers refuse.
Omitted and existing HTTP-only descriptors/fingerprints/replay stay unchanged.
The initial plumbing checkpoint preserves SQL review and refuses execution
until the qualified normal original-Wait arm is connected; it is not a release.

The stored `retained-image-declared-checks-v1` profile replays the retained-image compiler against the recorded pair of graphs. This preserves the check ordering selected when the plan was prepared.
