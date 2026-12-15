"""Observe one receiver on Current with paired, short-lived authority and durable admission."""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from control_plane_kit_core.delegation_keys import DelegationKeyPurpose
from control_plane_kit_core.identity import AuthenticatedPrincipal, PrincipalIdentity, PrincipalKind, TrustedCommandContext
from control_plane_kit_core.node_control import NodeControlCanonicalization, NodeHealthReadKind
from control_plane_kit_core.node_control_surface_reads import WorkloadNodeControlSurfaceDeclaration
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.public_ingress import NamedPublicIngress
from control_plane_kit_core.receiver_configuration import ReceiverNodeControlConfiguration
from control_plane_kit_core.receiver_health_read_results import ReceiverHealthReadResultCodec
from control_plane_kit_core.receiver_health_reads import (DelegatedWorkloadReceiverHealthReadGrant,
    DelegatedWorkloadReceiverHealthReadGrantProfile, MAX_WORKLOAD_NODE_HEALTH_READ_GRANT_LIFETIME_SECONDS,
    ReceiverHealthReadRequest)
from control_plane_kit_core.receiver_health_transit import (DelegatedGatewayReceiverHealthReadTransitGrant,
    DelegatedGatewayReceiverHealthReadTransitGrantProfile, MAX_GATEWAY_NODE_HEALTH_READ_TRANSIT_GRANT_LIFETIME_SECONDS)
from control_plane_kit_core.receiver_identity import NodeControlReceiverTarget, receiver_node_control_audience
from control_plane_kit_core.secrets import health_signing_intent_for
from control_plane_kit_core.topology import DEFAULT_GRAPH_CODEC, Node
from ._health_receiver_trust import require_pinned_health_coverage
from .delegation_signing_keys import DelegationSigningKeyError
from .effect_permissions import CurrentWorkspaceEffectPolicy, EffectPermissionDenied
from .graph_authoring import product_reference_in_node
from .health_receiver_trust import configured_health_receiver, CurrentReceiverSource, HealthReceiverDecoders
from .health_signing_authority import GatewayNodeHealthReadTransitSigningAuthority, WorkloadNodeHealthReadSigningAuthority
from .postgres.current_health_observation_store import STAGES, require_identifier
from .products import ProductRegistrationError, RegisteredProduct
from .runtime_authorities import RuntimeAuthorityRegistrationError
from .runtime_management_targets import ManagementHealthTargetProjectionError, select_current_health_receiver
from .secret_providers import AuthorizeSecretUse, SecretProviderRegistrationError, authorize_secret_use_in_unit_of_work, secret_resolution_grant_for
from .workspace_permissions import permission_fingerprint


class CurrentHealthObservationDenied(ValueError):
    """The actor or the registered effect authority is insufficient."""


class CurrentHealthObservationNotFound(LookupError):
    """No matching receipt or workspace member was found."""


class CurrentHealthObservationInvalid(ValueError):
    """The caller supplied a malformed public request."""


class CurrentHealthObservationConflict(ValueError):
    """The requested target is ineligible on Current or conflicts with a previous key."""


class CurrentHealthObservationUnavailable(RuntimeError):
    """This installation has no observation dispatcher."""


class CurrentHealthObservationTransportError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason if reason in ('gateway-unavailable', 'transport-failed', 'deadline-expired',
            'malformed-response', 'signing-unavailable') else 'transport-failed'
        super().__init__(self.reason)


