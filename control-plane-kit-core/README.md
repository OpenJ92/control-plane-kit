# control-plane-kit-core

`control-plane-kit-core` is the pure language kernel of Control Plane Kit. It
describes deployable systems, proposed transitions, authority references, and
runtime effects as immutable Python values. It performs no database, Docker,
Cloudflare, HTTP, filesystem, or secret-provider IO.

The package is pre-alpha. Its contracts are executable and extensively tested,
but the public language continues to evolve while backend hardening proceeds.

## Place In The System

```text
operator-authored topology
  -> DeploymentGraph
    -> validate
      -> diff(current, desired)
        -> ActivityPlan
          -> RuntimeEffectRequest

RuntimeEffectRequest
  -> external interpreter IO
    -> RuntimeEffectResult
```

Core owns the values and pure transformations in that diagram. Durable command
execution belongs to `control-plane-kit-operations`; concrete effects belong to
`control-plane-kit-interpreters`; process and OCI packaging belong to
`control-plane-kit-servers`.

An explicit management edge belongs to the deployment graph. For example,
`ManagementEdge("api-check", "gateway", "api", "control", NodeHealthReadKind.READINESS)`
selects a check advertised by the API receiver. The edge ID is the route alias.
A gateway-to-member relationship with neither socket nor check is membership
only. It creates no call or startup prerequisite.

`render_management_routes(graph, "gateway")` derives targets from the edges,
private endpoints and receiver declarations. The graph codec checks the
materialized route document against that result. A revision without edges
keeps its historical encoding. When the first explicit set replaces legacy
routing, every retained target must still match. A new receiver and its gateway
route can then be planned together. The receiver must be installed before the
route, and the signed observation must wait for the verified management path.
Changing the selected check on the same socket is a distinct graph change
that requires review. Edges confer no execution authority.

For a complete teardown to an empty graph, retiring both endpoints also
retires their management edges. The runtime must be owned and ephemeral,
and all ingress must be ephemeral. Each node must have owned ephemeral
compute. Its named data resources, if any, must all be retained. The plan
stops and removes compute while leaving those volumes in place. The original
graph and diff still identify the retired edges. This rule does not authorize
partial removal or deleting data.

`compile_retained_management_ingress_activity_plan(current, desired)` checks
whether a gateway route update can use the same named management ingress.
It checks both graphs for a stable runtime, gateway transit, connector and
ingress. Where edges are explicit, the gateway must select its own readiness
socket as a callable route. After installing the changed routes, the plan
requires connector connectivity, authenticated traversal and gateway readiness
before checking affected members. Independent prerequisites still apply.
The original `compile_managed_update_activity_plan` keeps the local gateway
check for plans derived under that contract.

An instance can explicitly request process authority through
`ProductInstanceConfiguration.runtime_authority_deliveries`. The tuple defaults
to empty and compiles into the same named node; sibling nodes sharing its runtime
receive no declaration. It uses `RuntimeAuthorityAccessDelivery` references, never
credentials or host socket paths. This instance setting does not alter the
reusable `ProductRuntimeContract`.

Adding or removing a declaration changes the graph and creates a node
reconciliation plan. Empty declarations retain the existing canonical graph
format. Runtime product material carries the declaration into intent commitments.
Core #1793 supplies this language; Operations #1794 owns atomic recipient matching
and active workspace admission. This Core slice alone does not correct existing
runtime delivery, authorize replay of historical effects, or migrate stored graphs.

For a retained managed workload, `compile_retained_image_declared_checks_activity_plan`
compares two validated graphs and accepts an image-only change within one product
family. Process access, selected secret versions, public routes and configuration
must match across the two graphs. The plan observes the retained gateway path,
reconciles the one workload, and asks for its declared signed readiness or
liveness. An independently declared HTTP verification contract keeps its own
wait when its sample receiver configuration covers every check. Registered
product admission and execution authority belong to Operations.

A configured Docker image replacement can carry a `RetainedImagePredecessor`
in its runtime effect. Operations constructs it from the approved graph pair and
the previous successful installation receipt. It commits to both product
selections, the unchanged runtime material and the expected container incarnation.
The commitment travels with the request and its read-only observation. The Docker
interpreter must verify the observed predecessor and access before removal.

A product may declare payload-free `ConfigurationArtifactRequirement` values in
the keyword-only `configuration_requirements` tuple. `product_configuration_slots`
projects the canonical union of required and concrete declared slots. Every
instance supplies concrete artifacts matching that union before topology
compilation; `ProductInstanceConfiguration.from_contract` refuses unresolved
requirements. Product documents use `control-plane-kit.product/v2` only when
requirements are nonempty. Existing documents retain their original schema and
bytes. See the [two-instance example](examples/external-product-descriptor.md).

