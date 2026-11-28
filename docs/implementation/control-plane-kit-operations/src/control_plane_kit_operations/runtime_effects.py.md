Source: [control-plane-kit-operations/src/control_plane_kit_operations/runtime_effects.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/runtime_effects.py).
Maintain this document alongside its source file. When the source or relevant imported contracts change, verify and update this companion in the same change.

Before selecting an operation's material, direct and coordinator intent projection
now apply the shared runtime-management refusal policy to both pinned graphs.
Explicit management, gateway transit or SDK surfaces remain guarded except for
the complete canonical teardown admitted by that policy. Both projections pass
the recorded derivation profile and supply the pinned plan only when the entire
selected activity belongs to it. A same-ID forged operation or risk cannot borrow
teardown support. Every direct call is an attempted
activity: equal graphs, an empty canonical plan, or an omitted supplied activity
provide no no-op exemption here. A fixed `InvalidOperationCommand` contains no
graph or credential material. Both graph directions and equal-pair direct
attempts are protected by the runtime-effect translation target tests.
The policy also consumes the exact supplied registered products selected by
either graph's identity/digest references. Their SDK/transit declarations remain
guarded when omitted from authored BlockSpec material. It adds no status filter
different from this translator's selection and ignores unrelated registrations.
Malformed reference parsing yields the same fixed bounded refusal regardless
of catalog contents; there is no empty-plan exemption for malformed material.

This owner translates pinned Operations realization material into Core runtime-effect values. It does not read a provider, resolve a secret, approve work, dispatch an interpreter or commit a transaction. The public projection requires the exact ActivityRealizationContext type. Its private intent projection also accepts the exact coordinator context and an activity, before an event exists. Core [runtime_effect_observation.py](../../../../../control-plane-kit-core/src/control_plane_kit_core/runtime_effect_observation.py) owns intent/request binding: the public path binds the original start-event ID as effect identity and initially supplies no transient resolution grants. A constructed request is not execution permission or observed success.

Material selection preserves removal meaning. StopNode, RemoveNodeResource, RemoveSocketConnection, StopRuntime and RemoveRuntimeResource use the base graph; other operations use desired graph. Runtime/node lookup, registered product identity plus descriptor digest, graph verification and compiled environment/delivery material determine the request. Product material is for the selected node; runtime-only and socket operations carry no node product. Image-pull authority is selected from permitting registrations, preferring the longest repository match with deterministic ties; it carries a credential reference, not resolved bytes.

Authority delivery is distinct from the runtime authority reference. Only StartNode/ReconcileNode project active process delivery at request level, using [runtime_authorities.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/runtime_authorities.py) to match exact declared material, workspace, enclosing reference and active admission. Registration alone does not deliver anything. Teardown can retain the node's declared delivery inside product material while request-level delivery is empty; do not reinterpret that retained declaration as a fresh delivery grant.

For native connector-connected observations, #2072 resolves the connector through
Core's management resolver using the pinned graph pair and the independently
selected plan activity. The resolved graph and runtime must match this material
projection. That one connector then uses the existing registered-product,
configuration and generated-token/version projection before the durable intent
and fingerprint are created. Signed health observations retain no product
material. This supplies references and public configuration, not token values,
resolution grants or authority to observe. Historical intents are unchanged.

The Operations regression captures actual native requests through the public
coordinator path for fresh, explicit-successor and retained-content cases,
comparing them with the owner's actual connector installation material and
stored intent. Its post-dispatch intent read proves correspondence; existing
attempt-start laws establish persistence timing. Servers separately owns the
composition check into the real native reader; Operations tests do not import
that interpreter or prove downstream provider observation.

Secret delivery selects the compiled node tuple exactly once. Core product instantiation constrains the declared delivery contract but permits per-instance reference substitution; its compiler places those selected values and active socket deliveries on the node. Descriptor declarations are not a second material channel. Concatenating or deduplicating descriptor defaults with selected node values would duplicate slots or retain the wrong references. StopNode/RemoveNodeResource preserve that historical tuple directly, including when ingress is already REMOVED and no generated token is supplied. They do not synthesize a new token delivery or require an active ingress. Other operations retain existing selection: if an environment delivery named TUNNEL_TOKEN is already present, this helper uses that declaration rather than selecting a generated one. Otherwise a connector ingress requires one active owned resource, a generated token reference correlated by source run/activity/event, and matching registered ingress authority; [ingress_authorities.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/ingress_authorities.py) validates resource/authority policy and builds the delivery plan. This is reference selection from supplied truth, not custody/provider verification.

Raw authored graphs can carry registered product metadata without the required selected deliveries; Core instantiation is not the only admission path. For StartNode/ReconcileNode, this owner therefore checks the assembled selected/generated material before constructing runtime product material. Each unconditional descriptor contract slot must occur exactly once. The slot projection consumes public Core `secret_delivery_sort_key` and excludes only reference; kind, target, intent, file policy and path binding remain part of the contract. Other node/socket deliveries are allowed, and existing authoritative ingress generation can satisfy a declared slot. This is required-slot coverage, not global target uniqueness or a broad graph validator. Missing, partial, mismatched or repeated required slots raise a fixed redacted InvalidOperationCommand before executable intent, StartEffectAttempt or interpreter I/O. No descriptor fallback, provider result or historical attempt is invented. Teardown is exempt from this fresh admission check.