class _AdmissionStopped(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


_READ = (PolicyScope.INSTANCE_WORKSPACE_READ,)
_DISPATCH = (*_READ, PolicyScope.NODE_CONTROL_READ, PolicyScope.NODE_CONTROL_EXECUTE,
    PolicyScope.DELEGATION_KEY_USE, PolicyScope.SECRET_PROVIDER_USE)
_PURPOSES = (DelegationKeyPurpose.GATEWAY_NODE_HEALTH_READ_TRANSIT, DelegationKeyPurpose.WORKLOAD_NODE_HEALTH_READ)


@dataclass(frozen=True, slots=True, repr=False)
class CurrentHealthObservationDispatch:
    observation_id: str
    actor_subject: str
    request: ReceiverHealthReadRequest
    declaration: WorkloadNodeControlSurfaceDeclaration
    gateway_target: NodeControlReceiverTarget
    ingress: NamedPublicIngress
    transit_grant: DelegatedGatewayReceiverHealthReadTransitGrant
    workload_grant: DelegatedWorkloadReceiverHealthReadGrant
    transit_authority: GatewayNodeHealthReadTransitSigningAuthority
    workload_authority: WorkloadNodeHealthReadSigningAuthority
    gateway_node: Node
    gateway_product: RegisteredProduct
    gateway_transit_provider_socket_name: str
    configured: ReceiverNodeControlConfiguration
    gateway_configured: ReceiverNodeControlConfiguration


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _validate_identity(context):
    if (type(context) is not TrustedCommandContext or type(context.principal) is not AuthenticatedPrincipal
            or type(context.principal.identity) is not PrincipalIdentity
            or context.principal.identity.kind is not PrincipalKind.OPERATOR):
        raise CurrentHealthObservationDenied('operator authority is required')


def _require_access(policy, uow, context, scopes):
    try:
        decision = policy.evaluate_in_unit_of_work(uow, context, required_scopes=scopes)
    except EffectPermissionDenied:
        raise CurrentHealthObservationDenied('workspace authority unavailable') from None
    if not decision.allowed:
        raise CurrentHealthObservationDenied('workspace authority unavailable')
    return decision.effective_scopes


def _load_current(uow, context, action, node_id, socket, kind):
    stores = uow.stores
    workspace = stores.workspaces.get(context.workspace_id)
    record = stores.graphs.get(workspace.current_graph_id)
    projection = stores.realized_graphs.get(workspace.current_realized_projection_id)
    selected = select_current_health_receiver(workspace, projection, node_id=node_id, provider_socket_name=socket, kind=kind)
    graph = DEFAULT_GRAPH_CODEC.decode(projection.graph_descriptor)
    request = ReceiverHealthReadRequest(selected.receiver, selected.authority_context,
        kind, selected.declaration_identity, action)
    return record, graph, selected, request


def _signers(stores, workspace, graph, selected, registry, keys):
    if (keys[0].public_key.fingerprint_sha256 == keys[1].public_key.fingerprint_sha256
            or keys[0].private_key_reference == keys[1].private_key_reference):
        raise CurrentHealthObservationDenied('independent signing authorities unavailable')
    runtime = selected.receiver.runtime_id.value
    gateway_node = graph.node(selected.gateway.node_id.value)
    configured = configured_health_receiver(graph.node(selected.receiver.node_id.value), workspace, runtime)
    gateway_configured = configured_health_receiver(gateway_node, workspace, runtime)
    transit_socket = gateway_node.block_spec.gateway_transit.provider_socket_name
    pins = selected.authority_context
    require_pinned_health_coverage(stores, registry, graph=graph, authored=pins.authored_graph_id,
        projection=pins.realized_projection_id, side=CurrentReceiverSource.CURRENT, workload=configured,
        gateway=gateway_configured, transit_socket=transit_socket, keys=keys,
        refuse=lambda: CurrentHealthObservationDenied('configured verifier is unavailable'))
    product = stores.registered_products.get(workspace, product_reference_in_node(gateway_node))
    return gateway_node, product, transit_socket, configured, gateway_configured


def _authorize(uow, context, *, request, keys, scopes, now):
    authorities = []
    for role, key, factory in zip(('transit', 'workload'), keys,
            (GatewayNodeHealthReadTransitSigningAuthority, WorkloadNodeHealthReadSigningAuthority)):
        command = AuthorizeSecretUse(workspace_id=context.workspace_id, reference=key.private_key_reference,
            intent=health_signing_intent_for(key.purpose), actor_subject=context.actor_id,
            correlation_id=f'health-observation.{role}.{request.canonical_digest().value}',
            requested_at=now, actor_scopes=scopes, operation_id=request.request_id)
        use, provider = authorize_secret_use_in_unit_of_work(uow, command)
        authorities.append(factory(key.public_key, secret_resolution_grant_for(use, provider=provider)))
    return tuple(authorities)


def _delegations(request, gateway_target, keys, issued, expires, ids):
    fields = dict(canonicalization=NodeControlCanonicalization.JCS_RFC8785_V1, target=request.target,
        authority_context=request.authority_context, kind=request.kind, declaration_identity=request.declaration_identity,
        request_id=request.request_id, request_digest=request.canonical_digest(), issued_at=issued, not_before=issued,
        expires_at=expires)
    transit = DelegatedGatewayReceiverHealthReadTransitGrant(profile=DelegatedGatewayReceiverHealthReadTransitGrantProfile.V2,
        purpose=keys[0].purpose, issuer=keys[0].issuer, key_id=keys[0].key_id, attempt_id=request.request_id,
        gateway_target=gateway_target, jti=ids(), **fields)
    workload = DelegatedWorkloadReceiverHealthReadGrant(profile=DelegatedWorkloadReceiverHealthReadGrantProfile.V2,
        purpose=keys[1].purpose, issuer=keys[1].issuer, key_id=keys[1].key_id,
        audience=receiver_node_control_audience(request.target), jti=ids(), **fields)
    return transit, workload


def _credentials(uow, context, policy, request, runtime_authority, requested_at, scopes):
    stores = uow.stores
    workspace = context.workspace_id
    if runtime_authority is None:
        raise CurrentHealthObservationDenied('current runtime authority unavailable')
    try:
        authority = stores.runtime_authorities.get_active_for_update(workspace, runtime_authority)
        assignment = stores.managed_runtime_assignments.select(workspace_id=workspace,
            runtime_id=request.target.runtime_id.value, authority=authority, capability_policy=policy.capability_policy)
        if assignment is None:
            raise CurrentHealthObservationDenied('management assignment unavailable')
        keys = tuple(stores.delegation_signing_keys.require_unambiguous_active(workspace, purpose) for purpose in _PURPOSES)
        authorities = _authorize(uow, context, request=request, keys=keys, scopes=scopes, now=requested_at)
    except (DelegationSigningKeyError, SecretProviderRegistrationError, RuntimeAuthorityRegistrationError):
        raise CurrentHealthObservationDenied('signing or runtime authority unavailable') from None
    digest = permission_fingerprint(dict(assignment=assignment.descriptor(),
        signers=[k.registration_id for k in keys],
        authorizations=[a.resolution_grant.authorization_id for a in authorities]))
    return keys, authorities, digest


class CurrentHealthObservationService:
    def __init__(self, unit_of_work_factory, *, effect_policy, health_receiver_decoders, dispatcher=None,
            clock=_now, id_factory=None):
        if type(effect_policy) is not CurrentWorkspaceEffectPolicy or type(health_receiver_decoders) is not HealthReceiverDecoders:
            raise CurrentHealthObservationUnavailable('current health policy unavailable')
        self._uow = unit_of_work_factory
        self._policy = effect_policy
        self._decoders = health_receiver_decoders
        self._dispatcher = dispatcher
        self._clock = clock
        self._id = id_factory or (lambda: uuid4().hex)

    def receipt(self, context, *, observation_id):
        _validate_identity(context)
        try:
            require_identifier(observation_id)
        except ValueError:
            raise CurrentHealthObservationInvalid('invalid observation identifier') from None
        with self._uow() as uow:
            _require_access(self._policy, uow, context, _READ)
            record = uow.stores.current_health_observations.get(context, observation_id)
        if record is None:
            raise CurrentHealthObservationNotFound('observation unavailable')
        return record.public()

    async def observe(self, context, *, node_id, provider_socket_name, health_kind, idempotency_key):
        _validate_identity(context)
        try:
            for field in (node_id, provider_socket_name, idempotency_key):
                require_identifier(field)
            kind = NodeHealthReadKind(health_kind)
        except (ValueError, TypeError):
            raise CurrentHealthObservationInvalid('invalid observation request') from None
        intent = dict(node_id=node_id, provider_socket_name=provider_socket_name, health_kind=kind.value)
        with self._uow() as uow:
            stores = uow.stores
            stores.graphs.lock_receiver_lifecycle(context.workspace_id)
            _require_access(self._policy, uow, context, _READ)
            existing = stores.current_health_observations.by_key(context, idempotency_key)
            if existing is not None:
                if any(existing.intent[name] != value for name, value in intent.items()):
                    raise CurrentHealthObservationConflict('observation key has a different target')
                return existing.public()
            if self._dispatcher is None:
                raise CurrentHealthObservationUnavailable('current health transport unavailable')
            scopes = _require_access(self._policy, uow, context, _DISPATCH)
            observation_id, now = self._id(), self._clock()
            try:
                graph_record, graph, selected, request = _load_current(uow, context, observation_id,
                    node_id, provider_socket_name, kind)
            except (KeyError, ManagementHealthTargetProjectionError):
                raise CurrentHealthObservationConflict('no matching Current health receiver') from None
            authority = graph.runtimes[selected.receiver.runtime_id.value].authority_ref
            keys, authorizations, fingerprint = _credentials(uow, context, self._policy, request, authority, now, scopes)
            try:
                gateway, product, socket, configured, gateway_configured = _signers(
                    stores, context.workspace_id, graph, selected, self._decoders, keys)
            except ProductRegistrationError:
                raise CurrentHealthObservationDenied('configured receiver product unavailable') from None
            issued = int(datetime.fromisoformat(now).timestamp())
            expires = issued + min(MAX_WORKLOAD_NODE_HEALTH_READ_GRANT_LIFETIME_SECONDS,
                MAX_GATEWAY_NODE_HEALTH_READ_TRANSIT_GRANT_LIFETIME_SECONDS)
            transit, workload = _delegations(request, selected.gateway, keys, issued, expires, self._id)
            proposal = CurrentHealthObservationDispatch(observation_id, context.actor_id, request, configured.declaration,
                selected.gateway, selected.ingress, transit, workload, *authorizations, gateway, product, socket,
                configured, gateway_configured)
            intent.update(current_revision=graph_record.version, request=request.descriptor(), request_digest=request.canonical_digest().value,
                authority_fingerprint=fingerprint)
            stored = stores.current_health_observations.reserve(context, observation_id, idempotency_key,
                graph_record.graph_id, selected.authority_context.realized_projection_id, intent, now)
            uow.commit()
        invocations = _ObservationInvocations(self, context, stored, proposal, authority)
        try:
            result = await self._dispatcher.dispatch(proposal, invocations=invocations)
            try:
                ReceiverHealthReadResultCodec(request, configured.declaration).encode(result)
            except ValueError:
                raise CurrentHealthObservationTransportError('malformed-response') from None
        except (_AdmissionStopped, CurrentHealthObservationTransportError) as error:
            return invocations.finish(reason=error.reason)
        except Exception:
            # Unknown delivery remains uncertain after an admitted gateway send.
            return invocations.finish(reason='interrupted')
        return invocations.finish(outcome=result.outcome.value)


@dataclass(frozen=True, slots=True, repr=False)
class _Permit:
    observation_id: str
    stage: str


class _ObservationInvocations:
    control_error = _AdmissionStopped

    def __init__(self, owner, context, record, proposal, runtime_authority):
        self.owner = owner
        self.context = context
        self.record = record
        self.proposal = proposal
        self.runtime_authority = runtime_authority
        self.permit = None

    def admit(self, kind, *, authorization_id=None):
        proposal = self.proposal
        steps = {
            'reserved': ('secret-resolution', proposal.transit_authority.resolution_grant.authorization_id, 'transit-admitted'),
            'transit-returned': ('secret-resolution', proposal.workload_authority.resolution_grant.authorization_id, 'workload-admitted'),
            'workload-returned': ('signed-health-transport', None, 'send-admitted'),
        }
        with self.owner._uow() as uow:
            stores = uow.stores
            stores.graphs.lock_receiver_lifecycle(self.context.workspace_id)
            workspace = stores.workspaces.get_for_no_key_update(self.context.workspace_id)
            record = stores.current_health_observations.get(self.context, self.record.observation_id, lock=True)
            if record is None or steps.get(record.stage, (None, None, None))[:2] != (kind, authorization_id) or record.stage not in steps:
                raise _AdmissionStopped('authorization-changed')
            if (workspace.current_graph_id, workspace.current_realized_projection_id) != (record.graph_id, record.projection_id):
                raise _AdmissionStopped('current-changed')
            current_time = datetime.fromisoformat(self.owner._clock())
            if current_time < datetime.fromisoformat(record.requested_at):
                raise _AdmissionStopped('clock-regressed')
            if int(current_time.timestamp()) >= proposal.transit_grant.expires_at:
                raise _AdmissionStopped('deadline-expired')
            try:
                scopes = _require_access(self.owner._policy, uow, self.context, _DISPATCH)
                _, _, fingerprint = _credentials(uow, self.context, self.owner._policy, proposal.request,
                    self.runtime_authority, record.requested_at, scopes)
            except CurrentHealthObservationDenied:
                raise _AdmissionStopped('authorization-changed') from None
            if fingerprint != record.intent['authority_fingerprint']:
                raise _AdmissionStopped('authorization-changed')
            stage = steps[record.stage][2]
            stores.current_health_observations.advance(record, stage)
            uow.commit()
        self.permit = _Permit(record.observation_id, stage)
        return self.permit

    def _completion_time(self, record):
        # PostgreSQL receipts carry causal ordering. The wall clock can step
        # backwards, so a completion's recorded time is at least its reservation.
        now = self.owner._clock()
        return now if datetime.fromisoformat(now) >= datetime.fromisoformat(record.requested_at) else record.requested_at

    def record_outcome(self, permit, disposition):
        if type(permit) is not _Permit or permit is not self.permit or disposition not in ('returned', 'unknown'):
            raise _AdmissionStopped('interrupted')
        stages = {'transit-admitted': 'transit-returned', 'workload-admitted': 'workload-returned',
            'send-admitted': 'send-returned'}
        with self.owner._uow() as uow:
            store = uow.stores.current_health_observations
            record = store.get(self.context, permit.observation_id, lock=True)
            if record is None or record.stage != permit.stage:
                raise _AdmissionStopped('interrupted')
            if disposition == 'returned':
                store.advance(record, stages[record.stage])
            else:
                stage = 'uncertain' if record.stage == 'send-admitted' else 'failed'
                store.advance(record, stage, reason='interrupted', now=self._completion_time(record))
            uow.commit()
        self.permit = None

    def finish(self, *, reason=None, outcome=None):
        with self.owner._uow() as uow:
            store = uow.stores.current_health_observations
            record = store.get(self.context, self.record.observation_id, lock=True)
            if record.stage not in STAGES:
                return record.public()
            if outcome is not None and record.stage == 'send-returned':
                completed = store.advance(record, 'observed', now=self._completion_time(record), outcome=outcome)
            else:
                sent = record.stage in ('send-admitted', 'send-returned')
                completed = store.advance(record, 'uncertain' if sent else 'failed',
                    now=self._completion_time(record), reason=reason or 'malformed-response')
            uow.commit()
        return completed.public()
