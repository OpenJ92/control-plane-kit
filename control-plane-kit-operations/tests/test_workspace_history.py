"""#2186 · Read saved revisions and actual runs in one workspace timeline."""
import unittest
from unittest.mock import patch

from control_plane_kit_core.operations import ActivityRunStatus
from control_plane_kit_core.operations.lifecycle import ActivityEventKind
from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.postgres import PostgresUnitOfWork
from control_plane_kit_operations.read_services import revision_history
from control_plane_kit_operations.read_services.run_graph import RunGraphReadService, RunGraphReadError
from control_plane_kit_operations.records import ActivityEventRecord
from draft_catalogue_fixture import NOW, principal
from tests.receiver_authoring_context_fixture import ReceiverAuthoringContextFixture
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

    def test_seek_between_equal_timestamp_runs_and_recheck_authority(self):
        draft = self.selected()
        plan = self.plan(self.program().prepare(self.prepare_command(draft)))
        for label in ("a", "c"):
            self.recorded_run(plan, label)
        service = self.service()
        first = service.read("workspace-a", context=reader(), limit=2)
        cursor = first.next_cursor
        self.assertEqual(first.items[-1]["run_id"], "run-a")
        for label in ("0", "b"):
            self.recorded_run(plan, label)
        continued = service.read("workspace-a", context=reader(), cursor=cursor)
        self.assertEqual([item["run_id"] for item in continued.items], ["run-b", "run-c"])
        fresh = service.read("workspace-a", context=reader())
        self.assertEqual([item["run_id"] for item in fresh.items[1:]],
                         ["run-0", "run-a", "run-b", "run-c"])
        revoked = principal(scopes=()).command_context("workspace-a")
        before = self.history_truth()
        for workspace, context, position, limit, status in (
                ("workspace-a", revoked, cursor, 1, 403),
                ("workspace-a", reader("workspace-b"), cursor, 1, 403),
                ("workspace-b", reader("workspace-b"), cursor, 1, 400),
                ("workspace-a", reader(), {"marker": "private-marker"}, 1, 400),
                ("workspace-a", reader(), None, True, 400),
                ("workspace-a", reader(), None, 11, 400)):
            with self.assertRaises(revision_history.WorkspaceHistoryReadError) as error:
                self.service(lambda: self.fail("must refuse before a read")).read(
                    workspace, context=context, cursor=position, limit=limit)
            self.assertEqual(error.exception.status, status)
            self.assertNotIn("private-marker", str(error.exception))
        self.assertEqual(service.read("workspace-b", context=reader("workspace-b")).items, ())
        with self.assertRaises(RunGraphReadError) as error:
            RunGraphReadService(self.unit_of_work).read("workspace-a", "run-a", context=revoked)
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.history_truth(), before)

    def test_read_only_snapshot_and_bounded_return_as_history_grows(self):
        draft = self.selected()
        plan = self.plan(self.program().prepare(self.prepare_command(draft)))
        self.recorded_run(plan, "a")
        self.recorded_run(plan, "b")
        sizes = []
        for size in (0, 12):
            for i in range(size):
                self.recorded_run(plan, f"c-{i}")
            factory, observations = ReceiverAuthoringContextFixture.measured_factory(self)
            page = self.service(factory).read("workspace-a", context=reader(), limit=2)
            self.assertEqual(len(page.items), 2)
            self.assertIsNotNone(page.next_cursor)
            observed, = observations
            self.assertEqual(observed.observation_failures, [])
            self.assertEqual(set(observed.modes), {("repeatable read", "on")})
            self.assertTrue(observed.connection.closed)
            self.assertEqual(observed.data_reads, 1)
            self.assertEqual(observed.rows, 3)
            sizes.append(observed.value_bytes)
        self.assertEqual(sizes[0], sizes[1])

    def test_success_and_verified_advancement_remain_distinct(self):
        import test_revision_history_advancement as receipts
        fixture = receipts.RevisionHistoryAdvancementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        service = self.service(fixture.fixture.unit_of_work)

        def run_marker():
            page = service.read("workspace-a", context=reader())
            # The workspace includes the deployment that established the old
            # Current, even though that deployment targeted another graph.
            original, run = [item for item in page.items if item["kind"] == "run"]
            origin = fixture.fixture.origin_acceptance
            self.assertEqual(original["run_id"], origin.run_id)
            self.assertEqual(original["advancement"]["state"], "accepted")
            self.assertEqual(original["advancement"]["receipt"]["event_id"], origin.event.event_id)
            self.assertEqual(run["run_id"], fixture.fixture.command().run_id)
            return run

        before = run_marker()
        self.assertEqual(before["advancement"]["state"], "none-recorded")
        self.assertEqual(before["source"]["state"], "unavailable")
        accepted = fixture.accepted()
        after = run_marker()
        self.assertEqual(before["run_id"], after["run_id"])
        self.assertEqual(after["advancement"]["state"], "accepted")
        self.assertEqual(after["advancement"]["receipt"]["event_id"], accepted.event.event_id)

    def test_snapshot_failure_does_not_disclose_private_input(self):
        def unavailable():
            raise RuntimeError("private-marker")

        with self.assertRaises(revision_history.WorkspaceHistoryReadError) as error:
            self.service(unavailable).read("workspace-a", context=reader())
        self.assertEqual(error.exception.status, 409)
        self.assertNotIn("private-marker", str(error.exception))
        self.assertIsNone(error.exception.__cause__)
        self.assertIsNone(error.exception.__context__)
