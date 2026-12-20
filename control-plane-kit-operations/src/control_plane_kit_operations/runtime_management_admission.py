"""Distinct pure policies for management planning and execution admission."""

from dataclasses import replace

from control_plane_kit_core.configuration import ConfigurationArtifactRequirement
from control_plane_kit_core.lifecycle import (
    ResourceLifecycle,
    ResourceOwnership,
)
from control_plane_kit_core.node_control import NodeHealthReadKind
from control_plane_kit_core.products import product_configuration_slots
from control_plane_kit_core.receiver_configuration import (
    ReceiverNodeControlConfigurationCodec,
    select_receiver_node_control_configuration_artifact,
    select_receiver_node_control_configuration_slot,
)
from control_plane_kit_core.receiver_management_routes import (
    ReceiverManagementRoutesCodec,
)
from control_plane_kit_core.planning import (
    ActivityPlan,
    ManagementBootstrapStage,
    ObserveManagementBootstrap,
    ReconcileNode,
    StartRuntime,
    compile_activity_plan,
)
from control_plane_kit_core.topology import (
    DEFAULT_GRAPH_CODEC,
    DeploymentGraph,
    GraphDescriptorCodec,
    diff_graphs,
    validate_graph,
)
from control_plane_kit_core.secret_selections import paired_access_input_rotation
from control_plane_kit_core.types import Protocol, RuntimeKind
from control_plane_kit_core.wrapper_configuration import WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT
from control_plane_kit_operations.deployment_transitions import (
    Deploy,
    DeploymentTransition,
    InitialDeployment,
    TeardownDeployment,
    UpdateDeployment,
)
from control_plane_kit_operations.graph_authoring import (
    product_reference_in_node,
    product_references_in_graph,
)
from control_plane_kit_operations.plan_derivation import (
    PlanDerivationProfile,
    derive_activity_plan,
)
from control_plane_kit_operations.products import (
    RegisteredProduct,
    RegisteredProductStatus,
)


_GATEWAY_ARTIFACT_IDS = frozenset({
    "gateway-health-transit",
    "gateway-health-targets",
    "gateway-control",
})
_GATEWAY_TARGETS_PATH = "/etc/cpk/gateway/health-targets.json"


def runtime_management_planning_is_unsupported(
    transition: DeploymentTransition,
    *,
    registered_products: tuple[RegisteredProduct, ...] = (),
) -> bool:
    """Require faithful management declarations and same-side runtime selection.

    Complete selected pairs may produce ready or review-blocked Core plans.
    Admission here grants no authority to execute those plans.
    """

    # Normalize every node before considering canonical emptiness, even when the
    # catalog is empty. Keep candidate-bearing parser errors inside this call.
    try:
        selected_nodes = tuple(
            (graph, node, product_reference_in_node(node))
            for graph in (transition.current.graph, transition.desired.graph)
            for node in graph.nodes.values()
        )
    except ValueError:
        return True
    canonical_plan = derive_activity_plan(
        transition, profile=PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1,
    )
    if not canonical_plan.activities:
        return False
    for graph, node, reference in selected_nodes:
        declared = (node.block_spec.gateway_transit, node.block_spec.control_surfaces)
        for product in registered_products:
            if product.reference != reference:
                continue
            contract = product.descriptor_document.product.runtime_contract
            if declared != (contract.gateway_transit, contract.control_surfaces):
                return True
        if (declared[0] is not None or declared[1]) and (
            graph.runtimes[node.runtime_id].management is None
        ):
            return True
    return False


def _updates_authored_gateway(current: DeploymentGraph, desired: DeploymentGraph) -> bool:
    """Select the transport once. Core must still prove the whole update."""
    gateways = {edge.gateway for edge in desired.management_edges}
    return any(
        gateway in current.nodes and gateway in desired.nodes
        and current.nodes[gateway].configuration_artifacts != desired.nodes[gateway].configuration_artifacts
        for gateway in gateways
    )


