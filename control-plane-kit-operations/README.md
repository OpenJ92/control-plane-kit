# control-plane-kit-operations

`control-plane-kit-operations` is the durable application layer of Control Plane
Kit. It interprets the pure contracts from `control-plane-kit-core` through
Postgres-backed command services, read models, approval and lifecycle workflows,
and an execution coordinator.

It is not a hosted API process and it does not contain concrete Docker,
Cloudflare, or secret-provider SDKs. `cpk-server` composes these services behind
HTTP and MCP; external interpreters perform runtime IO.

The shared configuration-evidence reader allows 40 MiB of accounted evidence per
command. PostgreSQL readers check the remaining bytes before fetching rows.
Receiver lookups also have a 16 MiB returned-value limit. A command can read
more than 8,192 rows within these limits.

The Run Graph reports how many evidence rows Operations fetched while processing
execution commands. Reading the same row twice counts twice. Reservations and
estimates contribute no rows. Incomplete measurements show what was observed,
and receipts written before measurement began have unknown cost.

The package is pre-alpha. Its durable boundaries and tests are substantial, but
recovery, fencing, and executable-program hardening remain active roadmap work.

### Planning a change to gateway routes

When an eligible update changes the configuration of a gateway with authored
management edges, Operations selects `retained-management-ingress-v1` and
asks Core to prove that the named management path survives. If that proof
fails, the planner refuses the update. The caller cannot switch transports.

A saved `managed-update-v1` plan still derives its original local check.
Replaying a plan uses the recorded profile and compares the entire activity
graph. Using a different route requires a fresh plan and approval. Both
profiles require the same installation, registration and authority checks.

### Continuing a pending managed image or configuration replacement

A workspace reader can request a handoff proposal for the original run, activity,
attempt, prepared Docker dispatch ID, and intended successor worker. Operations
checks the expired lease against PostgreSQL time, the saved plan and graph pins,
the retained predecessor, protected configuration, active registrations, and the
worker's workspace permission. A newer workspace approval or execution request
can stop the handoff even when its graph pins match.

For a configuration replacement, the incumbent and its successor can use the
same image and different versions of one secret reference. The successor
worker resolves both exact versions under its own grants. Docker checks the
incumbent against the previous configuration before installing the desired one.

If two approved executions target the same replacement, an operator can use
`command.prepared-replacement-handoff.retire-competitor`. Supply the workspace
in the route, an idempotency key, and two bindings named `original` and `later`.
Each binding has `plan_id`, `approval_request_id`, `request_id` and `run_id`.
The operator needs current approval authority for both plans. Both worker
leases must have expired, the original dispatch must still be planned, and
the later run's effects must be fully accounted for as completed observations.

The receipt records which request the operator kept and which approval can no
longer authorize execution. The later request becomes `abandoned`. Its run can
still display `running` as the last state recorded by the worker. Use the
request disposition and retirement receipt to interpret that history. Repeating
the command with the same key and identity retrieves the receipt. Request a
fresh handoff proposal for the original activity before approving a successor.

An operator with the original plan's approval scope can approve that exact
proposal. Operations records the original and successor generations together and
advances the lease in the same transaction. Repeating the approval with the
same identity and request key retrieves the decision after a lost reply.
The successor authenticates as itself and uses its current permissions to resolve
the approved material versions and request the original dispatch slot. An
already admitted slot calls for provider observation. Its owner may already
have sent the command to Docker.

After transfer, keep the handoff receipt and original dispatch ID. If the
successor loses its reply, use those IDs to inspect the execution history and
the original permit. A second proposal can report that the original worker
changed. That message alone cannot establish whether Docker received the call.
One handoff assigns one successor generation. If that successor also loses
its lease, a third worker needs a separate recovery decision.

The Operations entry points are `read.prepared-replacement-handoff`,
`command.prepared-replacement-handoff.approve`, and
`command.prepared-replacement-handoff.execute`. Installing process adapters
that expose those operations is a separate release step.


### Handing off a planned HTTP health check

For a managed HTTP check, use the same preview and approval operations with the
original acquisition ID. The preview reports `prepared-ordinary-verification-handoff.v1`.
Approval links the previous worker to a named successor and advances the lease by
one generation. Repeating the read after approval shows both workers, their generations
and the current claim. An approval receipt by itself cannot send a request.

