[Source](../../../../../control-plane-kit-operations/src/control_plane_kit_operations/revision_history.py). Maintain this note with the source and its selected dependencies.

A workspace history position names one UTC instant, kind, identity and revision within one workspace. Revisions use the draft ID and positive ordinal. Runs use the run ID and a zero ordinal. Positions do not convey read authority.

Saved origin requires the immutable preparation source, session, start action and full plan correspondence. Historical advancement requires a matching action and event. Neither a graph identity match nor a successful run alone proves those facts. See the [history tests](../../../../../control-plane-kit-operations/tests/test_workspace_history.py).
