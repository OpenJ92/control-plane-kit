Source: [test_first_management_binding.py](../../../../control-plane-kit-core/tests/test_first_management_binding.py).

## First receiver on a retained workload (#2184)

The graph starts with a gateway observing itself and two peers. Adding a
receiver to the running workload must preserve all three targets and the
greeting. The example exercises both legacy and explicit predecessors.

The test checks predecessor relationships in the compiled plan. Installing
the workload precedes the gateway change, and signed readiness depends on
the verified path. Membership alone adds no call. A later image change
retains the route. A changed check at the same socket requires review.

Negative cases cover a mismatched route document, invalid endpoint or binding,
lost probes, inconsistent capabilities and changes to unrelated targets.
These are pure graph and planning checks. No gateway is contacted.
