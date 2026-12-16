Source: [planning.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/planning.py).
Maintain this companion alongside its source.

#2088 adds keyword-only `http_verification_intent=HttpVerificationPlanningIntent.AUTHENTICATED_SAMPLES`
to RequestActivityPlan. Omission adds no descriptor/action field and preserves the
old fingerprint and fresh/update selector. Explicit intent selects only the
closed sample-bootstrap profile, never falls back, and is retained with the action.
Replay returns before fresh selection and verifies intent/action/profile congruence
using the original stored interpretation. An unsupported explicit graph produces
review/refusal, not implicit old-profile execution. No schema or retained rewrite.

#1977 binds an already canonical retained verifier-refresh plan to the current
owner-selected public families before plan/action IDs or writes. All declared
families must match full current public identities. The helper is not a new
profile or graph classifier. Historical plan replay returns before fresh
authority selection; stale desired bytes are refused rather than regenerated.

Public explicit secret selection (#1989): `SetDesiredGraph` carries immutable
canonical `explicit_secret_choices` and authenticated `actor_scopes`.
`DesiredGraphCommandService(..., secret_metadata_reader=...)` privately reuses
GraphAuthoring's preparation owner; it never calls that owner's graph writer.
A short initial transaction returns original action replay before metadata.
Fresh metadata is read outside all UoWs. The owner-bound final UoW checks the
captured session/idempotency coordinate and original intent before lookup, then
rechecks a concurrent winner before fresh lineage/authority fences. Only the
matching one-use preparation can reach the existing atomic graph, projection,
receiver, action and pointer writes. No-choice edits retain one transaction.

Canonical explicit choices enter durable intent; scopes remain fresh authority,
not historical intent. Replay reconstructs exact explicit/carry-forward material
from the original lineage and immutable documents without current metadata.
Preparation failure rolls back/no-ops durable publication; it does not authorize
provider mutation or automatic retry. Tests in PublicSecretSelectionCommandTests
exercise outside-UoW IO, exact replay, changed choice, current revocation,
concurrent winner and action-key substitution, alongside existing planning laws.

`SetDesiredGraph.proposed_graph_id` optionally supplies a new immutable authored
graph name. It is validated under the shared public graph-reference law, then
included in the command descriptor and full graph-bearing intent fingerprint
only when present. Omission preserves historical descriptor/fingerprint bytes.
The service resolves action replay before choosing the supplied name or calling
the existing allocator. Workspace/session/product admission and pointer fences
still precede the immutable INSERT. Graph, projection, pointer and action share
the caller-owned transaction; a collision rolls back with fixed refusal and
never adopts an existing graph. No new reservation, schema or effect is added.
`test_planning_commands.py` covers persistence, legacy bytes, replay, fresh and
concurrent collision, detached error chains and unrelated late-action failure.

The planning command validates pinned base and desired projections and explicitly
selects the management-graph-pair-v1 profile inside the caller-owned unit of work.
Fresh commands then apply the separate runtime-management planning policy before secret-delivery
admission, plan persistence, or action persistence. Unsupported material raises
a fixed `InvalidOperationCommand`; rollback leaves no new plan/action rows.
The policy receives the workspace's active product registrations and checks
each node's exact normalized reference against its matched registered management
projection (transit and complete SDK surfaces). For nonempty plans, nodes carrying
transit or SDK surfaces require a management selection in their runtime on the
same side. Omitted or changed declarations
cannot hide behind a faithful sibling. Malformed product references are refused
independently of catalog contents, before the canonical-empty exception.
Equal or name-only managed graph pairs retain their compiler-proven empty plan.

The closed `managed-update-v1` profile is selected only after the pure admission
owner identifies the bounded one-node add/remove candidate and proves its exact
registered material. A recognizable but incomplete candidate is refused rather
than downgraded. Updates outside that candidate family keep the established
`management-graph-pair-v1` derivation and remain subject to its existing planning
and execution guards; profile selection does not reinterpret or broaden their
execution authority.

Complete selected pairs may persist ready plans or Core's explanatory review
plans. Missing gateway readiness and selected variable-only material do not gain
invented observation or variable effects. A real graph-valid dependency cycle
raises Core's `InvalidActivityPlan`; only the fresh derivation call maps this to
fixed `ActivityPlanningGraphInvalid("persisted graph pair cannot produce an activity plan")`
outside the exception context. It creates no plan/action/event/observation rows.
Unexpected exceptions retain their identity, and historical derivation keeps its
existing error semantics.

Fresh plan and action records carry the same explicit profile. Profile selection
is internal service policy, not a command option. Request descriptors and intent
fingerprints remain unchanged so retries can still reach their original history.

Historical `_activity_plan_replay` verifies exact record/action profile presence
before decoding the pinned pair and selecting its declared derivation. Both
absent means legacy structural interpretation; null, unknown or unequal markers
fail even on equal-output plans. Stored explicit graph-pair profiles use Core's
graph-pair compiler, independently of current fresh policy. Result congruence
uses the same dispatcher and binding. Malformed stored envelope errors become
fixed replay conflicts without parser cause/context; unrelated failures retain
their existing semantics. Result descriptors expose only explicit profiles.

Replay reproduces its recorded pair and plan without applying new-command
admission or allocating plan/action/event records. This preserves old truthful history while the
execution coordinator separately refuses unsupported new effects. The policy
does not add schema, provider access, transaction commits, or approval powers.
`test_planning_transition_replay.py` protects the graph pair boundary, no-op,
no-persistence refusal, and exact nonempty historical replay. Recorded graph
references remain internal durable coordinates; rejection text contains none.

No existing row or uncertain attempt is rewritten. The history store owns the
strict legacy/envelope representation. Fresh managed planning now exists;
transport adoption remains separate work. The closed profile's prior reader
upgrade/downgrade requirements still apply before any rollout.

Preparing a retained-image plan checks for pull authority scoped to the successor image. An active match puts the replacement outside this profile. Registrations for unrelated repositories do not affect the plan.

## First management binding · Servers #471

For a runnable first management edge, check both registered replacement
images for pull permissions that the execution path cannot honor. Reject the
plan before the first workload can be changed.
