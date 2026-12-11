# Tasks

- [x] 1.1 Add a regression test proving multiple expired attempts produce one terminal retry decision and one enqueue.
- [x] 1.2 Implement single-owner abandoned-attempt reconciliation while preserving cancellation and retry limits.
- [x] 1.3 Run focused unit and SQLite integration tests and validate the OpenSpec change.
- [x] 1.4 Resolve relative persisted jobs paths from the run configuration directory and add regression coverage.
- [x] 1.5 Verify controlled or synthetic abandoned-inline recovery through the supported path, preserving the native persisted jobs input path and proving that uncertain ownership does not enqueue a replacement.

Evidence: `pytest -q tests/test_fitcv_cp/test_app.py -k "get_run_detail_keeps_running_for_inline_started_job_status or get_run_detail_keeps_running_for_inline_missing_job_status or get_runs_list_keeps_running_for_inline_missing_job_status or admin_runs_keeps_running_for_inline_missing_job_status"` passed 4 tests; inline `missing` and `started` states stayed `running` with no terminal update/event. `pytest -q tests/test_fitcv_cp/test_reconcile_integration_sqlite.py` passed 2 tests; duplicate expired attempts produced one enqueue. Tests used persisted `jobs_path` and `config_path` values and did not enqueue replacement for uncertain inline ownership.
