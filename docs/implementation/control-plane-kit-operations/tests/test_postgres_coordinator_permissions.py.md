# test_postgres_coordinator_permissions.py

## #2174 evidence measurement

Existing real-store scenarios now also assert immutable command read measurements: a recording-only handoff restart retains a partial known subtotal without redispatch; fresh native denial retains a complete sample attributed only after the approved activity lookup, and exact replay preserves it. These assertions do not substitute a fake durable state machine or change approval, denial or recovery laws.
