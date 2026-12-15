"""#2186 · Read saved revisions and actual runs in one workspace timeline."""
import unittest
from unittest.mock import patch

from control_plane_kit_core.operations import ActivityRunStatus
from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.postgres import PostgresUnitOfWork
from control_plane_kit_operations.read_services import revision_history
from control_plane_kit_operations.read_services.run_graph import RunGraphReadService
from control_plane_kit_operations.records import ActivityEventRecord
from draft_catalogue_fixture import NOW, principal
from revision_history_fixture import RevisionHistoryFixture


def reader(workspace="workspace-a"):
    return principal(workspace, scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(workspace)


class WorkspaceHistoryTests(RevisionHistoryFixture, unittest.TestCase):
    def service(self, factory=None):
        service = getattr(revision_history, "WorkspaceHistoryReadService", None)
        self.assertIsNotNone(service, "missing workspace chronology across drafts and runs")
        return service(factory or self.unit_of_work)

    def recorded_run(self, plan, label):
        run = self.add_attempt(plan, label, status=ActivityRunStatus.CANCELLED)
        with self.unit_of_work() as uow:
            for position, kind in enumerate((ActivityEventKind.RUN_OPENED, ActivityEventKind.RUN_CANCELLED), 1):
                uow.stores.execution.add_event(ActivityEventRecord(
                    f"event-{label}-{position}", run.run_id, position, kind, NOW))
            uow.commit()
        return run

    def test_same_instant_revision_and_run_boundary_and_exact_source(self):
        draft = self.selected()
        plan = self.plan(self.program().prepare(self.prepare_command(draft)))
        self.catalogue().execute(self.revise_command(draft))
        inline = self.clone_plan(plan, plan_id="inline", session_id=self.start_session("workspace-a"))
        for label in ("b", "a"):
            self.recorded_run(plan, label)
        self.recorded_run(inline, "inline")
        before = self.history_truth()
        service = self.service()
        with patch.object(PostgresUnitOfWork, "commit", side_effect=AssertionError("read committed")):
            first = service.read("workspace-a", context=reader(), limit=2)
            second = service.read("workspace-a", context=reader(), limit=2, cursor=first.next_cursor)
            last = service.read("workspace-a", context=reader(), limit=2, cursor=second.next_cursor)
            self.assertEqual([(m["kind"], m["draft_id"], m["revision"]) for m in first.items],
                             [("revision", draft.draft_id, 1), ("revision", draft.draft_id, 2)])
            runs = second.items + last.items
            self.assertEqual([m["run_id"] for m in runs], ["run-a", "run-b", "run-inline"])
            self.assertEqual([m["source"]["revision"] for m in runs], [1, 1, None])
            self.assertEqual(runs[2]["source"]["state"], "unavailable")
            self.assertEqual(len({m["created_at"] for m in first.items + runs}), 1)
            self.assertTrue(all(m["advancement"]["state"] == "none-recorded" for m in runs))
            self.assertIsNone(last.next_cursor)
            graph = RunGraphReadService(self.unit_of_work)
            for marker in runs:
                self.assertEqual(marker["kind"], "run")
                detail = graph.read("workspace-a", marker["run_id"], context=reader())
                self.assertEqual((detail.run_id, detail.plan_id), (marker["run_id"], marker["plan_id"]))
        self.assertEqual(before, self.history_truth())