## Language Families

### Deployment-instance Secret Versions

Each node records one `SecretVersionSelection(reference, intent, version_id)`
per effective value-resolving reference/use, shared by all its delivery slots.
Compilation explicitly records `UnselectedSecretUse` when a version is not yet
known. Current graph descriptors require the selection array; a missing field
does not imply permission to resolve the latest version. Reusable product
descriptors contain delivery contracts, not instance version choices.

The pure `carry_forward_secret_selections(previous_graph, desired_graph,
explicit_choices, *, product_documents=())` transformation preserves exact known
choices across compatible image/configuration edits. Explicit choices use a
mapping from node ID to a tuple of `SecretVersionSelection` values. For example:

```python
successor = carry_forward_secret_selections(
    previous_graph, authored_graph,
    {"api": (SecretVersionSelection(reference, intent, "version-2"),)},
    product_documents=(previous_product_document, successor_product_document),
)
```

Changed registered product coordinates require both exact canonical documents.
They prove pure contract compatibility, not registry admission or authority.
An exact same-image health-declaration successor also retains the selected
version: the installed receiver target, verifier families, delivery slots and
all unrelated node/contract material must agree. Only the V2 health-read set
may change, with readiness retained. Unchanged registered wrapper templates may
be opaque; changed templates must preserve their own target and public trust.
Neither template replaces installed receiver identity. This pure carry-forward
performs no provider read and grants no graph, route or execution authority.
An incompatible delivery remains explicitly unresolved until an explicit valid
choice is supplied. Version-only changes produce a real graph difference and
node reconciliation. Stops/removals need not invent historical versions.

Every current StartNode/ReconcileNode request has complete target material and
exact versions for all effective delivered secrets before dispatch. Resolution
and installation receipts are separate bounded assertions correlated with the
original request, complete selected slots and resource incarnations. A known
desired version or prior container identity is never proof of its installed
secret version. Selected configuration consumers require configuration installation
proof as well as secret resolution and installation proof. The receipts share the
original request commitment and must agree on replacement incarnations and
disposition; secret-material and configuration-selection commitments each match
their own distinct domain.

`secret_installation_receipt_for_result` validates direct results, and
`secret_installation_receipt_for_observation` validates the actual observed
variant and its named bounded evidence against the original request. Neither
reader changes the supplied evidence or converts an observed status into a
direct result. Failed or uncertain evidence without success claims establishes
no installation; contradictory partial success profiles are rejected. Ordinary
requests without consumer secrets do not acquire installation proof implicitly.

Core supplies syntax and validation only. Operations and Interpreters must
enforce current authorization, exact resolution, recipient verification and
result/recovery admission before adopting this contract. Existing downstream
production remains pinned until that compatible chain is ready; generic success
or an older resolver cannot stand in for the required version evidence.

The structural `compile_activity_plan` recognizes a version-only difference as
ReconcileNode. Managed-update policy admission remains closed for this new
shape; Operations #1975 and the Servers #252 composition must enable it only
with the compatible resolution, authorization and receipt checks in place.

### Topology And Products

- deployment topologies, runtimes, blocks, nodes, and graph descriptors;
- typed provider and requirement sockets;
- socket connections and graph-derived dependency binding;
- immutable external product descriptors and digest-pinned OCI references;
- product instance configuration, public environment, configuration artifacts,
  retained data, and secret-delivery intent;
- deterministic graph codecs, validation, and structural diffs.

The principal pure pipeline is:

```text
DeploymentTopology
  -> compile_topology
    -> DeploymentGraph
      -> validate_graph
        -> diff_graphs
          -> GraphDiff
            -> compile_activity_plan
              -> ActivityPlan
```

Socket connections carry dependency meaning:

```text
provider node.socket
  -> SocketConnection
    -> consumer node.requirement
      -> compiled endpoint, configuration, and delivery material
```

No product identity triggers hidden runtime behavior. Removing an edge removes
the material derived from that edge.

### Planning And Recovery Values

Core defines closed activity variants, activity dependencies, schedules, saga
journals, compensation plans, recovery decisions, and deterministic codecs.
These values describe what should happen; they do not perform the work.

An authenticated management path check occupies one position in the plan.
For example, the [journal test](tests/test_health_reobservation_journal.py)
replays a start at attempt 1, restarts at 2, 3 and 4, and success at 4.
Each restart replaces the in-flight attempt. Only the latest attempt can
finish the step and release its dependent readiness check. A successful
path check leaves that readiness check to run separately.

Core checks the sequence. Operations must verify the evidence and authority
for each restart before recording it. A valid journal alone grants no
permission to send a request. Ordinary `WaitForHealthy` retains its existing
single restart, and connector observations use their own not-ready rule.

### Runtime Effects And Authorities

