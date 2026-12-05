"""Decode the bounded verification result shared by outcome and invocation records."""

from control_plane_kit_core.verification import (
    HttpVerificationEvidence,
    RedisVerificationEvidence,
    VerificationCapability,
    VerificationCompleted,
    VerificationIdentity,
    VerificationOutcome,
)


def _exact_verification_fields(value, keys):
    if type(value) is not dict or set(value) != keys:
        raise ValueError("verification descriptor shape is invalid")
    return value


def verification_completed_from_descriptor(value: object) -> VerificationCompleted:
    row = _exact_verification_fields(
        value,
        {"type", "identity", "capability", "outcome", "attempts", "evidence"},
    )
    if row["type"] != "verification-completed":
        raise ValueError("runtime verification completion is invalid")
    identity = _exact_verification_fields(
        row["identity"],
        {"node_id", "graph_id", "check_id"},
    )
    evidence = _verification_evidence(row["evidence"])
    return VerificationCompleted(
        VerificationIdentity(
            identity["node_id"],
            identity["graph_id"],
            identity["check_id"],
        ),
        VerificationCapability(row["capability"]),
        VerificationOutcome(row["outcome"]),
        row["attempts"],
        evidence,
    )


def _verification_evidence(value: object) -> object:
    if value is None:
        return None
    if type(value) is not dict:
        raise ValueError("runtime verification evidence is invalid")
    kind = value.get("kind")
    if kind == "http":
        legacy = {"kind", "status_code", "response_bytes"}
        keys = set(value)
        if keys == legacy:
            return HttpVerificationEvidence(
                value["status_code"],
                value["response_bytes"],
            )
        if keys == legacy | {"expected_body_sha256", "body_sha256_matches"}:
            return HttpVerificationEvidence(
                value["status_code"],
                value["response_bytes"],
                expected_body_sha256=value["expected_body_sha256"],
                body_sha256_matches=value["body_sha256_matches"],
            )
    elif kind == "redis" and set(value) == {"kind", "response_bytes"}:
        return RedisVerificationEvidence(value["response_bytes"])
    raise ValueError("runtime verification evidence is invalid")
