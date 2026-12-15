Source: [compiler.py](../../../../../../control-plane-kit-core/src/control_plane_kit_core/topology/compiler.py).
Maintain this companion with source and imported contract changes.

## First receiver on a retained workload (#2184)

`render_management_routes` follows explicit, callable edges from one gateway. Resolve each member's selected receiver and private HTTP endpoint. The gateway's own receiver identifies the owner. Never read the prior routes to decide which targets to emit. The authoring caller materializes the returned document into the gateway's registered slot.

Compilation copies the authored runtime's management selection into RuntimeRecord.
Gateway, connector and ingress must already exist in the supplied complete
topology. No implicit children, ingress, routes, credentials or permission are
inserted. Product instantiation preserves the transit role through BlockSpec;
canonical graph validation subsequently checks the relationship.
