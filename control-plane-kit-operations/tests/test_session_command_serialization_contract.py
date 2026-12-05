from __future__ import annotations

import ast
import json
from pathlib import Path
import unittest


CONTRACT_PATH = Path(__file__).resolve().parents[1] / "session-command-serialization.json"
SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "control_plane_kit_operations"
EXPECTED_ROLES = (
    "command-identity",
    "session-lifecycle",
    "workspace-graph",
    "dependent-truth",
    "action-ordinal",
)
EXPECTED_COMMANDS = {
    "start-operation-session",
    "close-operation-session",
    "cancel-operation-session",
    "record-operation-action",
    "create-desired-topology-draft",
    "revise-desired-topology-draft",
    "select-desired-topology-draft",
    "delete-desired-topology-draft",
    "set-desired-graph",
    "publish-desired-realized-projection",
    "request-activity-plan",
    "request-configuration-cleanup-plan",
    "request-approval",
    "request-gateway-key-rotation-approval",
    "decide-approval",
    "admit-execution",
    "claim-run",
    "transition-run",
    "record-recovery-decision",
    "approve-prepared-replacement-handoff",
    "approve-health-reobservation",
    "retire-competing-execution",
    "retry-failed-activity-run",
    "begin-compensation",
    "advance-current-graph",
}


class SessionCommandSerializationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    def test_global_lock_roles_are_closed_unique_and_ordered(self) -> None:
        roles = self.contract["global_lock_order"]

        self.assertEqual(tuple(item["role"] for item in roles), EXPECTED_ROLES)
        self.assertEqual(
            tuple(item["ordinal"] for item in roles),
            tuple(range(1, len(EXPECTED_ROLES) + 1)),
        )
        self.assertEqual(len({item["role"] for item in roles}), len(roles))
        for item in roles:
            self.assertTrue(item["mechanism"])
            self.assertTrue(item["law"])

    def test_every_session_action_writer_has_one_role_map(self) -> None:
        commands = self.contract["command_roles"]
        identities = [item["command"] for item in commands]

        self.assertEqual(set(identities), EXPECTED_COMMANDS)
        self.assertEqual(len(identities), len(set(identities)))
        for item in commands:
            self.assertTrue(item["service"])
            self.assertTrue(item["writer"])
            self.assertTrue(item["source"])
            self.assertTrue(item["session_rule"])

    def test_role_map_covers_every_current_operation_action_writer(self) -> None:
        expected = {item["writer"] for item in self.contract["command_roles"]}

        self.assertEqual(_operation_action_writers(), expected)

    def test_every_existing_session_writer_acquires_locks_in_contract_order(self) -> None:
        writers = _writer_call_sequences()

        for item in self.contract["command_roles"]:
            if item["command"] == "start-operation-session":
                continue
            self.assertIn(
                item["writer"],
                writers,
                f"missing declared session writer {item['writer']}",
            )
            calls = writers[item["writer"]]
            with self.subTest(command=item["command"]):
                # Publication consumes a same-transaction prepared key/guard;
                # its real PostgreSQL composition is covered by lifecycle locks.
                identity = calls.index(
                    "require" if item["command"] == "publish-desired-realized-projection"
                    else "lock_action_idempotency"
                )
                session = calls.index("get_session_for_update")
                if item["command"] in {
                    "record-recovery-decision",
                    "retry-failed-activity-run",
                }:
                    observation = calls.index(
                        "observe_request_lease_for_update"
                    )
                    event_ordinal = calls.index("next_event_ordinal")
                    self.assertLess(session, observation)
                    self.assertLess(observation, event_ordinal)
                ordinal = calls.index("next_action_ordinal")
                if item["command"] in {"approve-prepared-replacement-handoff", "approve-health-reobservation"}:
                    self.assertLess(session, calls.index("observe_request_lease_for_update"))
                    self.assertLess(calls.index("observe_request_lease_for_update"),
                                    calls.index("_rotate_request_claim"))
                    self.assertLess(calls.index("_rotate_request_claim"), ordinal)
                self.assertLess(identity, session)
                self.assertLess(session, ordinal)
                if item["command"] in {
                    "record-recovery-decision",
                    "retry-failed-activity-run",
                }:
                    self.assertLess(event_ordinal, ordinal)

    def test_rotation_projection_locks_workspace_before_rotation_truth(self) -> None:
        source = (
            SOURCE_ROOT / "gateway_key_rotation_projection.py"
        ).read_text(encoding="utf-8")

        locator = source.index("gateway_key_rotations.get(command.rotation_id)")
        workspace = source.index("workspaces.get_for_update")
        rotation = source.index("gateway_key_rotations.get_for_update")
        self.assertLess(locator, workspace)
        self.assertLess(workspace, rotation)

    def test_approval_identity_prefix_rejects_missing_or_post_yield_lock(self) -> None:
        source = (SOURCE_ROOT / "postgres/configuration_cleanup_store.py").read_text(encoding="utf-8")
        lock = "                self._stores.activity_history.lock_action_idempotency(command.session_id, command.idempotency_key.value)\n"
        self.assertIn(lock, source)
        self.assertEqual(_approval_identity_prefix(source), ("lock_action_idempotency",))
        for replacement in ("", "                yield\n" + lock):
            with self.subTest(replacement=replacement), self.assertRaises(AssertionError):
                _approval_identity_prefix(source.replace(lock, replacement, 1))

    def test_approval_identity_prefix_requires_entered_owner_helper(self) -> None:
        call = "unit_of_work.stores.configuration_cleanup.approval_evidence(command)"
        for statement, acquired in ((f"with {call}:\n        pass", True),
                                    (call, False),
                                    ("with other.approval_evidence(command):\n        pass", False)):
            method = ast.parse(f"def _request(command):\n    {statement}\n").body[0]
            with self.subTest(statement=statement):
                calls = _writer_calls(method, "approvals.py:ApprovalCommandService._request",
                                      ("lock_action_idempotency",))
                self.assertEqual("lock_action_idempotency" in calls, acquired)

    def test_each_command_uses_a_strict_global_order_subsequence(self) -> None:
        order = {
            role: index
            for index, role in enumerate(EXPECTED_ROLES)
        }

        for item in self.contract["command_roles"]:
            roles = item["roles"]
            with self.subTest(command=item["command"]):
                self.assertEqual(len(roles), len(set(roles)))
                self.assertTrue(set(roles).issubset(order))
                self.assertEqual(
                    [order[role] for role in roles],
                    sorted(order[role] for role in roles),
                )
                self.assertEqual(roles[0], "command-identity")
                self.assertEqual(roles[-1], "action-ordinal")
                if item["command"] != "start-operation-session":
                    self.assertIn("session-lifecycle", roles)

    def test_replay_terminal_and_transaction_outcomes_are_explicit(self) -> None:
        laws = self.contract["outcome_laws"]

        self.assertEqual(
            set(laws),
            {
                "identical_replay",
                "changed_intent",
                "competing_commands",
                "terminal_fence",
                "terminal_replay",
                "transaction",
            },
        )
        for law in laws.values():
            self.assertTrue(law)