def runtime_management_plan_profile(
    transition: DeploymentTransition,
    *,
    registered_products: tuple[RegisteredProduct, ...] = (),
) -> PlanDerivationProfile | None:
    """Select the one derivation profile admitted for a graph transition.

    ``None`` is a refusal for a management update, not a legacy profile.
    Initial, teardown, no-op, and non-management updates retain their existing
    management graph-pair derivation.
    """

    if type(transition) is UpdateDeployment:
        before, after = transition.current.graph, transition.desired.graph
        if any(runtime.management is not None and runtime_id in before.runtimes
               and before.runtimes[runtime_id].management is None for runtime_id, runtime in after.runtimes.items()):
            candidate = derive_activity_plan(transition, profile=PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1)
            if candidate.activities and candidate.ready_for_execution:
                if (_registered_bootstrap_products(before, after, registered_products)
                        and not runtime_management_planning_is_unsupported(transition, registered_products=registered_products)):
                    return PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1
                return None
        retained_selection = any(node.lifecycle.data or paired_access_input_rotation(
            node.secret_deliveries, before.node(node.node_id).secret_selections, node.secret_selections,
        ) for node in _managed_selection_nodes(before, after))
        if retained_selection or _managed_content_runtime(before, after) is not None:
            profile = PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1
            candidate = derive_activity_plan(transition, profile=profile)
            if candidate.activities and candidate.ready_for_execution:
                if (_registered_configuration_successor(before, after, candidate, registered_products)
                        and not runtime_management_planning_is_unsupported(
                            transition, registered_products=registered_products)):
                    return profile
                return None
        if _managed_image_nodes(before, after):
            recognized = False
            for profile in (PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
                    PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1):
                retained = derive_activity_plan(transition, profile=profile)
                if retained.activities and retained.ready_for_execution:
                    recognized = True
                    if (_registered_retained_image_shape(before, after, registered_products,
                            declared_checks=profile is PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1)
                            and not runtime_management_planning_is_unsupported(
                                transition, registered_products=registered_products)):
                        return profile
            if recognized:
                return None
    if type(transition) is not UpdateDeployment or not (
        _managed_update_candidate_shape(transition.current.graph, transition.desired.graph)
        or _managed_content_runtime(transition.current.graph, transition.desired.graph) is not None
        or _managed_image_nodes(transition.current.graph, transition.desired.graph)
        or _managed_selection_nodes(transition.current.graph, transition.desired.graph)
    ):
        return PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1
    profile = (PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1
        if _updates_authored_gateway(transition.current.graph, transition.desired.graph)
        else PlanDerivationProfile.MANAGED_UPDATE_V1)
    candidate = derive_activity_plan(transition, profile=profile)
    if (
        candidate.ready_for_execution
        and _managed_update_shape(
            transition.current.graph,
            transition.desired.graph,
            registered_products=registered_products,
        )
        and not runtime_management_planning_is_unsupported(
            transition, registered_products=registered_products,
        )
    ):
        return profile
    return None