If the original worker acquired the check before expiry, keep its admitted,
pending record and investigate the outcome. If the handoff commits first, the old
worker's previously opened port is fenced. The successor can acquire the original
slot once after Operations rechecks its current grants, receiver, graph and
registered route. The signed request and recording its result belong to the next
execution step. Neither approval nor acquisition advances Current.


### Taking fresh samples after the signed checks returned

An HTTP call can return before CPK records whether the product passed its
check. If every declared signed check returned and none has a recorded
verdict, an operator can request fresh samples on the same run and activity.
The original attempt retains its history.

The same commands apply to a returned signed transport with no verdict at
the `AUTHENTICATED_MANAGEMENT_PATH` stage of `ObserveManagementBootstrap`.
Use the original signed transport dispatch ID for that stage and the
acquisition dispatch ID for HTTP samples. The saved plan selects the check.
A valid signed reply from the selected receiver can prove traversal even
when the receiver reports unhealthy. Readiness remains a separate question.

1. Use `read.health-reobservation` with the workspace, run, activity, original
   attempt, dispatch ID and proposed worker. The proposal identifies
   the exact checks, route, graph revision and successor generation. The old
   lease must have expired and the approved plan must still match Current and
   Desired.
2. Approve that proposal with `command.health-reobservation.approve`. The
   operator supplies the proposal fingerprint and an idempotency key. CPK
   records the approval and moves the lease in one transaction. The worker
   still needs current workspace, signing and provider permissions. The fresh
   samples use the signing authority currently admitted by the saved products.
3. The approved worker uses `command.deployment.reobserve-health` with the
   authorization ID and claim generation. The new attempt follows the checks
   declared on the product. Each recorded verdict belongs to this attempt.
   An incomplete command requires inspection. Repeating the worker request
   cannot send the same observation again.
4. Read the run to inspect both attempts. If the lease expires between
   activities, use `read.execution-lease-renewal` and review the proposal
   before `command.execution-lease-renewal.confirm`. For example, an operator
   can renew the original lease, later approve a successor for a lost check,
   then renew the successor's expired lease after a successful check when
   more work is ready. The recorded
   approval connects the two workers. A failed check still identifies the
   worker, but cannot count as a success. An unanswered invocation blocks
   renewal even when the original attempt has a successful successor.
5. Once the run succeeds, submit the
   ordinary `command.graph.advance-current` against the verified graph revision.
   The separate command records when the deployment became Current.

### Inspecting an interrupted signed observation

Use the Run Graph to find the latest attempt and its signed transport
invocation ID. For an authenticated management path, the recovery summary
distinguishes an original returned call with no verdict from a successor
whose transport remained planned. A returned key lookup only proves that
CPK obtained signing material. It says nothing about the receiver's health.

Supply the latest attempt number, its own dispatch ID and the proposed
worker to `read.health-reobservation`. For example, after attempt 2 resolves
both keys and its lease expires before transport admission, a valid preview
identifies attempt 3. Missing worker scopes produce a blocked response with
no proposal fingerprint. An expired approval with no start is a separate
blocked state. A dispatch that may have reached the receiver requires review.

The extended preview is read-only. Its fingerprint binds the ordered
history and current selection. For a later successor, repeat steps 2 and 3
with **the latest attempt's** proposal. Every link needs its own approval,
worker generation, signing grants and transport identity. This extension
applies only to the authenticated management path. Ordinary HTTP sampling
retains one successor.

| Attempt | Retained evidence | Consequence |
| --- | --- | --- |
| 1 | Transport returned without a recorded verdict | Preserve the unknown result. |
| 2 and 3 | Both key reads returned. Transport stayed planned without permission to send. | After each lease expires, review a fresh proposal. |
| 4 | Admitted transport returned a valid signed answer | Record that verdict once. Compute remaining work from the original plan. |

PostgreSQL serializes approval against admission and outcome recording on
the command key. Approval locks predecessor command keys in attempt order,
then the new command key, session action key, receiver lifecycle, request,
run and session. A single dispatch or outcome writer locks its own command
first. Approval reconstructs the chain under lock and checks the saved
plan, active assignment, selected keys and current rights. The claim change
and approval commit together. A repeated identical approval returns the
same receipt. A conflicting decision or possible send blocks replacement.
An incomplete worker command cannot repeat its call.

