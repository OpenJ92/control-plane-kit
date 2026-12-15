Source: [graph.py](../../../../../../control-plane-kit-core/src/control_plane_kit_core/topology/graph.py).
Maintain this companion with source and imported contract changes.

## First receiver on a retained workload (#2184)

`DeploymentGraph.management_edges` holds authored gateway-to-member relationships sorted by stable ID. A callable edge adds a socket and declared health kind together. A membership-only edge contributes no call. Duplicate IDs and duplicate gateway, member and socket combinations are rejected.

RuntimeRecord stores one optional keyword-only RuntimeManagement value. Node
stores gateway transit only through BlockSpec, with no duplicate field. Public
descriptors preserve present declarations and omit absence so legacy graph bytes
remain unchanged. These are references and advertisements, never executable
authority or observations. Canonical relationship rules are owned by codec.py;
the health selector is documented in validation.py.md.