def runtime_management_execution_is_unsupported(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    plan: ActivityPlan | None = None,
    *,
    codec: GraphDescriptorCodec = DEFAULT_GRAPH_CODEC,
    registered_products: tuple[RegisteredProduct, ...] = (),
    derivation_profile: PlanDerivationProfile | None = None,
) -> bool:
    """Support no-ops and exact recorded-profile fresh-owned or teardown shapes.

    Shape support grants no execution authority. A direct activity must belong
    to the supplied pinned plan; callers with no such plan receive no exception.
    """

    if derivation_profile is PlanDerivationProfile.EXISTING_RUNTIME_BOOTSTRAP_V1:
        # Every supported producer verified the complete route set before approval.
        # Recheck the approved graph pair, active registrations and historical
        # image/origin constraints here. Per-effect authority and receipts belong
        # to the coordinator and interpreters.
        if plan is None or not plan.activities:
            return True
        before, after = validate_graph(current, codec=codec), validate_graph(desired, codec=codec)
        if not before.valid or not after.valid:
            return True
        transition = Deploy(before, after)
        if type(transition) is not UpdateDeployment:
            return True
        canonical = derive_activity_plan(transition, profile=derivation_profile)
        return (not canonical.ready_for_execution or canonical != plan
            or _bootstrap_product_bindings(current, desired, registered_products) is None)
    # Parse independently of catalog contents. A malformed selected reference
    # cannot acquire a no-op exemption or leak its parser error into a receipt.
    if derivation_profile in (PlanDerivationProfile.MANAGED_HTTP_SAMPLE_BOOTSTRAP_V1,
            PlanDerivationProfile.MANAGED_SQL_HTTP_BOOTSTRAP_V1):
        # Shape only: the admission/coordinator owners independently require
        # the actual registered sample consumer and every original route.
        if plan is None or not plan.activities:
            return True
        try:
            first, second = validate_graph(current, codec=codec), validate_graph(desired, codec=codec)
            first.require_valid()
            second.require_valid()
            transition = Deploy(first, second)
            canonical = derive_activity_plan(transition, profile=derivation_profile)
            return (type(transition) is not InitialDeployment or not canonical.ready_for_execution
                or canonical != plan or not _fresh_owned_shape(desired, canonical)
                or not _explicit_lifecycle_products_match(desired, registered_products)
                or runtime_management_planning_is_unsupported(transition, registered_products=registered_products)
                or any(not any(product.reference == product_reference_in_node(node)
                    and _node_matches_product(node, product) for product in registered_products)
                    for node in desired.nodes.values()))
        except (KeyError, ValueError, TypeError, AttributeError):
            return True
    try:
        references = set(product_references_in_graph(current)) | set(
            product_references_in_graph(desired)
        )
    except ValueError:
        return True
    # This closed recorded profile cannot inherit legacy no-management/empty exemptions.
    # Revalidate its own compiler, never the fresh-preparation profile selector.
    if derivation_profile in (PlanDerivationProfile.RETAINED_IMAGE_INGRESS_V1,
            PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1,
            PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1,
            PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1):
        if plan is None:
            return True
        validated_current = validate_graph(current, codec=codec)
        validated_desired = validate_graph(desired, codec=codec)
        if not validated_current.valid or not validated_desired.valid:
            return True
        transition = Deploy(validated_current, validated_desired)
        if (derivation_profile is PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1
                and not _updates_authored_gateway(current, desired)):
            return True
        canonical = derive_activity_plan(transition, profile=derivation_profile)
        if (type(transition) is not UpdateDeployment or not canonical.activities
                or not canonical.ready_for_execution or plan != canonical):
            return True
        if derivation_profile is PlanDerivationProfile.RETAINED_MANAGEMENT_INGRESS_V1:
            return not _managed_update_shape(current, desired, registered_products=registered_products)
        if derivation_profile is PlanDerivationProfile.RETAINED_CONFIGURATION_DECLARED_CHECKS_V1:
            return not _registered_configuration_successor(current, desired, plan, registered_products)
        return not _registered_retained_image_shape(current, desired, registered_products,
            declared_checks=derivation_profile is PlanDerivationProfile.RETAINED_IMAGE_DECLARED_CHECKS_V1)
    registered_management = any(
        product.reference in references
        and (
            product.descriptor_document.product.runtime_contract.gateway_transit is not None
            or product.descriptor_document.product.runtime_contract.control_surfaces
        )
        for product in registered_products
    )
    if not registered_management and not any(
        _has_management_material(graph) for graph in (current, desired)
    ):
        return False
    if plan is None:
        return True
    validated_current = validate_graph(current, codec=codec)
    validated_desired = validate_graph(desired, codec=codec)
    if not validated_current.valid or not validated_desired.valid:
        return True
    if plan.activities:
        transition = Deploy(validated_current, validated_desired)
        if derivation_profile is PlanDerivationProfile.MANAGED_UPDATE_V1:
            canonical_plan = derive_activity_plan(
                transition, profile=derivation_profile,
            )
            return (
                type(transition) is not UpdateDeployment
                or not canonical_plan.ready_for_execution
                or plan != canonical_plan
                or not _managed_update_shape(
                    current,
                    desired,
                    registered_products=registered_products,
                )
            )
        if derivation_profile is not PlanDerivationProfile.MANAGEMENT_GRAPH_PAIR_V1:
            return True
        if type(transition) not in (InitialDeployment, TeardownDeployment):
            return True
        # Creation consumes Desired, teardown consumes Current. Membership-only
        # nodes still require products even though they expose no callable route.
        selected = desired if type(transition) is InitialDeployment else current
        if not _explicit_lifecycle_products_match(selected, registered_products,
                teardown=type(transition) is TeardownDeployment):
            return True
        canonical_plan = derive_activity_plan(transition, profile=derivation_profile)
        return (
            not canonical_plan.ready_for_execution
            or plan != canonical_plan
            or (
                type(transition) is InitialDeployment
                and not _fresh_owned_shape(desired, canonical_plan)
            )
            or runtime_management_planning_is_unsupported(
                transition, registered_products=registered_products,
            )
        )
    canonical_plan = compile_activity_plan(
        diff_graphs(validated_current, validated_desired)
    )
    return bool(canonical_plan.activities)


def _fresh_owned_shape(desired: DeploymentGraph, plan: ActivityPlan) -> bool:
    # InitialDeployment alone includes attached/external runtimes. Every managed
    # relation must have the compiler's owned-start/ingress-bootstrap branch.
    if any(
        value.lifecycle.ownership is not ResourceOwnership.OWNED
        for value in (*desired.runtimes.values(), *desired.nodes.values())
    ):
        return False
    starts = {
        value.operation.target.runtime_id for value in plan.activities
        if type(value.operation) is StartRuntime
    }
    managed = {
        runtime_id for runtime_id, runtime in desired.runtimes.items()
        if runtime.management is not None
    }
    if not managed or not managed <= starts:
        return False
    expected = {
        ManagementBootstrapStage.CONNECTOR_CONNECTED,
        ManagementBootstrapStage.AUTHENTICATED_MANAGEMENT_PATH,
        ManagementBootstrapStage.GATEWAY_INGRESS_READY,
    }
    return all(
        {
            value.operation.stage for value in plan.activities
            if type(value.operation) is ObserveManagementBootstrap
            and value.operation.target.runtime_id == runtime_id
        } == expected
        for runtime_id in managed
    )


