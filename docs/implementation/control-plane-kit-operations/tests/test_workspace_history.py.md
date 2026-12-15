[Source](../../../../control-plane-kit-operations/tests/test_workspace_history.py). Maintain this note with the test and its selected dependencies.

The focused Operations Docker tests cover tied revisions and runs, source attribution, independent Run Graph lookup, seek behavior after insertion, authorization and recorded advancement. A pass-through observer measures actual rows and bytes returned to Operations in the disposable PostgreSQL test. It does not measure the database server’s internal sort or scan work.

Negative cases distinguish an invalid retry on a later page from this page’s evidence and a recorded run from independently validated Run Graph detail. Run IDs establish receipt identity even when recorded timestamp order differs from setup order.