The worker starts separately and rechecks authority for both signing
lookups and transport. Calls happen outside database transactions. While
the worker still owns the claim, resubmitting a completed command with the
same key returns the saved receipt. After renewal, use the Run Graph to
inspect earlier attempts. A stale worker cannot dispatch.

Renewal and Current advancement both verify the terminal receipt against
the schedule at the time the result was recorded. Only the exact earlier
attempts and proved unsent transport IDs qualify for settlement. Another
pending call in the same activity still blocks renewal. Upgrade all readers
before creating longer histories. Older readers can reject a third attempt.

## Operator Program

Operations owns the durable spine:

```text
Deploy(current, desired)
  -> plan
    -> request and decide approval
      -> admit
        -> claim
          -> start
            -> execute
              -> observe
                -> advance current graph
```

This one program shape covers:

```text
initial deployment = Deploy(EmptyGraph, desired)
update             = Deploy(current, desired)
teardown           = Deploy(current, EmptyGraph)
no-op              = Deploy(graph, graph)
```

Current graph advancement is explicit. A desired graph or runtime observation
cannot silently become current truth; advancement requires accepted completed
realization evidence.

## Durable Truth

The Postgres store bundle owns operational records for:

- workspaces and current/desired graph pointers;
- authored and realized graph versions;
- registered products and image-pull authorities;
- registered runtime, ingress, and secret-provider authorities;
- operation sessions and ordered actions;
- activity plans, approvals, execution requests, runs, and journals;
- observations and bounded runtime evidence;
- generated ingress resources and secret references;
- gateway probe and delegation-key lifecycle state.

Stores expose persistence operations but never commit independently.

## Exact secret selections in desired graphs

`GraphAuthoringService` accepts an injected `SecretVersionMetadataReader`.
An explicit version change uses `SetDesiredGraphCommand.actor_scopes` containing
`SECRET_PROVIDER_USE` and `explicit_secret_choices`, a mapping from node IDs to
tuples of Core `SecretVersionSelection` values. Metadata lookup reads only an
existing named version; it does not resolve secret bytes or choose latest.

The service reads metadata outside the transaction, then checks the original
graph lineage, product documents, effective deliveries and current provider and
reference admission before committing the selected desired graph. Its private
preparation is scoped to one service invocation and one bound transaction.
Compatible unchanged selections carry forward without provider calls. Selection
does not prove installation or preserve authorization after revocation.

Embedding a new selected value in a graph does not implicitly request metadata
preparation. The planning command and saved-draft selection share the admission
checks and refuse unprepared new selections. Saved revisions remain immutable;
historical replay validates original material rather than today's desired
version. These entrances do not yet expose the explicit preparation workflow.

Runtime translation preserves authored selections and the exact version recorded
by active generated-ingress custody. Stop and removal do not require fresh
generated secret lookup. Version-bound execution grants, adapter qualification
and installation/recovery evidence are later integration steps; authoring support
alone is not readiness to execute a versioned secret update.

## Receiver Health And History

Fresh signed health preparations address stable workload and gateway receiver
identities. The request's separate `authority_context` retains the exact approved
authored graph and realized projection. Operations composes Core's receiver V2
values and verifiers; external adapters still own signing and delivery.

`ReceiverHealthEffectPreparationRecord` uses the closed
`health-effect-preparation.v2` envelope. The original
`HealthEffectPreparationRecord` and V1 bytes remain readable as history. Neither
record grants current permission: fresh start, signing reload and fresh fold
check current receiver membership, original plan/approval, actor, fence, keys
and the retained validity interval. Live signing pairs accept only V2.

Standalone reload and nested fold acquire the receiver lifecycle lock before
request, ordered runs, attempt, session and workspace rows. A nested reload uses
only the same transaction's held prefix. It refuses changed or foreign evidence
without retry. Historical replay checks original evidence without consulting
current selection, retirement, signing keys or time. V2 history structurally
decodes original common configuration; V1 history does not.