def _has_management_material(graph: DeploymentGraph) -> bool:
    return any(runtime.management is not None for runtime in graph.runtimes.values()) or any(
        node.block_spec.gateway_transit is not None or node.block_spec.control_surfaces
        for node in graph.nodes.values()
    )


def _managed_update_shape(
    current: DeploymentGraph,
    desired: DeploymentGraph,
    *,
    registered_products: tuple[RegisteredProduct, ...],
) -> bool:
    """Bind closed managed add/remove and retained updates to registered truth.

    Core owns the generic graph delta and operation ordering. This Operations
    policy binds that algebra to active registered products and the one named
    configuration slot that the application selected for managed routing.
    """

    selection_nodes = _managed_selection_nodes(current, desired)
    if selection_nodes:
        if len(selection_nodes) != 1:
            return False
        return _managed_retained_participants_are_exact(
            current, desired, selection_nodes[0].runtime_id, registered_products,
        )
    content_runtime = _managed_content_runtime(current, desired)
    if content_runtime is not None:
        return _managed_retained_participants_are_exact(
            current, desired, content_runtime, registered_products,
        )
    image_nodes = _managed_image_nodes(current, desired)
    if image_nodes:
        if len(image_nodes) != 1:
            return False
        after = image_nodes[0]
        before = current.nodes[after.node_id]
        try:
            old = _selected_product(before, registered_products)
            new = _selected_product(after, registered_products)
            if old is None or new is None:
                return False
            old_product, new_product = old.descriptor_document.product, new.descriptor_document.product
            if (before.metadata["oci_image"] != old_product.image.execution_reference
                    or after.metadata["oci_image"] != new_product.image.execution_reference):
                return False
            if current.management_edges != desired.management_edges:
                # Both callers have already derived a runnable managed-update
                # plan. Core owns the first-binding delta and its ordering.
                return (_registered_first_receiver(old_product, new_product)
                    and _managed_retained_participants_are_exact(current, desired,
                        after.runtime_id, registered_products, instance_node=after.node_id))
            if (old_product.runtime_contract != new_product.runtime_contract
                    and not _registered_declaration_successor(old_product, new_product)):
                return False
        except (TypeError, ValueError, KeyError, AttributeError):
            return False
        return _managed_retained_participants_are_exact(
            current, desired, after.runtime_id, registered_products,
        )
    if not _managed_update_candidate_shape(current, desired):
        return False
    runtime_id = next(iter(current.runtimes))
    before_runtime = current.runtimes[runtime_id]
    if before_runtime.kind is not RuntimeKind.DOCKER:
        return False
    gateway_id = before_runtime.management.gateway_node_id

    before_ids = set(current.nodes)
    after_ids = set(desired.nodes)
    introduced = after_ids - before_ids
    removed = before_ids - after_ids
    changed_id = next(iter(introduced or removed))
    before_gateway = current.nodes[gateway_id]
    after_gateway = desired.nodes[gateway_id]
    if not _gateway_artifact_change_is_exact(before_gateway, after_gateway):
        return False

    products = {}
    try:
        for graph in (current, desired):
            for node in graph.nodes.values():
                product = _selected_product(node, registered_products)
                if product is None or not _node_matches_product(node, product):
                    return False
                products[(graph is desired, node.node_id)] = product
    except (TypeError, ValueError):
        return False
    if any(
        node.runtime_authority_deliveries
        for graph in (current, desired)
        for node in graph.nodes.values()
    ):
        return False
    try:
        configured_routes = tuple(
            _configured_management_routes(graph, gateway_id)
            for graph in (current, desired)
        )
        if any(
            not _management_routes_are_exact(
                configured,
                _expected_management_routes(
                    graph,
                    {node.node_id: products[(graph is desired, node.node_id)]
                     for node in graph.nodes.values()},
                    gateway_id,
                ),
            )
            for graph, configured in zip(
                (current, desired), configured_routes, strict=True,
            )
        ):
            return False
        before_aliases = {
            binding.target: binding.target_id
            for binding in configured_routes[0].targets
        }
        after_aliases = {
            binding.target: binding.target_id
            for binding in configured_routes[1].targets
        }
        if any(
            before_aliases[target] != after_aliases[target]
            for target in before_aliases.keys() & after_aliases.keys()
        ):
            return False
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False

    before_workloads = {
        node.node_id for node in current.nodes.values()
        if node.node_id != gateway_id and _has_readiness(node)
    }
    after_workloads = {
        node.node_id for node in desired.nodes.values()
        if node.node_id != gateway_id and _has_readiness(node)
    }
    if (
        len(before_workloads & after_workloads) != 1
        or before_workloads ^ after_workloads != {changed_id}
        or len(before_workloads | after_workloads) != 2
    ):
        return False
    retained_id = next(iter(before_workloads & after_workloads))
    changed_node = (desired if introduced else current).nodes[changed_id]
    if changed_node.lifecycle != ResourceLifecycle.owned_ephemeral():
        return False
    retained_product = products[(False, retained_id)]
    changed_product = products[(bool(introduced), changed_id)]
    if retained_product.reference != changed_product.reference:
        return False
    return products[(False, gateway_id)].reference == products[(True, gateway_id)].reference


