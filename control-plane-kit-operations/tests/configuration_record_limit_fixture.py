"""Exercise record-edge laws below the independent weighted byte ceiling."""

from unittest.mock import patch


def with_reachable_record_limit(test):
    # A production-sized record ceiling cannot be reached by successful reads:
    # even an empty record costs 128 bytes. Scope the smaller test policy to
    # this one test; the production byte limit and SQL transports still apply.
    owner = "control_plane_kit_operations.configuration_preparation.MAX_CONFIGURATION_EVIDENCE_RECORDS"
    reader = "control_plane_kit_operations.postgres.configuration_evidence.MAX_CONFIGURATION_EVIDENCE_RECORDS"
    return patch(owner, 8192)(patch(reader, 8192)(test))