`required_secret_uses_for_runtime_effect` deduplicates and sorts reference/intent pairs from secret environment/files, pull credentials, PostgreSQL verification passwords, and a selected remote Docker authority's three TLS references. It issues no grants. The RuntimeInterpreterDispatcher in [coordinator.py](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/coordinator.py) consumes these pairs, requests correlated authorizations and checks returned grants before calling an interpreter. Reconciliation consumes the same enumeration in its separate observation path. Keep enumeration, authorization and secret resolution separate.

Configuration material also comes from the selected graph node, including exact
content, content digest and source digest. The registered descriptor retains its
immutable defaults and reference; it is not a fallback payload channel. A private
Operations projection compares sorted slot tuples `(artifact_id, target_path,
media_type, file_mode)` for StartNode/ReconcileNode. Missing, extra or reassigned
slots raise fixed `InvalidOperationCommand` text without candidate interpolation
or exception chaining. Content and both digests may differ from the defaults.
The returned runtime contract retains all selected values; Core's existing
constructor canonicalizes artifact order. This does not validate unrelated
product environment, secret or runtime contracts.

The operation policy is explicit: StartNode/ReconcileNode select desired
artifacts and require exact slots; StopNode/RemoveNodeResource select base
artifacts without new deployment-slot admission; WaitForHealthy selects desired
artifacts without new configuration-install admission. Cleanup and observation
material is not proof of congruence, installed bytes or permission to mount new
configuration. Existing Core runtime-contract invariants still apply.

Both pinned graph descriptors are decoded before this join, and the selected
graph is decoded by the existing material selector. Core therefore continues
to own structural artifact validity, content bounds and digest checks. Malformed
artifacts retain their earlier Core decode exception type and chains; the new
fixed Operations error covers otherwise-valid deployment slot mismatches only.
There is no redundant artifact parser or general decoder-hardening promise.

The configuration regression tests use actual product instantiation and public
effect-request projection, comparing full artifact descriptors across two
selections of one unchanged registered product, all five operation/graph sides,
deployment slot failures and explicit cleanup/observation exceptions. Existing
Core malformed decoding and graph-derived routing remain independent laws.
This changes future effect material only: it does not rewrite stored intents or
fingerprints, reconcile uncertain attempts or authorize silent redispatch.
Interpreter #149 owns actual mounted/delivered-byte evidence under its separate
authority. No file access, network/provider call, secret resolution, schema,
transaction, retry or operational event is introduced by this projection.

Gateway helpers derive routing material from graph and registered ports. Target collection walks all sorted edges whose provider shares the gateway's runtime, not only edges attached to the gateway; targets deduplicate provider/socket and retain contributing edge IDs. HTTP/Postgres are supported. PostgreSQL entries may identify a password environment variable, never its resolved value. CPK_GATEWAY_TARGETS_JSON is replaced only when the selected node already declares that public environment binding. Private control endpoints use the registered control port; named public endpoints require one graph-declared HTTPS ingress. Despite RuntimeEndpointObservation's name, these functions do not probe DNS, HTTP, health or provider state.

The request and intermediate values contain private addresses and secret references. Selected descriptor/test redaction is not a blanket promise that every object, exception chain or arbitrary environment string is safe to publish. Existing chained lookup/parse errors remain source behavior. [test_runtime_effect_translation.py](../../../../../control-plane-kit-operations/tests/test_runtime_effect_translation.py) covers translation, authority delivery, graph selection and generated token/routing material; it does not establish live realization. Read the actual Core contracts when changing this bridge instead of duplicating their algebra here.

The selected-reference regression uses public product configuration, instantiation and topology compilation before this translator, covering both default and substituted references with full tuple equality. Missing/mismatched/duplicate-slot tests protect raw-graph admission; the coordinator test observes no attempt-service or runtime interaction on rejection. Authorization fixtures explicitly carry selected node material and retain their denial, grant and correlation assertions. Existing disconnected-socket and active-ingress controls remain governing laws; an explicit compiled token also avoids generated-material lookup. A direct RuntimeProductMaterial fixture bypasses this ownership join and cannot prove it. This correction changes future material construction only: it does not rewrite persisted intents, reconcile uncertain attempts or authorize a retry.

B1 / #1923 separates the private event-free material projection from execution
history. The existing context adapter and bounded preparation owner share
`_runtime_effect_intent_for_material`; there is one translation law, not a second
configuration translator. Selected product, runtime, pull, delivery and ingress
material is exact. Configuration compensation remains explicitly unsupported.

#1971 retains the current managed-update profile for workload content replacement.
After independent canonical plan/admission checks, the existing product lowering
selects the desired instance artifacts and any image-pull authority. A workload
Reconcile in this closed family refuses a selected pull authority before fresh
configuration preparation can commit an attempt. Gateway reconciliation retains
its existing material contract, including unchanged connector ingress custody.
Original attempt replay still uses the original durable intent rather than
today's selections. No credentials are resolved, returned or logged here.

The retained-image-ingress profile preserves V1's prohibition on fresh image-pull
authority for a retained workload reconcile. Adding the durable identity does not
add a secret/provider capability. Generic exact registered material and the
recorded canonical plan remain authoritative; no application-specific decoder is
introduced.

The same pure material-node selector is used by the existing configuration
preparation store before its bounded ingress-reference reads. This keeps
configuration-bearing graphs and the ordinary context on the same pinned
connector selection; no historical request is enriched after admission.

A retained-image reconciliation requires preparation against the accepted installation. Calling the ordinary runtime effect lowering path for that activity fails before a request can reach Docker.

Lowering refuses a matching image pull grant for this profile. This constraint covers delivery of credentials. Docker’s ordinary behavior for anonymous image pulls remains a separate interpreter concern.