def _managed_selection_nodes(current, desired):
    """Locate retained selection changes; Core decides the exact supported delta.

    Inspect management on both sides so removing it or moving the consumer
    cannot turn an unsupported selection candidate into a legacy profile.
    """
    return tuple(node for name, node in desired.nodes.items()
        if name in current.nodes
        and node.secret_selections != current.nodes[name].secret_selections
        and any(runtime is not None and runtime.management is not None
            for runtime in (current.runtimes.get(current.nodes[name].runtime_id),
                desired.runtimes.get(node.runtime_id))))


def _bootstrap_product_bindings(current, desired, registered_products):
    """Bind new installations and both ingress targets to active catalog entries."""
    try:
        products = {key: _selected_product(node, registered_products) for key, node in desired.nodes.items()}
        if any(product is None for product in products.values()):
            return None
        for key in desired.nodes.keys() - current.nodes.keys():
            node, product = desired.nodes[key], products[key]
            declared = product.descriptor_document.product
            if (not _node_matches_product(node, product) or declared.runtime_contract.retained_data_mounts
                    or node.metadata.get("oci_image") != declared.image.execution_reference):
                return None
        connectors = [products[item.connector_node_id].reference for item in desired.public_ingresses]
        if connectors[0] != connectors[1]:
            return None
        for ingress in desired.public_ingresses:
            key, socket = ingress.target.node_id, ingress.target.provider_socket
            contract = products[key].descriptor_document.product.runtime_contract
            ports = [port.container_port for port in contract.provider_ports if port.provider_socket == socket]
            endpoint = desired.node(key).endpoint(socket)
            if (not any(v.name == socket and v.protocol == Protocol.HTTP for v in contract.sockets.providers)
                    or len(ports) != 1 or endpoint.protocol != Protocol.HTTP
                    or endpoint.url != f"http://{key}:{ports[0]}"):
                return None
        return products
    except (TypeError, AttributeError, KeyError, ValueError, IndexError):
        return None


def _registered_bootstrap_products(current, desired, registered_products):
    products = _bootstrap_product_bindings(current, desired, registered_products)
    if products is None:
        return False
    try:
        runtime, = desired.runtimes.values()
        gateway = runtime.management.gateway_node_id
        return _management_routes_are_exact(_configured_management_routes(desired, gateway),
            _expected_management_routes(desired, products, gateway, runtime_id=runtime.runtime_id))
    except (TypeError, AttributeError, KeyError, ValueError):
        return False


def retained_image_has_pull_authority(pull_store, workspace_id, plan, desired, registered_products, *, first_binding=False):
    """Check every replacement before admitting either side of a first binding."""
    targets = tuple(activity.operation.target.node_id for activity in plan.activities
        if type(activity.operation) is ReconcileNode)
    if len(targets) != (2 if first_binding else 1) or len(set(targets)) != len(targets):
        raise ValueError("unexpected retained replacement targets")
    for target in sorted(targets):
        product = _selected_product(desired.node(target), registered_products)
        if product is None or product.workspace_id != workspace_id:
            raise ValueError("retained image registration is unavailable")
        if pull_store.has_active_for_image(workspace_id, product.descriptor_document.product.image):
            return True
    return False


def _registered_configuration_successor(current, desired, plan, registered_products):
    """Verify the registered full contract on both sides of an eligible graph delta."""
    target, = (a.operation.target.node_id for a in plan.activities if type(a.operation) is ReconcileNode)
    before, after = current.node(target), desired.node(target)
    old, new = (_selected_product(node, registered_products) for node in (before, after))
    if old is None or new is None:
        return False
    previous, successor = (registered.descriptor_document.product for registered in (old, new))
    left, right = previous.runtime_contract, successor.runtime_contract
    if before.lifecycle.data and (
        old.reference != new.reference
        or {mount.resource_id for mount in left.retained_data_mounts}
            != {resource.resource_id for resource in before.lifecycle.data}
    ):
        # The graph names retained resources. Only the registered product binds
        # those identities to the paths Docker must preserve across replacement.
        return False
    if (before.metadata.get("oci_image") != previous.image.execution_reference
            or after.metadata.get("oci_image") != successor.image.execution_reference
            or replace(successor, identity=previous.identity, runtime_contract=left) != previous):
        return False
    # Preserve old defaults, requirements, and all other declaration fields.
    # Only a graph-authored addition may account for a new registered slot.
    if (not set(left.configuration_artifacts) <= set(right.configuration_artifacts)
            or not set(left.configuration_requirements) <= set(right.configuration_requirements)
            or not set(left.public_environment) <= set(right.public_environment)
            or replace(right, configuration_artifacts=left.configuration_artifacts,
                configuration_requirements=left.configuration_requirements,
                public_environment=left.public_environment) != left):
        return False
    return _managed_retained_participants_are_exact(
        current, desired, after.runtime_id, registered_products, declared_checks=True)