The owner examples are `tests/receiver_health_execution_fixture.py` and the
managed application chain. Their fresh positives use DESIRED initial deployment;
the sampled A/B/C worlds retain pending introductions across desired revisions.
Accepted-current update coverage belongs to #1912. O2 implementation validation
is pending on [PR #1915](https://github.com/OpenJ92/control-plane-kit/pull/1915);
these examples do not establish provider or published-image acceptance.

## Current Schema Installation

Operations owns one exact current Postgres schema. `install_schema()` creates
that schema only when CPK's owned namespace is object-free. An already-current
namespace is verified without mutation. Any other owned state fails with a
bounded reset-required error; CPK does not infer or execute a repair.

A database with the historical 38-scope execution-receipt constraint has an
explicit upgrade path to 39. An installation administrator binds the database
name, schema and installation ID in a `ReceiptScopeCapacityUpgradePolicy`.
Inspect the plan on an idle connection and apply it under that same policy.

```python
from control_plane_kit_operations import postgres

policy = postgres.ReceiptScopeCapacityUpgradePolicy(
    installation_id, database_name, schema_name, (administrator.identity,)
)
plan = policy.plan(administrator)
authority = dict(principal=administrator, administration_policy=policy)
inspection = postgres.inspect_receipt_scope_capacity_upgrade(connection, plan, **authority)
# Once the operator approves this exact plan
result = postgres.upgrade_receipt_scope_capacity(connection, plan, **authority)
```

The migration checks the enrolled installation when present, verifies the saved
receipts and changes one database constraint in a transaction. Existing scope
sets and intent fingerprints retain their original values. On an already
upgraded database, `result.replayed` is true. Within a caller-owned transaction,
`result.provisional` remains true until the caller commits. If transaction exit
is uncertain, inspect the same plan using a fresh connection. A backup made
before the upgrade supports restoration of the earlier catalog.

The next explicit transition adds `cpk_current_health_observations` to the
exact 39-scope catalog. An installation administrator can inspect this
transition on a restored copy using the same database and schema binding.

```python
policy = postgres.CurrentHealthObservationUpgradePolicy(
    installation_id, database_name, schema_name, (administrator.identity,)
)
plan = policy.plan(administrator)
authority = dict(principal=administrator, administration_policy=policy)
inspection = postgres.inspect_current_health_observation_upgrade(connection, plan, **authority)
# After approval for this database and schema
result = postgres.upgrade_current_health_observations(connection, plan, **authority)
```

A standalone health observation binds one operator's request key to a saved
Current revision, receiver, and probe kind. Operations checks the current
workspace grant, management assignment, and two signing registrations before
each key lookup and before the gateway send. Reusing the key returns the
original receipt. After an interrupted send the receipt can remain uncertain.
The same operator can read it using workspace read permission.

The current secret-use authorization constraint includes Core's existing
`secrets.custody-root-key` and `secrets.provider-credentials-document` intents.
Namespaces created with the earlier narrower constraint are noncurrent even
when their rows would satisfy the new constraint. Installing newer code over
those databases does not upgrade them: verification reports reset-required
without changing their schema or records. A new deployment needs a fresh owned
namespace; preserve valued data before any separately authorized reset or
export/reset/import procedure. Retained uncertain runs must not be replayed as
part of this schema change.

This is deliberately package-local. It creates and verifies CPK's durable
operations tables; it does not inspect, reset, or modify application schemas
deployed by CPK.

## Required configuration material

A registered product can declare `configuration_requirements` alongside concrete
configuration defaults. Before Start or Reconcile, Operations compares the
selected node's artifact slots with Core's `product_configuration_slots(contract)`:
the exact union of both declarations, including artifact ID, path, media type
and file mode. It then supplies the selected concrete artifacts in a separate
material contract with no unresolved requirements. The original registered
product reference, image and document remain unchanged; instance payloads do
not become new registration identities.

Stop and Remove continue selecting historical base-graph material, including
incomplete artifacts, without new Start prerequisites or fresh token resolution.
The existing non-Start observation behavior is preserved too. Requirements do
not synthesize files or grant cleanup authority.

Receiver admission binds declared slots to actual selected V2 configuration and
preserves provenance, surface and current-key checks. Required declaration
successors must keep identical slots and the complete contract after restoring
only the permitted control surface. Mixed required/concrete transitions refuse;
existing concrete-template behavior, including unchanged inert declarations,
is retained. A declared slot never substitutes for installed receiver truth.

## Transaction Law

```text
one operator command = one explicit Postgres transaction
```

Application command services own commit and rollback. Every participating store
uses the same `PostgresUnitOfWork` connection. External effects are deliberately
split from those transactions:

```text
short transaction: record durable intent
  -> commit
    -> bounded Docker / Cloudflare / HTTP / secret-provider IO
      -> short transaction: record result, event, and observation
```

No Postgres transaction or lock may span Docker, filesystem, provider, network,
health, or other external IO.

## Receiver authoring context

`ReceiverAuthoringContextReadService(factory).read(query, context=context)`
returns exact selected public receiver configuration and recorded provenance
from one committed database snapshot. `ReceiverAuthoringContextQuery` names a
workspace, optional complete `ReceiverLifecycleExpectation`, and optional
`pending_draft={"draft_id": ..., "expected_head_revision": ...}`. The trusted
operator needs both `INSTANCE_WORKSPACE_READ` and `DELEGATION_KEY_READ` in that
workspace before the factory is called. Existing graph reads stay redacted.

The `receiver-authoring-context.v1` descriptor contains `workspace_id`, the five
`expectation` pins, `current`, optional `desired`, and optional `pending_draft`.
Each assigned source contains its graph/projection IDs and complete ordered
receiver list. A receiver contains its source-specific `binding`, literal
`configuration_artifact`, immutable `origin` references and factual
`lifecycle` (`current` or `pending`). The draft additionally carries its exact
ID/head. A receiver-free legacy draft can have an explicitly null projection;
an absent desired source differs from an assigned source with no receivers.

This non-executing example explains the association:

1. Assume accepted current graph A contains receiver X, established by the
   existing advancement owner after its completion prerequisites. Desired B
   retains X with different selected public configuration.
2. Read A and B together. X appears once in each source with that source's exact
   artifact bytes. Both entries retain X's original introducing action; B does
   not become accepted merely because it is desired.
3. Author proposal C using the appropriate source's material and all five
   captured pins. Later admission checks current truth again; a concurrent
   pointer change makes the old expectation stale. This example proves no
   accepted managed update for #1912.
4. For a pending receiver, name the exact live draft/head. A later revision of
   that same draft keeps its original introduction. Reading a historical or
   tombstoned head is refused; omission does not free a reserved receiver ID.
5. If an original command is interrupted, retry with its retained prepared
   artifact and receipt. Do not use a new context read to regenerate that
   command, replace its receiver or reselect its verification keys.

The read returns at most 64 total source bindings, counting duplicates. Its
shared database budget is 1,024 SELECTs, 4,096 returned rows and 8 MiB of scalar
values, with pre-fetch SQL bounds: graph/projection documents 1 MiB, selected
configuration and introducing payloads 64 KiB, ancillary text 2 KiB. Arbitrary
record metadata is excluded. Logical query/response bodies are capped at
16 KiB/1 MiB using compact sorted JSON, `ensure_ascii=False`, `allow_nan=False`,
then UTF-8 encoding. Malformed, stale, corrupt or over-budget contexts fail as
a whole; there is no pagination or partial authoring material.

The snapshot is read-only and may already be superseded at delivery. It grants
no admission, signing, provider-health or retention authority and creates no
action/history/identity. Core catalogue and Operations mapping do not establish
actual HTTP/MCP transport support. Servers #238 must adopt the accepted package
coordinates together with query decoding, both scopes and separate wire/envelope
bounds before deploying this capability; installed catalogues can automatically
expose routes and MCP resources.

## Execution Boundary

The coordinator receives an operations-owned realization context and emits a
pure runtime request:

```text
ExecutionCoordinator
  -> RuntimeInterpreterDispatcher protocol
    -> RuntimeEffectRequest
      -> external interpreter
        -> RuntimeEffectResult
          -> operations folds durable result and observation
```

Operations defines the dispatcher protocols and application sequencing. The
Python Docker SDK and Cloudflare client remain in
`control-plane-kit-interpreters`.

When an interpreter or its enclosing adapter raises an exception, returns the
wrong result type, or returns a mismatched effect identity, Operations preserves
an uncertain result with code `runtime.provider-result-unknown`. Its retained
failure details contain only fixed categories, for example:

```json
{"boundary": "adapter", "reason": "exception"}
```

`boundary` is `interpreter` or `adapter`; `reason` is `exception`,
`invalid-result-type`, or `effect-id-mismatch`. A valid inner result passes
through the adapter unchanged. No exception text, class name, trace, or rejected
result representation is retained. These details belong to the exact durable
outcome; normalized public summaries may omit them. They identify a boundary,
not a root cause or evidence that an effect is safe to retry. Historical
outcomes are unchanged.

## Registrations And Authorities

Workspace-scoped registration services admit bounded metadata for:

- product descriptors;
- OCI image-pull authority;
- runtime authority and explicit authority delivery;
- named-ingress authority;
- secret-provider authority;
- delegation signing keys.

Registration permission, authority use, graph execution, approval, and
destructive operations remain distinct scopes. Operations persists references
and audit correlation, never raw credentials or secret ciphertext.

## cpk-server Boundary

`control_plane_kit_operations.cpk_server` projects the same command and read
services to HTTP- and MCP-shaped requests. It is framework-neutral application
composition, not a FastAPI or MCP server implementation.

```text
authenticated HTTP or MCP request
  -> trusted principal and workspace grant
    -> CpkServerOperationsApplication
      -> operations command/read service
        -> Postgres UnitOfWork
```

HTTP and MCP must enforce the same operation identity, scopes, approval policy,
idempotency policy, bounded errors, and transaction behavior.

## Schema Verification

Installation and verification share one caller-aware transaction and one
schema-scoped advisory lock. Autocommit connections receive an installer-owned
transaction; non-autocommit connections retain authority over their enclosing
transaction. Current verification takes a fixed relation-lock set, compares
bounded catalog observations with the frozen semantic contract, and checks
retained graph-lineage and approval-subject truth. It submits no DDL or row
mutation.

There is intentionally no upgrade, version, ledger, backfill, or compatibility
API. Operators must deliberately reset a noncurrent owned namespace after
separately preserving any data they value.

## Exact-version consumer authorization

`AuthorizeSecretVersionUse` and `AuthorizedSecretVersionUse` are independent
from the operational command/record types. The authorization service locks the
workspace correlation, rechecks current provider/reference admission, and
inserts or replays one immutable version-bound record in the existing unit of
work. Revocation blocks reuse; changed intent at the same correlation conflicts.
Operational correlation and fingerprint recipes remain unchanged.

Runtime enumeration returns `OperationalSecretUse` or an exact Core
`SecretVersionSelection`. A delivery and a probe may share a reference/use
without sharing authority. Cleanup does not acquire consumer resolution work.
Both dispatch and recovery check the actual invocation arm before authorization
or adapter IO. Composition declares each arm explicitly:

```python
registration = RuntimeAdapterRegistration(
    adapter=adapter,
    exact_version_execute=True,
    exact_version_execute_with_authority=False,
    exact_version_observe=True,
)
```

This declaration is a trusted composition choice, not conformance evidence.
The owning examples in
[`test_secret_version_dispatch.py`](tests/test_secret_version_dispatch.py)
exercise both execution arms and wrong-grant refusals. Production adapters
must separately prove exact resolution and installation. Receipt admission,
fold/advance acceptance, and production qualification remain subsequent gates.

The current authorization schema adds a required role and three consumer-only
columns with conditional constraints. Raw node-control signing readers require
the operational role. Generic reads validate role and authorization identity;
current-schema verification scans consumer records in bounded batches.
Old namespaces are refused unchanged: this change supplies no migration,
reset, historical relabeling, or fabricated version. Database adoption must be
separately scoped by the consuming server deployment.

## Package Map

Important modules include:

```text
workspaces.py              workspace lifecycle
graph_authoring.py         desired graph commands
planning.py                plan and desired-graph services
approvals.py               approval request/decision workflow
admission.py               execution admission
lifecycle.py               claim/start/pause/resume/complete/fail
coordinator.py             external-effect dispatch and result folding
advancement.py             guarded current graph advancement
read_services.py           bounded read projections
products.py                product and image-pull registration
runtime_authorities.py     runtime authority registration/delivery
ingress_authorities.py     ingress authority and owned-resource evidence
secret_providers.py        provider metadata and use authorization
gateway_probes.py          authenticated local-island probe workflow
postgres/                  schema, stores, and PostgresUnitOfWork
cpk_server.py              shared HTTP/MCP-shaped application boundary
```

## Installation

From this repository checkout:

```bash
python -m pip install ./control-plane-kit-core ./control-plane-kit-operations
```

## Confidential deployment credential intake

`SecretMaterialProvisionCommandService` composes the durable custody owner for
`cloudflare.api-token` and `oci.pull-credential`. Its typed entrypoint is
`provision(command, value: SecretValue)`. The command contains only trusted
context, request identity, provider registration, destination reference and
intent. Keep the ephemeral value separate; never serialize it with `asdict`.
Redacted `repr` does not promise zeroization or safe generic serialization.

The HTTP-only `command.secret-material.provision` route is
`POST /workspaces/{workspace_id}/secret-material/provision`. The exact body keys
are `request_id`, `provider_registration_id`, `secret_reference`, `intent` and
`value_base64`. Current provision and provider-register authority is checked
before decoding. Canonical base64 is limited to 87384 characters; decoded
material must be nonempty UTF-8 of at most 65536 bytes. The typed entrypoint
independently applies those material bounds. Exact whitespace and NUL text are
preserved; acceptance does not establish external credential validity.

The service commits safe intent and its one initial claim before invoking
`SecretCustodian.store` outside a database transaction. It then commits exact
custody evidence before atomic new-reference admission. Every duplicate POST
conflicts, including identical submissions. Provider exceptions or malformed
receipts are recorded as uncertain when the outcome commit succeeds. Failed
outcome persistence or process loss can leave dispatching; persistence failure
returns bounded unavailability. A retained receipt
survives denied or failed admission. There is no automatic retry, adoption,
overwrite, revocation or admission-completion command.

`read.secret-material-provision` exposes exact status at
`GET /workspaces/{workspace_id}/secret-material-provisions/{request_id}` and
through MCP `get_secret_material_provision`. It independently requires workspace
visibility and `secret-provider:read`; conflict navigation grants no read access.
The public receipt contains safe state/correlation/timestamps and retained
version metadata. An admitted reference appears only after admission succeeds.
No command, status or history DTO includes raw material or a body-derived hash.

The process adapter must enforce the route-specific 98304-byte HTTP envelope,
exclude raw input from request representations/logs, reject MCP route-ID
fallback before constructing a request, and supply an authorizer that consults
current permission evidence. Operations rejects non-HTTP intake before payload
access as a second boundary. The server composition and protected stdin example
are tracked separately in Servers #311; source support here is not live adoption.
The owning `test_secret_material_provision_commands.py` scenarios demonstrate
the service sequencing and failure outcomes with controlled custody ports.

## Validation

Project validation is Docker-first and uses `unittest`:

```bash
./control-plane-kit-operations/test.sh
```

The package gate starts an owned Postgres test dependency, runs the complete
current operations suite, verifies imports and compilation, and cleans only its
owned resources.

For exact cross-repository composition and authenticated cpk-server HTTP/MCP
source-live acceptance, run from the repository root:

```bash
./current-backend-test.sh --report /tmp/current-backend-report.json
```

That gate is source-built and non-provider-mutating. Published-image and
provider-mutating acceptance remain separate evidence classes.

## Documentation

- [Repository overview](../README.md)
- [Control Plane Language](../docs/CONTROL_PLANE_LANGUAGE.md)
- [Operating Model](../docs/OPERATING_MODEL.md)
- [Postgres Unit Of Work](../docs/POSTGRES_UNIT_OF_WORK.md)
- [Test Evidence And Acceptance](../docs/TESTING.md)

## Inspect one run

`RunGraphReadService(snapshot_factory).read(workspace_id, run_id, context=reader)`
returns a typed `RunGraph` from one read-only PostgreSQL snapshot. Its activities
reuse the approved plan’s IDs and direct dependencies. Each exposes the Core
schedule state, unmet prerequisites and waiting dependents. A ready activity can
still coexist with an in-flight sibling. Requesting `activity_id=...` focuses
the graph on one activity while retaining its prerequisite context.

The result keeps the run’s current claim, command receipts, attempts and
invocations at their respective scopes. A planned acquisition, an admitted
call awaiting a reply and a returned call have distinct representations.
Each attempt retains its original worker and claim generation. An empty invocation
list means no correlated record was found. Older histories can lack markers, so
absence alone cannot establish that dispatch never happened.
An expired lease or a recorded return grants no dispatch authority. A read
that cannot obtain sufficient evidence returns a bounded failure category.
