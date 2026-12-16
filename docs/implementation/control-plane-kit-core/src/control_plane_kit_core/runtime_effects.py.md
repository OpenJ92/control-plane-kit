Source: [runtime_effects.py](../../../../../control-plane-kit-core/src/control_plane_kit_core/runtime_effects.py).
Maintain this companion with source and imported contract changes.

Runtime effect request/material/result values describe the pure execution
boundary. `RuntimeProductMaterial` must contain a requirement-free concrete
product; construction and descriptor decoding reject unresolved configuration
requirements. Its reference still identifies the original registered document,
while its product may contain selected instance payloads. Product identity must
match, but materialized descriptor digest need not equal the registered digest.

This guard does not prove selection or registration. Operations #2012 must match
the registered required/concrete slot union before discharging requirements,
preserve reference/image and retain historical no-fresh-resolution cleanup.
No effect dispatch, secret selection, history, retry or provider behavior changes.

## Retained image replacement

For a configured Docker reconciliation, `RetainedImagePredecessor.for_materials`
checks that the prior and desired products differ only in image digest, build
provenance and product pins. It binds the exact desired process material,
workspace, plan, graph pair and runtime authority to the prior request fingerprint
and the installed container incarnation reported by the earlier receipt.
The optional `retained_image_predecessor` field survives request/intent conversion
and read-only observation. Historical descriptors omit the field.

Operations selects the successful prior receipt, checks current registration and
authorizes dispatch. Docker checks the observed container and mounts before
removal. The predecessor descriptor contains product pins and fingerprints only.

## Same-image configuration predecessor

For a single owned Docker node adding public startup settings and a read-only file, the request binds the accepted old material and its file allocations to the proposed material and allocations. Both sides identify the same image and runtime access. The predecessor keeps its historical request and observed container fingerprints. A changed selection on an existing protected file requires separate, version-specific authorizations for the old and new reads. Raw credentials are excluded from this evidence. Requests that omit the new optional field keep their original representation.

A credential-only replacement on a stateful node binds the old and new selected
versions to the same product and exactly the same public-file allocations.
Every retained data resource must have a registered mount. The interpreter
checks the actual mounted volumes against this pair before replacing the node.

## First management binding · Servers #471

FirstBindingPredecessor binds an ordinary node's original creation or a gateway's
accepted route installation to one approved graph pair and one proposed file
selection. The workload has no previous file allocation. A gateway retains its
registration and all unrelated allocations. The provider must inspect the actual
incarnation before replacement. No fingerprint grants authority to dispatch.