def _registered_retained_image_shape(current, desired, registered_products, *, declared_checks=False):
    """Bind the separate Core image relation to exact active full-contract truth."""
    try:
        nodes = _managed_image_nodes(current, desired)
        if len(nodes) != 1:
            return False
        after = nodes[0]
        before = current.nodes[after.node_id]
        old = _selected_product(before, registered_products)
        new = _selected_product(after, registered_products)
        if old is None or new is None:
            return False
        old_product, new_product = old.descriptor_document.product, new.descriptor_document.product
        if declared_checks:
            permitted_image = replace(old_product.image, digest=new_product.image.digest,
                provenance=new_product.image.provenance)
            if replace(old_product, identity=new_product.identity, image=permitted_image) != new_product:
                return False
        if (old_product.runtime_contract != new_product.runtime_contract
                or before.metadata["oci_image"] != old_product.image.execution_reference
                or after.metadata["oci_image"] != new_product.image.execution_reference):
            return False
        retained_receiver = (current.management_edges == desired.management_edges
            and before.public_environment == after.public_environment
            and any(edge.member == after.node_id and edge.gateway != edge.member and edge.socket is not None
                    for edge in desired.management_edges))
        return _managed_retained_participants_are_exact(
            current, desired, after.runtime_id, registered_products, declared_checks=declared_checks,
            instance_node=after.node_id if retained_receiver else None)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False


def _managed_image_nodes(current, desired):
    """Recognize image candidates without treating malformed ones as another profile."""
    if set(current.nodes) != set(desired.nodes):
        return ()
    return tuple(node for name, node in desired.nodes.items()
        if desired.runtimes[node.runtime_id].management is not None
        and any(node.metadata.get(key) != current.nodes[name].metadata.get(key)
            for key in ("product_identity", "product_descriptor_digest", "oci_image")))


def _managed_content_runtime(current, desired):
    """Locate a content candidate; the common Core compiler owns its exact law."""
    if set(current.nodes) != set(desired.nodes):
        return None
    changed = tuple(node for name, node in desired.nodes.items()
        if node.configuration_artifacts != current.nodes[name].configuration_artifacts)
    if len(changed) != 1:
        return None
    node = changed[0]
    runtime = desired.runtimes.get(node.runtime_id)
    if runtime is None or runtime.management is None:
        return None
    # Gateway route changes belong to the separately recognized add/remove law.
    if node.node_id == runtime.management.gateway_node_id:
        return None
    return node.runtime_id


def _registered_first_receiver(previous, successor):
    """Permit only the receiver slot, wrapper path and declared health transition."""
    old, new = previous.runtime_contract, successor.runtime_contract
    if (old.control_surfaces or len(new.control_surfaces) != 1
            or product_configuration_slots(old) or len(product_configuration_slots(new)) != 1
            or previous.product_family != successor.product_family
            or previous.image.platforms != successor.image.platforms):
        return False
    select_receiver_node_control_configuration_slot(
        artifacts=new.configuration_artifacts, requirements=new.configuration_requirements,
        environment=new.public_environment, control_surfaces=new.control_surfaces)
    ordinary = tuple(item for item in new.public_environment
                     if item.name != WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT)
    # The graph already pins capabilities and checks on both sides. Registered
    # port numbers, socket contracts, default values and storage must agree too.
    return replace(new, public_environment=ordinary, configuration_artifacts=(),
        configuration_requirements=(), capabilities=old.capabilities,
        control_surfaces=(), verification=old.verification) == old


def _managed_retained_participants_are_exact(current, desired, runtime_id, registered_products, *,
                                              declared_checks=False, instance_node=None):
    """Bind every participant and the complete routes of the affected runtime."""
    try:
        runtime = desired.runtimes[runtime_id]
        if runtime.kind is not RuntimeKind.DOCKER:
            return False
        gateway_id = runtime.management.gateway_node_id
        workspace = None
        for graph in (current, desired):
            products = {}
            for node in graph.nodes.values():
                if node.runtime_id != runtime_id:
                    continue
                product = _selected_product(node, registered_products)
                if product is None or (node.runtime_authority_deliveries and not declared_checks):
                    return False
                if instance_node is not None:
                    workspace = workspace or product.workspace_id
                    if product.workspace_id != workspace:
                        return False
                if not _node_matches_product(node, product, instance_override=node.node_id == instance_node):
                    return False
                products[node.node_id] = product
            if not _management_routes_are_exact(
                _configured_management_routes(graph, gateway_id),
                _expected_management_routes(graph, products, gateway_id, runtime_id=runtime_id,
                    include_liveness=declared_checks),
            ):
                return False
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False
    return True