def _operation_action_writers() -> set[str]:
    return set(_writer_call_sequences())


def _writer_call_sequences() -> dict[str, tuple[str, ...]]:
    writers: dict[str, tuple[str, ...]] = {}
    approval_prefix = _approval_identity_prefix(
        (SOURCE_ROOT / "postgres/configuration_cleanup_store.py").read_text(encoding="utf-8")
    )
    for source_path in SOURCE_ROOT.rglob("*.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        relative = source_path.relative_to(SOURCE_ROOT).as_posix()
        class_names: list[str] = []

        class WriterVisitor(ast.NodeVisitor):
            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                class_names.append(node.name)
                self.generic_visit(node)
                class_names.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                owner = ".".join((*class_names, node.name))
                writer = f"{relative}:{owner}"
                calls = _writer_calls(node, writer, approval_prefix)
                if {"add_action", "_add_advancement_action"}.intersection(calls):
                    writers[writer] = calls

        WriterVisitor().visit(tree)
    return writers


def _writer_calls(node: ast.FunctionDef, writer: str,
                  approval_prefix: tuple[str, ...]) -> tuple[str, ...]:
    entered = {item.context_expr for scope in ast.walk(node) if isinstance(scope, ast.With)
               for item in scope.items}
    known_approval = writer in {"approvals.py:ApprovalCommandService._request",
                               "approvals.py:ApprovalCommandService._decide"}
    return tuple(name for candidate in sorted(
        (item for item in ast.walk(node) if isinstance(item, ast.Call)),
        key=lambda item: (item.lineno, item.col_offset),
    ) for name in (approval_prefix if known_approval and candidate in entered
                   and ast.unparse(candidate) == "unit_of_work.stores.configuration_cleanup.approval_evidence(command)"
                   else (_call_name(candidate),)))


def _approval_identity_prefix(source: str) -> tuple[str, ...]:
    """Resolve the known entered helper; require its actual unconditional A."""
    tree = ast.parse(source)
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "ConfigurationCleanupStore")
    method = next(node for node in owner.body
                  if isinstance(node, ast.FunctionDef) and node.name == "approval_evidence")
    guarded = next(node for node in method.body if isinstance(node, ast.Try))
    scope = guarded.body[0]
    assert isinstance(scope, ast.With)
    assert _call_name(scope.items[0].context_expr) == "_composed_read"
    first = scope.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
    assert ast.unparse(first.value.func) == "self._stores.activity_history.lock_action_idempotency"
    assert all(first.lineno < node.lineno for node in ast.walk(method)
               if isinstance(node, (ast.Yield, ast.YieldFrom))
               or isinstance(node, ast.Call) and _call_name(node) == "_bounded_approval_route")
    # A must be the first unconditional statement in the entered evidence
    # context, before routing or any yield; a later/conditional A is rejected.
    return (_call_name(first.value),)


def _call_name(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        if node.func.id in {
            "_desired_session",
            "_get_open_session_for_update",
            "_get_session_for_update",
            "_open_session",
            "_session_for_update",
        }:
            return "get_session_for_update"
        return node.func.id
    return ""


if __name__ == "__main__":
    unittest.main()
