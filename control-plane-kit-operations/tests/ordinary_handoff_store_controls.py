"""Historical ownership controls for a completed two-worker HTTP sample."""
from dataclasses import replace

from psycopg.types.json import Jsonb

from control_plane_kit_core.policies import PolicyScope
from control_plane_kit_operations.execution_invocations import ExecutionInvocationConflict, ExecutionInvocationKind
from control_plane_kit_operations.postgres.current_data_validation import CurrentRowDrift
from control_plane_kit_operations.postgres.execution import validate_execution_invocation_rows
from control_plane_kit_operations.postgres.run_graph_read import RunGraphSnapshot
from control_plane_kit_operations.postgres.schema import install_schema
from control_plane_kit_operations.read_services.run_graph import RunGraphReadError, RunGraphReadService
from tests.draft_catalogue_fixture import principal


def assert_handoff_store_ownership(case, command, locator):
    marker = case.marker
    with case.connect() as restarted:
        install_schema(restarted)
    reader = principal(scopes=(PolicyScope.INSTANCE_WORKSPACE_READ,)).command_context(case.workspace)
    graph = RunGraphReadService(case.unit_of_work).read(case.workspace, case.run_id,
        activity_id=marker.activity_id, context=reader).descriptor()
    commands = {record["command_id"]: record for record in graph["commands"]}
    calls = graph["invocations"]
    case.assertEqual(len(calls), 4)
    acquisition, = [call for call in calls if call["kind"] == "ordinary-verification-acquisition"]
    case.assertEqual(acquisition["invocation_id"], locator["original_dispatch_id"])
    for call in calls:
        case.assertEqual((call["attempt"], call["outcome"]), (marker.attempt, "returned"))
        expected_worker = case.worker.subject_id if call is acquisition else case.b.subject_id
        case.assertEqual(commands[call["command_id"]]["worker_id"], expected_worker)

    # Exercise both sides of the link. Rebinding a check to an unrelated
    # command by B must fail. Moving A's acquisition onto B's actual command
    # must also fail even though every remaining reference would then match B.
    for corrupt_acquisition in (False, True):
        with case.subTest(corrupt_acquisition=corrupt_acquisition), case.unit_of_work() as uow:
            stores = uow.stores
            store = stores.execution
            rows = store.ordinary_verification_invocations(marker, case.old_port.profile)
            check, = [row for row in rows if row.kind is ExecutionInvocationKind.ORDINARY_VERIFICATION_CHECK]
            case.assertEqual(check.command.idempotency_key, command.execution.idempotency_key.value)
            if corrupt_acquisition:
                old, forged = marker, replace(marker, command=check.command)
            else:
                receipt = store.command_receipt_for_idempotency(case.run_id, check.command.idempotency_key)
                unrelated = store.add_command_receipt(replace(receipt, idempotency_key="unrelated-verification-command"))
                old, forged = check, replace(check, command=replace(check.command, idempotency_key=unrelated.idempotency_key))
            changed = stores.connection.execute("UPDATE cpk_execution_command_invocations SET invocation_id=%s, "
                "command_key=%s,parent_fingerprint=%s,descriptor=%s WHERE invocation_id=%s", (forged.invocation_id,
                forged.command.idempotency_key, forged.command.intent_fingerprint, Jsonb(forged.descriptor()), old.invocation_id))
            case.assertEqual(changed.rowcount, 1)
            with case.assertRaises(ExecutionInvocationConflict):
                store.ordinary_verification_invocations(forged if corrupt_acquisition else marker, case.old_port.profile)
            with case.assertRaises(ExecutionInvocationConflict):
                store.command_invocation(forged.command, forged.invocation_id)
            with case.assertRaises(RunGraphReadError) as rejected:
                RunGraphSnapshot(stores).read(case.workspace, case.run_id, marker.activity_id)
            case.assertEqual(rejected.exception.category, "unavailable")
            with case.assertRaises(CurrentRowDrift):
                validate_execution_invocation_rows(stores.connection)