def _registered_declaration_successor(before, after) -> bool:
    """Bind Core's admitted declaration pair to complete registered defaults.

    An unchanged default is a structural template, not installed authority.
    A changed default must preserve its own identity and public trust exactly.
    """
    old, new = before.runtime_contract, after.runtime_contract
    if before.image != after.image or old.control_surfaces == new.control_surfaces:
        return False
    wrappers = tuple(select_receiver_node_control_configuration_slot(
        artifacts=contract.configuration_artifacts, requirements=contract.configuration_requirements,
        environment=contract.public_environment,
        control_surfaces=contract.control_surfaces) for contract in (old, new))
    original, successor = wrappers
    if isinstance(original, ConfigurationArtifactRequirement) or isinstance(successor, ConfigurationArtifactRequirement):
        return (
            isinstance(original, ConfigurationArtifactRequirement)
            and isinstance(successor, ConfigurationArtifactRequirement)
            and original == successor
            and replace(new, control_surfaces=old.control_surfaces) == old
        )
    if replace(successor, content=original.content, source_digest=original.source_digest) != original:
        return False
    if original != successor:
        codec = ReceiverNodeControlConfigurationCodec()
        previous, updated = (codec.decode_bytes(value.content.encode("utf-8")) for value in wrappers)
        if (previous.declaration.surface != old.control_surfaces[0]
                or updated.declaration.surface != new.control_surfaces[0]
                or replace(updated, declaration=previous.declaration) != previous
                or replace(updated.declaration, surface=previous.declaration.surface) != previous.declaration):
            return False
    restored = replace(new, control_surfaces=old.control_surfaces,
        configuration_artifacts=tuple(original if value.artifact_id == successor.artifact_id else value
            for value in new.configuration_artifacts))
    return restored == old


def _managed_update_candidate_shape(
    current: DeploymentGraph,
    desired: DeploymentGraph,
) -> bool:
    """Identify the bounded add/remove family before product admission.

    A recognizable but malformed A/B/C candidate must not fall back to the
    legacy graph-pair profile. Other established management updates retain
    their existing planning profile and remain subject to execution admission.
    """

    if set(current.runtimes) != set(desired.runtimes) or len(current.runtimes) != 1:
        return False
    runtime_id = next(iter(current.runtimes))
    before_runtime = current.runtimes[runtime_id]
    after_runtime = desired.runtimes[runtime_id]
    if (
        before_runtime.management is None
        or before_runtime.management != after_runtime.management
        or replace(before_runtime, children=()) != replace(after_runtime, children=())
    ):
        return False
    gateway_id = before_runtime.management.gateway_node_id
    if gateway_id not in current.nodes or gateway_id not in desired.nodes:
        return False
    introduced = set(desired.nodes) - set(current.nodes)
    removed = set(current.nodes) - set(desired.nodes)
    if (len(introduced), len(removed)) not in ((1, 0), (0, 1)):
        return False
    return replace(
        current.nodes[gateway_id], configuration_artifacts=(),
    ) == replace(
        desired.nodes[gateway_id], configuration_artifacts=(),
    )


def _gateway_artifact_change_is_exact(before, after) -> bool:
    before_artifacts = {value.artifact_id: value for value in before.configuration_artifacts}
    after_artifacts = {value.artifact_id: value for value in after.configuration_artifacts}
    if set(before_artifacts) != _GATEWAY_ARTIFACT_IDS or set(after_artifacts) != _GATEWAY_ARTIFACT_IDS:
        return False
    target_before = before_artifacts["gateway-health-targets"]
    target_after = after_artifacts["gateway-health-targets"]
    if (
        target_before.target_path != _GATEWAY_TARGETS_PATH
        or target_after.target_path != _GATEWAY_TARGETS_PATH
        or target_before == target_after
    ):
        return False
    return all(
        before_artifacts[artifact_id] == after_artifacts[artifact_id]
        for artifact_id in _GATEWAY_ARTIFACT_IDS - {"gateway-health-targets"}
    )


def _explicit_lifecycle_products_match(graph, registered_products, *, teardown=False):
    """Instance content may vary. Product retention and image pins may not."""
    if not graph.management_edges:
        return True
    for node in graph.nodes.values():
        product = _selected_product(node, registered_products)
        if product is None:
            return False
        declared = product.descriptor_document.product
        if node.lifecycle != declared.runtime_contract.lifecycle:
            return False
        # A retention declaration alone does not move writes out of the
        # container. Require the pinned contract to bind every retained ID.
        if (teardown and node.lifecycle.data
                and {mount.resource_id for mount in declared.runtime_contract.retained_data_mounts}
                    != {resource.resource_id for resource in node.lifecycle.data}):
            return False
        image = declared.image.execution_reference
        if node.metadata.get("oci_image", image) != image:
            return False
    return True


