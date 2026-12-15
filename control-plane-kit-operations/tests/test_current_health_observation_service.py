"""One committed observation permits one correlated, ordered send."""
import asyncio
import importlib
import unittest

from control_plane_kit_core.receiver_health_read_results import ReceiverHealthReadResult
from control_plane_kit_core.node_health_read_results import NodeHealthReadOutcome
from tests.current_health_observation_fixture import CurrentHealthObservationFixture


class CurrentHealthObservationExecutionTests(CurrentHealthObservationFixture, unittest.TestCase):
    def test_duplicate_and_fresh_reader_share_one_observation(self):
        service = self.service()
        self.calls = []
        command = dict(node_id='api', provider_socket_name='http', health_kind='liveness', idempotency_key='request-a')
        result = asyncio.run(service.observe(self.actor, **command))
        self.assertEqual(result['status'], 'observed')
        self.assertEqual(result['outcome'], 'healthy')
        self.assertEqual(result['current_graph_id'], 'observed-current')
        self.assertEqual(len(self.calls), 1)
        fresh = self.service(offline=True)
        self.assertEqual(asyncio.run(fresh.observe(self.actor, **command)), result)
        self.assertEqual(fresh.receipt(self.actor, observation_id=result['observation_id']), result)
        self.assertEqual(len(self.calls), 1)

    def test_revocation_between_keys_blocks_send_and_leaves_a_readable_reason(self):
        self.calls = []
        self.revoke_after_first = True
        result = asyncio.run(self.service().observe(self.actor, node_id='api', provider_socket_name='http',
            health_kind='liveness', idempotency_key='revoked'))
        self.assertEqual(self.calls, [])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'authorization-changed')
        self.assertIsNone(result['outcome'])
        self.assertEqual(self.service(offline=True).receipt(self.actor, observation_id=result['observation_id']),result)

    def test_lost_send_reply_remains_uncertain_and_cannot_send_twice(self):
        self.calls = []
        self.lose_reply = True
        service = self.service()
        command = dict(node_id='api', provider_socket_name='http', health_kind='liveness',
            idempotency_key='lost-send')
        result = asyncio.run(service.observe(self.actor, **command))
        self.assertEqual((result['status'], result['outcome']), ('uncertain', None))
        self.assertEqual(asyncio.run(service.observe(self.actor, **command)), result)
        self.assertEqual(self.calls, [result['observation_id']])

    def test_same_key_cannot_retarget_and_foreign_principal_cannot_read_receipt(self):
        import control_plane_kit_operations.current_health_observations as api
        from control_plane_kit_core.identity import AuthenticatedPrincipal
        from control_plane_kit_core.policies import PolicyScope
        from control_plane_kit_operations import GrantWorkspacePermissions, WorkspaceContextResolver
        from control_plane_kit_operations.workflows import IdempotencyKey

        self.calls = []
        service = self.service()
        command = dict(node_id='api', provider_socket_name='http', health_kind='liveness',
            idempotency_key='one-target')
        original = asyncio.run(service.observe(self.actor, **command))
        with self.assertRaises(api.CurrentHealthObservationConflict):
            asyncio.run(service.observe(self.actor, **(command | {'node_id': 'gateway'})))
        self.permissions.grant(GrantWorkspacePermissions(self.admin_context, 'workspace-a', self.admin,
            (PolicyScope.INSTANCE_WORKSPACE_READ,), 0, IdempotencyKey('admin-read')))
        other = WorkspaceContextResolver(self.unit_of_work, installation_id='installation-a').resolve(
            AuthenticatedPrincipal(self.admin), 'workspace-a')
        with self.assertRaises(api.CurrentHealthObservationNotFound):
            service.receipt(other, observation_id=original['observation_id'])
        self.assertEqual(self.calls, [original['observation_id']])

    def service(self, *, offline=False):
        service_type = getattr(importlib.import_module('control_plane_kit_operations'), 'CurrentHealthObservationService', None)
        self.assertIsNotNone(service_type, 'missing one-shot Current observation command')
        return service_type(self.unit_of_work, effect_policy=self.effect_policy,
            health_receiver_decoders=self.decoders, dispatcher=None if offline else self)

    async def dispatch(self, item, *, invocations):
        for family in (item.transit_authority, item.workload_authority):
            permit = invocations.admit('secret-resolution', authorization_id=family.resolution_grant.authorization_id)
            invocations.record_outcome(permit, 'returned')
            if family is item.transit_authority and getattr(self, 'revoke_after_first', False):
                self.revoke_signing()
        permit = invocations.admit('signed-health-transport')
        self.calls.append(item.observation_id)
        if getattr(self, 'lose_reply', False):
            invocations.record_outcome(permit, 'unknown')
            raise RuntimeError('private receiver exception')
        result = ReceiverHealthReadResult(item.request, item.declaration, NodeHealthReadOutcome.HEALTHY)
        invocations.record_outcome(permit, 'returned')
        return result
