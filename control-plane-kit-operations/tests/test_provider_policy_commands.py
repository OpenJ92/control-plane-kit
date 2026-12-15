"""#2060 durable command, authority, transaction and readback laws."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.resources import files
from hashlib import sha256
import os
import threading
import unittest
from uuid import uuid4

import psycopg

import control_plane_kit_operations as operations
from control_plane_kit_core.identity import (
    AuthenticatedPrincipal,
    PrincipalIdentity,
    PrincipalKind,
)
from control_plane_kit_core.provider_policy import (
    ProviderPolicyCommandResult,
    ProviderPolicyCoordinate,
    ProviderPolicyErrorCode,
    ProviderPolicyFailure,
    ProviderPolicyOperation,
    ProviderPolicyOutcome,
)
from control_plane_kit_operations.postgres import (
    PostgresUnitOfWork,
    ProviderPolicyCommandUpgradeError,
    install_schema,
    upgrade_provider_policy_commands,
)
from control_plane_kit_operations.workflows import IdempotencyKey
from tests.lifecycle_lock_fixture import LifecycleLockFixture
from tests.historical_schema_fixture import (
    PROVIDER_SOURCE_SHA256, HISTORICAL_TARGET_SHA256, FRESH_CURRENT_SHA256,
    historical_sql, catalog_sha256, namespace_state,
)


NOW = "2026-10-28T18:00:00Z"


class ProviderPolicyCommandTests(LifecycleLockFixture, unittest.TestCase):
    def setUp(self):
        self.database_url = os.environ.get("CPK_OPERATIONS_TEST_DATABASE_URL")
        if not self.database_url:
            raise RuntimeError("Run ./control-plane-kit-operations/test.sh for Docker PostgreSQL")
        self.schema = "provider_policy_" + uuid4().hex
        self.connection = psycopg.connect(self.database_url, autocommit=True)
        self.addCleanup(self.connection.close)
        self.connection.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{self.schema}" CASCADE')
        self.connection.execute(f'SET search_path TO "{self.schema}"')
        install_schema(self.connection)
        self.identity = PrincipalIdentity("issuer-a", "operator-a", PrincipalKind.OPERATOR)
        self.other = PrincipalIdentity("issuer-a", "operator-b", PrincipalKind.OPERATOR)
        self.local = threading.local()
        self.mutation_calls = []
        self.readback_calls = []
        self.acquisitions = []
        self.behavior = self.success
        self.readback_behavior = lambda request: self.success(self.mutation_calls[0])

    def public(self, name):
        value = getattr(operations, name, None)
        self.assertIsNotNone(value, "provider-policy Operations owner is unavailable: " + name)
        return value

    def connect(self):
        return psycopg.connect(self.database_url, options=f"-c search_path={self.schema}")

    @contextmanager
    def unit_of_work(self):
        self.local.active = getattr(self.local, "active", 0) + 1
        try:
            with PostgresUnitOfWork(self.connect) as uow:
                yield uow
        finally:
            self.local.active -= 1

    def binding(self, binding_id="binding-a", provider_id="Secrets Provider East"):
        return self.public("ProviderPolicyBinding")(
            binding_id=binding_id,
            logical_provider_id="provider-a",
            provider_id=provider_id,
        )

    def policy(self, binding=None, identity=None):
        admission = self.public("ProviderPolicyAdmission")(
            identity=identity or self.identity,
            binding=binding or self.binding(),
        )
        return self.public("ProviderPolicyAdministrationPolicy")(
            installation_id="installation-a",
            admissions=(admission,),
        )

    def context(self, policy=None, principal=None):
        return (policy or self.policy()).authorize(
            AuthenticatedPrincipal(principal or self.identity), "provider-a"
        )

    def coordinate(self):
        return ProviderPolicyCoordinate(
            "workload-a", "workspace-a", "secret.metadata", None
        )

    def success(self, command):
        return ProviderPolicyCommandResult(
            provider_id=command.provider_id,
            correlation_id=command.provider_correlation,
            operation=command.operation,
            coordinate=command.coordinate,
            expected_revision=command.expected_revision,
            outcome=(ProviderPolicyOutcome.GRANTED if command.operation is ProviderPolicyOperation.GRANT
                     else ProviderPolicyOutcome.REVOKED),
            code=("provider-policy-granted" if command.operation is ProviderPolicyOperation.GRANT
                  else "provider-policy-revoked"),
            grant_id=("provider-grant-a" if command.operation is ProviderPolicyOperation.GRANT
                      else command.grant_id),
            resulting_revision=command.expected_revision + 1,
            provider_actor="policy-admin",
            occurred_at=NOW,
        )

    def port_factory(self, binding):
        self.assertEqual(getattr(self.local, "active", 0), 0, "provider acquired inside UoW")
        self.acquisitions.append(binding)
        fixture = self

        class Port:
            def grant(self, command):
                fixture.assertEqual(getattr(fixture.local, "active", 0), 0)
                fixture.assertEqual(
                    fixture.read(key=command.caller_idempotency_key).state.value,
                    "dispatch-claimed",
                )
                fixture.mutation_calls.append(command)
                return fixture.behavior(command)

            def revoke(self, command):
                return self.grant(command)

            def command_result(self, request):
                fixture.assertEqual(getattr(fixture.local, "active", 0), 0)
                fixture.readback_calls.append(request)
                return fixture.readback_behavior(request)

        return Port()

    def service(self, policy=None):
        return self.public("ProviderPolicyCommandService")(
            self.unit_of_work,
            administration_policy=policy or self.policy(),
            port_factory=self.port_factory,
            clock=lambda: NOW,
        )

    def grant(self, context=None, key="grant-a", coordinate=None):
        return self.public("GrantProviderPolicy")(
            context=context or self.context(),
            coordinate=coordinate or self.coordinate(),
            expected_revision=3,
            idempotency_key=IdempotencyKey(key),
        )

    def read(self, command_id=None, key="grant-a"):
        with self.unit_of_work() as uow:
            store = uow.stores.provider_policy_commands
            if command_id is not None:
                return store.get(command_id)
            return store.get_for_key(
                "installation-a", self.identity, "provider-a", key
            )

    def test_current_dedicated_denial_precedes_provider_acquisition_and_history(self):
        policy = self.policy(identity=self.other)
        with self.assertRaises(self.public("ProviderPolicyAdministrationDenied")):
            policy.authorize(AuthenticatedPrincipal(self.identity), "provider-a")
        self.assertEqual(self.acquisitions, [])
        self.assertEqual(self.connection.execute(
            "SELECT count(*) FROM cpk_provider_policy_commands"
        ).fetchone()[0], 0)

    def test_success_commits_claim_before_one_provider_mutation_and_records_result(self):
        result = self.service().grant(self.grant())
        self.assertEqual(result.state.value, "resolved")
        self.assertEqual(len(self.mutation_calls), 1)
        stored = self.read(result.command_id)
        self.assertEqual(stored.state.value, "resolved")
        self.assertEqual(stored.provider_correlation, self.mutation_calls[0].provider_correlation)
        self.assertEqual(stored.observations[0].canonical_result, self.success(self.mutation_calls[0]))

    def test_changed_reuse_conflicts_and_identical_replay_never_redispatches(self):
        original = self.service().grant(self.grant())
        replay = self.service().grant(self.grant())
        self.assertEqual(replay, original)
        with self.assertRaises(self.public("ProviderPolicyCommandConflict")):
            self.service().grant(self.grant(coordinate=replace(self.coordinate(), subject="other")))
        self.assertEqual(len(self.mutation_calls), 1)

    def test_lost_response_reconciles_by_read_only_with_mutation_count_one(self):
        self.behavior = lambda command: (_ for _ in ()).throw(ProviderPolicyFailure(
            ProviderPolicyErrorCode.TRANSPORT,
            "provider response unavailable",
            effect_may_have_occurred=True,
        ))
        unresolved = self.service().grant(self.grant())
        self.assertEqual(unresolved.state.value, "dispatched-unresolved")
        self.assertEqual(len(self.mutation_calls), 1)
        reconciled = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            context=self.context(), command_id=unresolved.command_id,
        ))
        self.assertEqual(reconciled.state.value, "resolved")
        self.assertEqual(len(self.mutation_calls), 1)
        self.assertEqual(len(self.readback_calls), 1)

    def test_binding_replacement_cannot_redirect_historical_readback(self):
        self.behavior = lambda command: (_ for _ in ()).throw(ProviderPolicyFailure(
            ProviderPolicyErrorCode.TRANSPORT,
            "provider response unavailable",
            effect_may_have_occurred=True,
        ))
        unresolved = self.service().grant(self.grant())
        replacement = self.policy(self.binding("binding-b", "Secrets Provider West"))
        with self.assertRaises(self.public("ProviderPolicyAdministrationDenied")):
            self.service(replacement).reconcile(self.public("ReconcileProviderPolicy")(
                context=self.context(replacement), command_id=unresolved.command_id,
            ))
        self.assertEqual(self.readback_calls, [])
        self.assertEqual(len(self.mutation_calls), 1)

    def test_concurrent_duplicate_has_one_irreversible_dispatch_claim(self):
        entered, release = threading.Event(), threading.Event()

        def paused(command):
            entered.set()
            if not release.wait(timeout=15):
                raise AssertionError("provider was not released")
            return self.success(command)

        self.behavior = paused
        with ThreadPoolExecutor(max_workers=2) as pool:
            initial = pool.submit(self.service().grant, self.grant())
            try:
                self.assertTrue(entered.wait(timeout=10))
                duplicate = pool.submit(self.service().grant, self.grant()).result(timeout=10)
                self.assertEqual(duplicate.state.value, "dispatch-claimed")
                self.assertEqual(len(self.mutation_calls), 1)
            finally:
                release.set()
            self.assertEqual(initial.result(timeout=15).state.value, "resolved")
        self.assertEqual(len(self.mutation_calls), 1)

    def test_missing_or_mismatched_readback_preserves_uncertainty(self):
        self.behavior = lambda command: (_ for _ in ()).throw(ProviderPolicyFailure(
            ProviderPolicyErrorCode.TRANSPORT,
            "provider response unavailable",
            effect_may_have_occurred=True,
        ))
        unresolved = self.service().grant(self.grant())
        self.readback_behavior = lambda request: (_ for _ in ()).throw(
            ProviderPolicyFailure(ProviderPolicyErrorCode.MISSING, "command missing")
        )
        missing = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            self.context(), unresolved.command_id
        ))
        self.assertEqual(missing.state.value, "dispatched-unresolved")
        self.readback_behavior = lambda request: replace(
            self.success(self.mutation_calls[0]),
            coordinate=replace(self.coordinate(), subject="different"),
        )
        mismatched = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            self.context(), unresolved.command_id
        ))
        self.assertEqual(mismatched.state.value, "evidence-mismatch-unresolved")
        self.assertEqual(len(self.mutation_calls), 1)

    def test_observation_commit_failure_leaves_claim_discoverable_without_retry(self):
        calls = 0

        @contextmanager
        def failing_factory():
            nonlocal calls
            calls += 1
            with self.unit_of_work() as uow:
                if calls == 3:
                    class Failing:
                        stores = uow.stores

                        @staticmethod
                        def commit():
                            raise RuntimeError("observation commit unavailable")

                    yield Failing()
                else:
                    yield uow

        service = self.public("ProviderPolicyCommandService")(
            failing_factory,
            administration_policy=self.policy(),
            port_factory=self.port_factory,
            clock=lambda: NOW,
        )
        with self.assertRaises(self.public("ProviderPolicyCommandUnavailable")):
            service.grant(self.grant())
        stored = self.read()
        self.assertEqual(stored.state.value, "dispatch-claimed")
        self.assertEqual(stored.observations, ())
        self.assertEqual(len(self.mutation_calls), 1)
        recovered = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            self.context(), stored.command_id
        ))
        self.assertEqual(recovered.state.value, "resolved")
        self.assertEqual(len(self.mutation_calls), 1)

    def test_definite_refusal_is_terminal_and_never_reconciled(self):
        self.behavior = lambda command: (_ for _ in ()).throw(
            ProviderPolicyFailure(ProviderPolicyErrorCode.DENIED, "provider denied command")
        )
        refused = self.service().grant(self.grant())
        self.assertEqual(refused.state.value, "refused")
        replay = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            self.context(), refused.command_id
        ))
        self.assertEqual(replay.state.value, "refused")
        self.assertEqual(self.readback_calls, [])
        self.assertEqual(len(self.mutation_calls), 1)

    def test_revoke_preserves_exact_grant_identity_and_current_read_is_authorized(self):
        request = self.public("RevokeProviderPolicy")(
            context=self.context(),
            coordinate=self.coordinate(),
            expected_revision=4,
            idempotency_key=IdempotencyKey("revoke-a"),
            grant_id="provider-grant-a",
        )
        result = self.service().revoke(request)
        self.assertEqual(result.state.value, "resolved")
        self.assertEqual(self.mutation_calls[0].grant_id, "provider-grant-a")
        replacement = self.policy(self.binding("binding-b", "Secrets Provider West"))
        with self.assertRaises(self.public("ProviderPolicyAdministrationDenied")):
            self.service(replacement).read(
                self.context(replacement), result.command_id
            )

    def test_explicit_additive_upgrade_accepts_only_exact_prior_and_replays_current(self):
        prior_schema = "provider_policy_prior_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{prior_schema}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{prior_schema}" CASCADE')
        self.connection.execute(f'SET search_path TO "{prior_schema}"')
        self.connection.execute(self.prior_sql())
        self.assertEqual(catalog_sha256(self.connection), PROVIDER_SOURCE_SHA256)
        self.connection.execute(
            "INSERT INTO cpk_workspaces (workspace_id,name,lifecycle) "
            "VALUES ('retained-workspace','Retained','created')"
        )
        policy = self.policy()
        context = self.context(policy)
        upgraded = upgrade_provider_policy_commands(
            self.connection, context, administration_policy=policy
        )
        self.assertFalse(upgraded.replayed)
        self.assertFalse(upgraded.provisional)
        replay = upgrade_provider_policy_commands(
            self.connection, context, administration_policy=policy
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(self.connection.execute(
            "SELECT count(*) FROM cpk_provider_policy_commands"
        ).fetchone()[0], 0)
        self.assertEqual(self.connection.execute(
            "SELECT name FROM cpk_workspaces WHERE workspace_id='retained-workspace'"
        ).fetchone(), ("Retained",))
        self.assertEqual(catalog_sha256(self.connection), HISTORICAL_TARGET_SHA256)
        before = namespace_state(self.connection)
        from control_plane_kit_operations.postgres import SchemaInstallationError
        with self.assertRaises(SchemaInstallationError):
            install_schema(self.connection)
        self.assertEqual(namespace_state(self.connection), before)

    def observation(self, record, evidence, source):
        payload = (
            repr(evidence.descriptor())
            if type(evidence) is ProviderPolicyFailure
            else repr(evidence)
        )
        fingerprint = sha256(payload.encode("utf-8")).hexdigest()
        if type(evidence) is ProviderPolicyFailure:
            fingerprint = sha256(
                (source.value + "\x1f" + fingerprint).encode("utf-8")
            ).hexdigest()
        observation_id = sha256((
            record.command_id + "\x1f" + source.value + "\x1f" + fingerprint
        ).encode()).hexdigest()
        return self.public("ProviderPolicyOutcomeObservation")(
            observation_id=observation_id,
            source=source,
            observed_at=NOW,
            evidence_fingerprint=fingerprint,
            canonical_result=None if type(evidence) is ProviderPolicyFailure else evidence,
            failure=evidence if type(evidence) is ProviderPolicyFailure else None,
            matches_intent=(
                False if type(evidence) is ProviderPolicyFailure
                else evidence.matches(record.command)
            ),
        )

    def append(self, record, observation):
        with self.unit_of_work() as uow:
            result = uow.stores.provider_policy_commands.append_observation(
                record.command_id, observation
            )
            uow.commit()
            return result

    def test_concurrent_contradictory_canonical_results_are_unresolved(self):
        self.behavior = lambda command: (_ for _ in ()).throw(ProviderPolicyFailure(
            ProviderPolicyErrorCode.TRANSPORT, "response unavailable",
            effect_may_have_occurred=True,
        ))
        unresolved = self.service().grant(self.grant())
        barrier = threading.Barrier(2)
        counter = iter(("provider-grant-a", "provider-grant-b"))
        lock = threading.Lock()

        def contradictory(request):
            barrier.wait(timeout=10)
            with lock:
                grant_id = next(counter)
            return replace(self.success(self.mutation_calls[0]), grant_id=grant_id)

        self.readback_behavior = contradictory
        request = self.public("ReconcileProviderPolicy")(self.context(), unresolved.command_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(self.service().reconcile, (request, request)))
        self.assertEqual(len(self.mutation_calls), 1)
        self.assertEqual(max(value.observation_count for value in results), 3)
        self.assertEqual(self.read(unresolved.command_id).state.value,
                         "evidence-mismatch-unresolved")

    def test_late_initial_response_conflicting_with_readback_is_unresolved(self):
        entered, release = threading.Event(), threading.Event()

        def paused(command):
            entered.set()
            if not release.wait(timeout=15):
                raise AssertionError("provider was not released")
            return self.success(command)

        self.behavior = paused
        with ThreadPoolExecutor(max_workers=1) as pool:
            initial = pool.submit(self.service().grant, self.grant())
            try:
                self.assertTrue(entered.wait(timeout=10))
                claimed = self.read()
                self.readback_behavior = lambda request: replace(
                    self.success(claimed.command), grant_id="readback-grant"
                )
                readback = self.service().reconcile(
                    self.public("ReconcileProviderPolicy")(
                        self.context(), claimed.command_id
                    )
                )
                self.assertEqual(readback.state.value, "resolved")
            finally:
                release.set()
            initial.result(timeout=15)
        self.assertEqual(len(self.mutation_calls), 1)
        self.assertEqual(
            self.read(claimed.command_id).state.value,
            "evidence-mismatch-unresolved",
        )

    def test_retained_match_and_fingerprint_claims_are_recomputed(self):
        resolved = self.service().grant(self.grant())
        table = "cpk_provider_policy_outcome_observations"
        self.connection.execute(
            f"UPDATE {table} SET descriptor=jsonb_set(descriptor,'{{matches_intent}}','false')"
        )
        with self.assertRaises(self.public("ProviderPolicyCommandError")):
            self.read(resolved.command_id)
        self.connection.execute(
            f"UPDATE {table} SET descriptor=jsonb_set(descriptor,'{{matches_intent}}','true'), "
            "evidence_fingerprint=%s", ("f" * 64,)
        )
        with self.assertRaises(self.public("ProviderPolicyCommandError")):
            self.read(resolved.command_id)

    def test_retained_command_identity_rejects_scope_and_embedded_drift(self):
        resolved = self.service().grant(self.grant())
        table = "cpk_provider_policy_commands"
        cases = (
            ("installation_id", "installation-b", "installation-a"),
            ("caller_subject_id", "operator-b", "operator-a"),
            ("provider_correlation", "cpk.other." + resolved.command_id,
             resolved.provider_correlation),
        )
        for column, changed, original in cases:
            with self.subTest(column=column):
                self.connection.execute(
                    f"UPDATE {table} SET {column}=%s WHERE command_id=%s",
                    (changed, resolved.command_id),
                )
                with self.assertRaises(self.public("ProviderPolicyCommandError")):
                    self.read(resolved.command_id)
                self.connection.execute(
                    f"UPDATE {table} SET {column}=%s WHERE command_id=%s",
                    (original, resolved.command_id),
                )
        with self.assertRaises(self.public("ProviderPolicyCommandError")):
            replace(
                resolved,
                command=replace(
                    resolved.command,
                    caller_idempotency_key="other-key",
                ),
            )
        with self.assertRaises(self.public("ProviderPolicyCommandError")):
            replace(
                resolved,
                command=replace(
                    resolved.command,
                    provider_correlation="cpk.other." + resolved.command_id,
                ),
            )

    def test_source_distinct_failures_are_order_independent_and_conflict_with_match(self):
        failure = ProviderPolicyFailure(
            ProviderPolicyErrorCode.DENIED, "same definite denial"
        )
        self.behavior = lambda command: (_ for _ in ()).throw(failure)
        initial_first = self.service().grant(self.grant(key="initial-first"))
        read_failure = self.observation(
            initial_first,
            failure,
            self.public("ProviderPolicyObservationSource").COMMAND_RESULT_READ,
        )
        initial_first = self.append(initial_first, read_failure)
        self.assertEqual(initial_first.observation_count, 2)
        self.assertEqual(initial_first.state.value, "refused")

        entered, release = threading.Event(), threading.Event()

        def delayed_denial(command):
            entered.set()
            if not release.wait(timeout=15):
                raise AssertionError("initial denial was not released")
            raise failure

        self.behavior = delayed_denial
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.service().grant, self.grant(key="read-first"))
            try:
                self.assertTrue(entered.wait(timeout=10))
                read_first = self.read(key="read-first")
                read_first = self.append(
                    read_first,
                    self.observation(
                        read_first,
                        failure,
                        self.public("ProviderPolicyObservationSource").COMMAND_RESULT_READ,
                    ),
                )
            finally:
                release.set()
            read_first = pending.result(timeout=15)
        self.assertEqual(read_first.observation_count, 2)
        self.assertEqual(read_first.state.value, "refused")

        matching = self.observation(
            read_first,
            self.success(read_first.command),
            self.public("ProviderPolicyObservationSource").COMMAND_RESULT_READ,
        )
        conflicted = self.append(read_first, matching)
        self.assertEqual(conflicted.observation_count, 3)
        self.assertEqual(conflicted.state.value, "evidence-mismatch-unresolved")

    def test_wire_conflict_remains_unresolved_until_exact_readback(self):
        self.behavior = lambda command: (_ for _ in ()).throw(
            ProviderPolicyFailure(ProviderPolicyErrorCode.CONFLICT, "wire conflict")
        )
        unresolved = self.service().grant(self.grant())
        self.assertEqual(unresolved.state.value, "dispatched-unresolved")
        recovered = self.service().reconcile(self.public("ReconcileProviderPolicy")(
            self.context(), unresolved.command_id
        ))
        self.assertEqual(recovered.state.value, "resolved")
        self.assertEqual(len(self.mutation_calls), 1)

    def test_full_principal_identity_has_unambiguous_command_identity(self):
        first = PrincipalIdentity("a\x1fb", "c", PrincipalKind.OPERATOR)
        second = PrincipalIdentity("a", "b\x1fc", PrincipalKind.OPERATOR)
        admissions = tuple(
            self.public("ProviderPolicyAdmission")(identity, self.binding())
            for identity in (first, second)
        )
        policy = self.public("ProviderPolicyAdministrationPolicy")(
            "installation-a", admissions
        )
        calls = []

        class Port:
            def grant(inner, command):
                calls.append(command)
                return self.success(command)
            revoke = grant

        service = self.public("ProviderPolicyCommandService")(
            self.unit_of_work, administration_policy=policy,
            port_factory=lambda binding: Port(), clock=lambda: NOW,
        )
        results = []
        for identity in (first, second):
            context = policy.authorize(AuthenticatedPrincipal(identity), "provider-a")
            results.append(service.grant(self.grant(context=context, key="same-key")))
        self.assertNotEqual(results[0].command_id, results[1].command_id)
        self.assertEqual(len(calls), 2)

    def test_port_acquisition_failure_is_bounded_redacted_and_not_redispatched(self):
        def unavailable(binding):
            raise RuntimeError("credential-canary")

        service = self.public("ProviderPolicyCommandService")(
            self.unit_of_work, administration_policy=self.policy(),
            port_factory=unavailable, clock=lambda: NOW,
        )
        result = service.grant(self.grant())
        self.assertEqual(result.state.value, "dispatched-unresolved")
        self.assertNotIn("credential-canary", repr(result.observations))
        replay = service.grant(self.grant())
        self.assertEqual(replay.command_id, result.command_id)
        self.assertEqual(replay.observation_count, 1)
        stored = self.read(result.command_id)
        self.readback_behavior = lambda request: self.success(stored.command)
        recovered = self.service().reconcile(
            self.public("ReconcileProviderPolicy")(
                self.context(), result.command_id
            )
        )
        self.assertEqual(recovered.state.value, "resolved")
        self.assertEqual(self.mutation_calls, [])

    def test_observation_projection_is_bounded_without_hiding_conflict(self):
        self.behavior = lambda command: (_ for _ in ()).throw(ProviderPolicyFailure(
            ProviderPolicyErrorCode.TRANSPORT, "initial unavailable",
            effect_may_have_occurred=True,
        ))
        record = self.service().grant(self.grant())
        source = self.public("ProviderPolicyObservationSource").COMMAND_RESULT_READ
        for index in range(105):
            failure = ProviderPolicyFailure(
                ProviderPolicyErrorCode.UNAVAILABLE, f"read unavailable {index}"
            )
            record = self.append(record, self.observation(record, failure, source))
        contradictory = replace(
            self.success(self.mutation_calls[0]),
            coordinate=ProviderPolicyCoordinate(
                "other-subject", "workspace-a", "read", "operator"
            ),
        )
        record = self.append(record, self.observation(record, contradictory, source))
        self.assertEqual(record.observation_count, 107)
        self.assertEqual(len(record.observations), 100)
        self.assertEqual(record.state.value, "evidence-mismatch-unresolved")

    def test_complete_fold_serializes_append_between_pages(self):
        record = self.service().grant(self.grant(key="stable-fold"))
        source = self.public("ProviderPolicyObservationSource").COMMAND_RESULT_READ
        for index in range(99):
            failure = ProviderPolicyFailure(
                ProviderPolicyErrorCode.UNAVAILABLE, f"read unavailable {index}"
            )
            record = self.append(record, self.observation(record, failure, source))
        self.assertEqual(record.observation_count, 100)
        contradictory = replace(
            self.observation(
                record,
                replace(
                    self.success(record.command),
                    coordinate=replace(record.command.coordinate, subject="other-subject"),
                ),
                source,
            ),
            observed_at="2026-10-28T17:00:00Z",
        )
        first_page, release = threading.Event(), threading.Event()
        append_attempted, append_finished = threading.Event(), threading.Event()

        class PausedConnection:
            def __init__(inner, connection, *, pause_read=False, notice_append=False):
                inner.connection = connection
                inner.pause_read = pause_read
                inner.notice_append = notice_append

            def __getattr__(inner, name):
                return getattr(inner.connection, name)

            def execute(inner, query, params=None):
                sql = str(query)
                if inner.notice_append and "WHERE command_id=%s FOR UPDATE" in sql:
                    append_attempted.set()
                result = inner.connection.execute(query, params)
                if (
                    inner.pause_read
                    and "FROM cpk_provider_policy_outcome_observations" in sql
                    and params[-1] == 0
                ):
                    first_page.set()
                    if not release.wait(timeout=15):
                        raise AssertionError("paged fold was not released")
                return result

        def stable_read():
            factory = lambda: PausedConnection(self.connect(), pause_read=True)
            with PostgresUnitOfWork(factory) as uow:
                return uow.stores.provider_policy_commands.get(record.command_id)

        def concurrent_append():
            factory = lambda: PausedConnection(self.connect(), notice_append=True)
            try:
                with PostgresUnitOfWork(factory) as uow:
                    result = uow.stores.provider_policy_commands.append_observation(
                        record.command_id, contradictory
                    )
                    uow.commit()
                    return result
            finally:
                append_finished.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            reading = pool.submit(stable_read)
            self.assertTrue(first_page.wait(timeout=10))
            appending = pool.submit(concurrent_append)
            self.assertTrue(append_attempted.wait(timeout=10))
            self.assertFalse(append_finished.wait(timeout=0.2))
            release.set()
            before = reading.result(timeout=15)
            after = appending.result(timeout=15)
        self.assertEqual(before.observation_count, 100)
        self.assertEqual(before.state.value, "resolved")
        self.assertEqual(after.observation_count, 101)
        self.assertEqual(after.state.value, "evidence-mismatch-unresolved")

    def prior_sql(self):
        return historical_sql("pre_provider_policy_commands")

    def test_upgrade_refuses_fresh_sampling_schema_without_changes(self):
        self.assertEqual(catalog_sha256(self.connection), FRESH_CURRENT_SHA256)
        before = namespace_state(self.connection)
        with self.assertRaises(ProviderPolicyCommandUpgradeError):
            upgrade_provider_policy_commands(
                self.connection, self.context(), administration_policy=self.policy())
        self.assertEqual(namespace_state(self.connection), before)

    def test_upgrade_refuses_sampling_expanded_pseudo_prior_without_changes(self):
        prior = "provider_policy_pseudo_prior_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{prior}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{prior}" CASCADE')
        self.connection.execute(f'SET search_path TO "{prior}"')
        package = files("control_plane_kit_operations.postgres")
        # This archived schema contains the expanded signing/sampling constraints
        # and the provider-policy tables. Removing the latter models the specific
        # look-alike predecessor that this upgrade must refuse.
        expanded = historical_sql("pre_command_diagnostics")
        additive = package.joinpath("provider_policy_command_schema.sql").read_text(encoding="utf-8")
        self.assertTrue(expanded.endswith(additive))
        self.connection.execute(expanded.removesuffix(additive))
        before = namespace_state(self.connection)
        with self.assertRaises(ProviderPolicyCommandUpgradeError):
            upgrade_provider_policy_commands(
                self.connection, self.context(), administration_policy=self.policy())
        self.assertEqual(namespace_state(self.connection), before)

    def test_upgrade_refuses_drift_without_partial_schema(self):
        schema = "provider_policy_drift_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{schema}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{schema}" CASCADE')
        self.connection.execute(f'SET search_path TO "{schema}"')
        self.connection.execute(self.prior_sql())
        self.connection.execute("ALTER TABLE cpk_workspaces ADD COLUMN stray text")
        with self.assertRaises(ProviderPolicyCommandUpgradeError):
            upgrade_provider_policy_commands(
                self.connection, self.context(), administration_policy=self.policy()
            )
        self.assertIsNone(self.connection.execute(
            "SELECT to_regclass('cpk_provider_policy_commands')"
        ).fetchone()[0])

    def test_upgrade_denial_precedes_schema_inspection_or_mutation(self):
        policy = self.policy(identity=self.other)
        before = self.connection.execute(
            "SELECT count(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace"
        ).fetchone()[0]
        with self.assertRaises(ProviderPolicyCommandUpgradeError):
            upgrade_provider_policy_commands(
                self.connection,
                self.context(),
                administration_policy=policy,
            )
        after = self.connection.execute(
            "SELECT count(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace"
        ).fetchone()[0]
        self.assertEqual(after, before)

    def test_upgrade_is_provisional_inside_caller_transaction_and_rolls_back(self):
        schema = "provider_policy_outer_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{schema}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{schema}" CASCADE')
        self.connection.execute(f'SET search_path TO "{schema}"')
        self.connection.execute(self.prior_sql())
        self.connection.autocommit = False
        try:
            self.connection.execute("SELECT 1")
            result = upgrade_provider_policy_commands(
                self.connection, self.context(), administration_policy=self.policy()
            )
            self.assertTrue(result.provisional)
            self.connection.rollback()
        finally:
            if self.connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                self.connection.rollback()
            self.connection.autocommit = True
        self.assertIsNone(self.connection.execute(
            "SELECT to_regclass('cpk_provider_policy_commands')"
        ).fetchone()[0])

    def test_concurrent_upgrade_has_one_transition_and_one_exact_replay(self):
        schema = "provider_policy_concurrent_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{schema}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{schema}" CASCADE')
        self.connection.execute(f'SET search_path TO "{schema}"')
        self.connection.execute(self.prior_sql())
        policy = self.policy()
        context = self.context(policy)
        barrier = threading.Barrier(2)

        def run():
            connection = psycopg.connect(self.database_url, autocommit=True)
            try:
                connection.execute(f'SET search_path TO "{schema}"')
                barrier.wait(timeout=10)
                return upgrade_provider_policy_commands(
                    connection, context, administration_policy=policy
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(lambda _: run(), range(2)))
        self.assertEqual(sorted(value.replayed for value in results), [False, True])

    def test_upgrade_failure_after_additive_ddl_preserves_old_objects_and_rows(self):
        prior = "provider_policy_ddl_failure_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{prior}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{prior}" CASCADE')
        self.connection.execute(f'SET search_path TO "{prior}"')
        self.connection.execute(self.prior_sql())
        self.connection.execute("INSERT INTO cpk_workspaces (workspace_id,name,lifecycle) "
                                "VALUES ('retained','Retained','created')")
        before = namespace_state(self.connection)
        connection = self.connection

        class FailAfterDdl:
            info = connection.info
            transaction = connection.transaction

            def execute(self, query, params=()):
                result = connection.execute(query, params)
                if "CREATE TABLE cpk_provider_policy_commands (" in query:
                    raise RuntimeError("injected after additive DDL")
                return result

        with self.assertRaises(ProviderPolicyCommandUpgradeError):
            upgrade_provider_policy_commands(
                FailAfterDdl(), self.context(), administration_policy=self.policy())
        self.assertEqual(namespace_state(self.connection), before)

    def test_upgrade_lost_commit_acknowledgement_is_uncertain_not_rolled_back(self):
        from control_plane_kit_operations.postgres import ProviderPolicyCommandUpgradeUncertain

        prior = "provider_policy_ack_loss_" + uuid4().hex
        self.connection.execute(f'CREATE SCHEMA "{prior}"')
        self.addCleanup(self.connection.execute, f'DROP SCHEMA "{prior}" CASCADE')
        self.connection.execute(f'SET search_path TO "{prior}"')
        self.connection.execute(self.prior_sql())
        connection = self.connection

        class LostAcknowledgement:
            info = connection.info
            execute = connection.execute

            @contextmanager
            def transaction(self):
                with connection.transaction():
                    yield
                raise RuntimeError("injected lost acknowledgement")

        with self.assertRaises(ProviderPolicyCommandUpgradeUncertain):
            upgrade_provider_policy_commands(
                LostAcknowledgement(), self.context(), administration_policy=self.policy())
        self.assertEqual(catalog_sha256(self.connection), HISTORICAL_TARGET_SHA256)


if __name__ == "__main__":
    unittest.main()