def _selected_product(node, registered_products):
    reference = product_reference_in_node(node)
    matches = tuple(
        product for product in registered_products
        if product.reference == reference
        and product.status is RegisteredProductStatus.ACTIVE
    )
    return matches[0] if reference is not None and len(matches) == 1 else None


def _node_matches_product(node, product: RegisteredProduct, *, instance_override=False) -> bool:
    contract = product.descriptor_document.product.runtime_contract
    if instance_override:
        # Core requires the same instance values across the two revisions.
        # Only the receiver's configuration path must also match its default.
        def binding_keys(bindings):
            return sorted((item.name, item.value if item.name == WORKLOAD_NODE_CONTROL_CONFIGURATION_ENVIRONMENT
                           else None) for item in bindings)
        if binding_keys(node.public_environment) != binding_keys(contract.public_environment):
            return False
    elif frozenset(node.public_environment) != frozenset(contract.public_environment):
        return False
    return (
        node.sockets == contract.sockets
        and node.lifecycle == contract.lifecycle
        and set(node.block_spec.capabilities) == set(contract.capabilities)
        and node.block_spec.verification == contract.verification
        and node.block_spec.control_surfaces == contract.control_surfaces
        and node.block_spec.gateway_transit == contract.gateway_transit
        and _configuration_slots(node.configuration_artifacts)
            == _configuration_slots(product_configuration_slots(contract))
        and node.secret_deliveries == contract.secret_deliveries
    )


def _configuration_slots(artifacts):
    return tuple(sorted(
        (value.artifact_id, value.target_path, value.media_type, value.file_mode)
        for value in artifacts
    ))


def _configured_management_routes(graph, gateway_id):
    artifacts = {
        artifact.artifact_id: artifact
        for artifact in graph.nodes[gateway_id].configuration_artifacts
    }
    return ReceiverManagementRoutesCodec().decode_bytes(
        artifacts["gateway-health-targets"].content.encode("utf-8")
    )


def _expected_management_routes(graph, products, gateway_id, *, runtime_id=None, include_liveness=False):
    configurations = {}
    for node in graph.nodes.values():
        if runtime_id is not None and node.runtime_id != runtime_id:
            continue
        if (node.node_id != gateway_id and not _has_readiness(node)
                and not (include_liveness and any(NodeHealthReadKind.LIVENESS in surface.health_reads
                    for surface in node.block_spec.control_surfaces))):
            continue
        artifact = select_receiver_node_control_configuration_artifact(
            artifacts=node.configuration_artifacts,
            environment=node.public_environment + node.socket_environment,
            control_surfaces=node.block_spec.control_surfaces,
        )
        configured = ReceiverNodeControlConfigurationCodec().decode_bytes(
            artifact.content.encode("utf-8")
        )
        target = configured.target
        if (
            target.runtime_id.value != node.runtime_id
            or target.node_id.value != node.node_id
            or target.provider_socket_name.value
            != configured.declaration.surface.provider_socket_name.value
            or not any(
                socket.name == target.provider_socket_name.value
                for socket in node.sockets.providers
            )
        ):
            raise ValueError
        configurations[node.node_id] = configured

    gateway = configurations[gateway_id]
    bindings = []
    for node_id, configured in configurations.items():
        product = products[node_id]
        contract = product.descriptor_document.product.runtime_contract
        provider_socket = configured.target.provider_socket_name.value
        sockets = tuple(
            socket for socket in graph.nodes[node_id].sockets.providers
            if socket.name == provider_socket
        )
        ports = tuple(
            port.container_port
            for port in contract.provider_ports
            if port.provider_socket == provider_socket
        )
        if (
            configured.target.workspace_id.value != product.workspace_id
            or len(sockets) != 1
            or sockets[0].protocol is not Protocol.HTTP
            or len(ports) != 1
        ):
            raise ValueError
        bindings.append((
            configured.target,
            configured.declaration,
            f"http://{node_id}:{ports[0]}",
        ))
    return gateway.target, frozenset(bindings)


def _management_routes_are_exact(configured, expected) -> bool:
    """Compare complete route semantics without inventing caller-owned aliases."""

    gateway_target, expected_bindings = expected
    if configured.gateway_target != gateway_target:
        return False
    return {
        (binding.target, binding.declaration, binding.origin)
        for binding in configured.targets
    } == expected_bindings


def _has_readiness(node) -> bool:
    return any(
        NodeHealthReadKind.READINESS in surface.health_reads
        for surface in node.block_spec.control_surfaces
    )
