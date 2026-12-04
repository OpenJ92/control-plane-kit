"""A successor command is a distinct receipt bound to one approved replacement."""

import hashlib
import unittest
from types import SimpleNamespace

from control_plane_kit_core.identity import PrincipalIdentity, PrincipalKind
from control_plane_kit_operations import prepared_runtime_invocations as runtime
from control_plane_kit_operations.execution_invocations import ExecutionInvocationKind


class PreparedHandoffBindingTests(unittest.TestCase):
    def test_linked_worker_must_match_every_identity_on_the_approval(self):
        handoff_id = "prepared-handoff:" + "a" * 64
        subject = PrincipalIdentity("realm", "worker-b", PrincipalKind.WORKER)
        reference = SimpleNamespace(run_id="run", idempotency_key="old", intent_fingerprint="command-digest")
        marker = SimpleNamespace(kind=ExecutionInvocationKind.PREPARED_RUNTIME_DISPATCH, command=reference, activity_id="replace", attempt=1,
            invocation_id="a" * 64, workspace_id="workspace", request_fingerprint="intent", target_fingerprint="target")
        original = SimpleNamespace(worker_id="worker-a", generation=1)
        successor = SimpleNamespace(worker_id="worker-b", generation=2)
        receipt = dict(profile="prepared-runtime-replacement-handoff-v1", handoff_id=handoff_id, workspace_id="workspace", request_id="request",
            plan_id="plan", run_id="run", activity_id="replace", attempt=1,
            original_dispatch_id="a" * 64, original_command_key_digest=hashlib.sha256(b"old").hexdigest(),
            original_command_fingerprint="command-digest", original_request_fingerprint="intent", target_fingerprint="target",
            original_worker_id="worker-a",
            original_generation=1, next_worker_id="worker-b", next_generation=2,
            next_worker_identity=subject.descriptor())
        def verify(value):
            runtime.require_handoff_worker(value, handoff_id=handoff_id, marker=marker,
                request_id="request", plan_id="plan", original_fence=original, next_fence=successor,
                subject=subject, command_key=runtime.handoff_dispatch_command_key(handoff_id))
        verify(receipt)
        for key in receipt:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    verify({**receipt, key: None})
