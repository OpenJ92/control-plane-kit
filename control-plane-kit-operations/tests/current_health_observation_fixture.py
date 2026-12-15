"""Disposable historical Current graph for Operations and packaged transport qualification."""
from dataclasses import replace
from uuid import uuid4

from control_plane_kit_core.identity import AuthenticatedPrincipal
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_core.runtime_authority import RuntimeAuthorityReference
from control_plane_kit_core.types import RuntimeKind
from control_plane_kit_operations import (
    GrantManagedRuntimeAccess, GrantWorkspacePermissions, ManagedRuntimeAssignmentCommandService,
    ManagedRuntimeCapability, ManagedRuntimeCapabilityPolicy, RevokeWorkspacePermissions,
    WorkspaceAdministrationPolicy, WorkspaceContextResolver, WorkspacePermissionCommandService,
)
from control_plane_kit_operations.effect_permissions import CurrentWorkspaceEffectPolicy
from control_plane_kit_operations.planning import DesiredGraphCommandService, SetDesiredGraph
from control_plane_kit_operations.records import OperationSessionRecord, OperationSessionStatus
from control_plane_kit_operations.receiver_lifecycle import ReceiverLifecycleExpectation, _receiver_workspace_pins
from control_plane_kit_operations.runtime_authorities import (LocalDockerSocketAuthority, RegisterRuntimeAuthorityCommand,
    RuntimeAuthorityRegistrationService)
from control_plane_kit_operations.workflows import IdempotencyKey
from tests import health_receiver_trust_fixture as trust
from tests.postgres_health_effect_start_fixture import PostgresHealthEffectStartFixture
from tests.test_postgres_workspace_permissions import PostgresWorkspacePermissionTests as _Workspace


class CurrentHealthObservationFixture:
    initialize_workspace = _Workspace.setUp
    connect = _Workspace.connect
    unit_of_work = _Workspace.unit_of_work
    clock = staticmethod(_Workspace.clock)

    def setUp(self):
        self.initialize_workspace()
        (_, _, _, desired, _), documents, _ = trust.context(self, receiver=True)
        graph = desired.graph
        graph = replace(graph, runtimes={'docker': replace(graph.runtimes['docker'],
            authority_ref=RuntimeAuthorityReference('local-docker'))})
        contract = trust.api(self)
        decoders = contract.HealthReceiverDecoders(trust.bindings(contract, documents, trust.ByteDecoder(contract)))
        prepare_current_health_graph(self, graph=graph, documents=documents,
            public_keys={family: trust.public_key(family) for family in ('transit','workload')},
            decoders=decoders, identity=self.member)

    def revoke_signing(self):
        self.permissions.revoke(RevokeWorkspacePermissions(self.admin_context, 'workspace-a', self.member,
            (PolicyScope.DELEGATION_KEY_USE,), 1, IdempotencyKey('revoke-signing')))


def prepare_current_health_graph(fixture, *, graph, documents, public_keys, decoders, identity):
    f = fixture
    f.administration_policy = WorkspaceAdministrationPolicy('installation-a', (f.admin,), (f.admin, identity))
    f.admin_context = f.administration_policy.authorize(AuthenticatedPrincipal(f.admin))
    f.permissions = WorkspacePermissionCommandService(f.unit_of_work, administration_policy=f.administration_policy,
        clock=f.clock, id_factory=lambda: uuid4().hex)
    f.permissions.initialize(f.admin_context, idempotency_key=IdempotencyKey('installation'))
    scopes = (PolicyScope.INSTANCE_WORKSPACE_READ, PolicyScope.NODE_CONTROL_READ, PolicyScope.NODE_CONTROL_EXECUTE,
              PolicyScope.DELEGATION_KEY_USE, PolicyScope.SECRET_PROVIDER_USE)
    f.permissions.grant(GrantWorkspacePermissions(f.admin_context,'workspace-a', identity, scopes,
        0, IdempotencyKey('grant-observation')))
    f.actor = WorkspaceContextResolver(f.unit_of_work,installation_id='installation-a').resolve(
        AuthenticatedPrincipal(identity), 'workspace-a')
    f.capability_policy = ManagedRuntimeCapabilityPolicy('installation-a', (ManagedRuntimeCapability('test-docker'),))
    f.effect_policy = CurrentWorkspaceEffectPolicy('installation-a', f.capability_policy)
    f.decoders = decoders
    runtime = graph.runtimes['docker']
    authority = RuntimeAuthorityRegistrationService(f.unit_of_work).register(RegisterRuntimeAuthorityCommand(
        workspace_id='workspace-a', authority_ref=runtime.authority_ref, runtime_kind=RuntimeKind.DOCKER,
        authority=LocalDockerSocketAuthority(), admitted_by=f.admin.subject_id, admitted_at=f.clock(),
        actor_scopes=(PolicyScope.RUNTIME_AUTHORITY_REGISTER,)))
    ManagedRuntimeAssignmentCommandService(f.unit_of_work, administration_policy=f.administration_policy,
        capability_policy=f.capability_policy, clock=f.clock, id_factory=lambda: uuid4().hex).grant(GrantManagedRuntimeAccess(f.admin_context, 'workspace-a',
            runtime.runtime_id,runtime.authority_ref, authority.registration_id,'test-docker',0,IdempotencyKey('assign')))
    trust.register_products(f, documents)
    with f.unit_of_work() as uow:
        workspace = uow.stores.workspaces.get('workspace-a')
        f.initial_current = (workspace.current_graph_id, workspace.current_realized_projection_id)
        uow.stores.activity_history.add_session(OperationSessionRecord('observation-setup', 'workspace-a',
            f.admin.subject_id,'Observation Current fixture',OperationSessionStatus.OPEN, f.clock()))
        uow.commit()
    DesiredGraphCommandService(f.unit_of_work, clock=f.clock, id_factory=lambda:uuid4().hex).execute(SetDesiredGraph(
        'observation-setup','workspace-a',f.admin.subject_id,graph,workspace.desired_graph_id,IdempotencyKey('desired'),
        expected_desired_realized_projection_id=workspace.desired_realized_projection_id,
        expected_desired_graph_revision=workspace.desired_graph_revision,
        proposed_graph_id='observed-current', receiver_lifecycle=ReceiverLifecycleExpectation(**_receiver_workspace_pins(workspace))))
    # This test's explicit premise is a previously deployed Current; this fixture
    # does not exercise advancement or project a successful run from these rows.
    f.connection.execute('UPDATE cpk_workspaces SET current_graph_id=desired_graph_id, '
        'current_realized_projection_id=desired_realized_projection_id WHERE workspace_id=%s', ('workspace-a',))
    PostgresHealthEffectStartFixture.seed_health_registrations(f, public_keys=public_keys)
