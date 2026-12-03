import unittest
from unittest.mock import Mock

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.read_services import RunGraphReadError, RunGraphReadService
from tests.draft_catalogue_fixture import principal


class RunGraphAuthorityTests(unittest.TestCase):
    def test_caller_authority_precedes_any_snapshot(self):
        factory = Mock()
        reader = RunGraphReadService(factory)
        for context in (
            principal(scopes=()).command_context("workspace-a"),
            principal("other", scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("other"),
            None,
        ):
            with self.subTest(context=context), self.assertRaises(RunGraphReadError) as caught:
                reader.read("workspace-a", "run-a", context=context)
            self.assertEqual(caught.exception.category, "forbidden")
        factory.assert_not_called()

    def test_invalid_coordinates_and_storage_errors_do_not_disclose_inputs(self):
        factory = Mock(side_effect=RuntimeError("private-marker"))
        reader = RunGraphReadService(factory)
        context = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context("workspace-a")
        for run_id, activity_id in (("bad id", None), ("run-a", "bad id")):
            with self.assertRaises(RunGraphReadError) as caught:
                reader.read("workspace-a", run_id, activity_id=activity_id, context=context)
            self.assertEqual(caught.exception.category, "malformed")
        factory.assert_not_called()
        with self.assertRaises(RunGraphReadError) as caught:
            reader.read("workspace-a", "run-a", context=context)
        self.assertEqual(caught.exception.category, "unavailable")
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn("private-marker", str(caught.exception))