`RuntimeEffectRequest` is the provider-neutral handoff to an interpreter. It can
carry pinned product material and references to admitted runtime, image-pull,
ingress, delegation, and secret authorities. It never carries raw credentials.

```text
core:
  RuntimeEffectRequest

interpreter:
  RuntimeEffectRequest -> IO RuntimeEffectResult

operations:
  ActivityJournal x RuntimeEffectResult -> ActivityJournal'
```

Configuration-aware `StartNode` and `ReconcileNode` invocations have an optional
closed `configuration-invocation-completion.v1` result profile. It binds the
original intent fingerprint and the canonical **whole** selection fingerprint:

```python
from control_plane_kit_core.configuration_invocation import (
    configuration_invocation_correlation_for_request,
    configuration_invocation_completion_for_result,
)

# request is the actual validated invocation; result is its unchanged result.
context = configuration_invocation_correlation_for_request(request)
completion = configuration_invocation_completion_for_result(context, result)
```

The reader validates the entire result, including ordinary evidence, failure and
observations, within the existing 8192-byte limit. An absent profile returns
`None`; a present malformed or miscorrelated profile refuses. A valid profile
requires a succeeded or failed terminal result. A producer may assert completion
only when all invoked mutations have finished, with no outstanding calls,
background work or delayed retries. These pure values do not prove that condition.
Failed invocations may leave attached resources, and completion never grants
cleanup permission. Operations must construct context from verified original
history; partial selections and fabricated requests cannot replace that proof.

### Policy And Public Contracts

Core also owns pure contracts for:

- authenticated principals, workspace grants, and focused policy scopes;
- approval subjects and command idempotency;
- HTTP/MCP command and read parity;
- process liveness, readiness, shutdown, and publication obligations;
- runtime verification and bounded probe intents;
- named public ingress and observed public endpoints;
- gateway delegation grants and verifier projections;
- secret references, use intents, and environment/file deliveries.

These contracts let adapters share one vocabulary without importing FastAPI,
MCP, Postgres, Docker, or provider SDKs into core.

## Non-Negotiable Laws

- Graph truth is desired operator intent, not observed runtime state.
- Product descriptors are immutable and secret-free.
- Accepted OCI references are digest-pinned.
- Socket edges drive dependency binding.
- Raw secret values never enter graphs, runtime request descriptors, events,
  observations, logs, errors, or public projections.
- Unknown variants and extra fields fail closed.
- Core remains deterministic and free of external effects.

## Package Map

Important modules include:

```text
control_plane_kit_core.algebra          topology authoring values
control_plane_kit_core.topology         compilation, validation, codecs, diffs
control_plane_kit_core.products         product and OCI descriptor language
control_plane_kit_core.planning         plans, scheduling, saga, recovery
control_plane_kit_core.runtime_effects  interpreter request/result boundary
control_plane_kit_core.operations       command/read/process contracts
control_plane_kit_core.public_ingress   provider-neutral ingress language
control_plane_kit_core.secrets          secret references and delivery intent
control_plane_kit_core.verification     closed health/readiness contracts
control_plane_kit_core.gateway_delegation
control_plane_kit_core.identity
control_plane_kit_core.policies
```

The package root re-exports established public values. New code may import from
the focused modules when module ownership is useful to the reader.

## Secret authorization roles

`SecretResolutionGrant` authorizes operational use such as an image pull,
health probe, or remote TLS connection. The independent
`SecretVersionResolutionGrant` authorizes one `SecretVersionSelection` for
one consuming effect. Its required request and complete material fingerprints
bind the original intent, including every selected delivery slot. Neither
grant contains secret bytes or proves recipient installation.

The closed `SecretResolutionGrantCodec` encodes both roles. Request validation
admits exact nominal values, permits the same reference/use once in each role,
and rejects duplicates or consumer grants with mismatched commitments.
Transient grants remain excluded from the original intent fingerprint.
For an executable composition example, see
[`test_secret_version_grants.py`](tests/test_secret_version_grants.py).

## Installation

From this repository checkout:

```bash
python -m pip install ./control-plane-kit-core
```

Host Python dependencies are not assumed for project validation. The supported
development gate is Docker-first:

```bash
./control-plane-kit-core/test.sh
```

The gate runs the current `unittest` suite, compile checks, import checks, and
package-integrity policy. It does not execute the retired aggregate package.

## Documentation

- [Repository overview](../README.md)
- [Control Plane Language](../docs/CONTROL_PLANE_LANGUAGE.md)
- [Language Study Guide](../docs/CONTROL_PLANE_LANGUAGE_STUDY_GUIDE.md)
- [Operating Model](../docs/OPERATING_MODEL.md)
- [Test Evidence And Acceptance](../docs/TESTING.md)
