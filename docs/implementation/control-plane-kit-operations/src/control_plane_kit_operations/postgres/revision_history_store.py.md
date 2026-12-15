[Source](../../../../../../control-plane-kit-operations/src/control_plane_kit_operations/postgres/revision_history_store.py). Maintain this note alongside its source and selected dependencies.

The revision-specific readers use exact draft membership. The workspace reader instead merges revision and run identities before applying a strict temporal seek and a global page limit. Each run belongs to the workspace through its own plan, session and execution request. Inline runs can appear without a saved source.

Only the requested markers (up to ten) reach source and receipt decoding. One extra identity is validated to signal continuation. Its evidence is checked on the next page. This bounds transferred rows and projection work. Searches and sorts inside PostgreSQL can still grow with the history. See the [measurement test](../../../../../../control-plane-kit-operations/tests/test_workspace_history.py).
