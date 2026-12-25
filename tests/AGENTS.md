# Testing Policy

Prefer behavior tests that assert user-visible outcomes: command output, exit codes,
filesystem changes, git state, and invocations of external tools through the existing
fake-binary e2e harness.

Mock only at external boundaries such as subprocess helpers, `tmux`, `git`, `claude`,
`srt`, `shutil.which`, environment variables, the filesystem, and clocks. Avoid tests
whose primary assertion is that an internal AgM function was called with a specific
argument list or call order.

Parser-contract tests may mock handlers to verify the CLI surface maps accepted flags
and arguments to command fields. Private helper tests should remain only when the helper
is a pure, stable contract that is clearer to verify directly than through a command.

The e2e backbone in `tests/test_e2e.py` covers command behavior for all commands. Add new command-behavior coverage there before deleting lower-level tests for the same path.

## Instructions

- The tests MUST NOT depend on global AgM config, environment, or the home directory. The test suite MUST be isolated and give the same results regardless of currently installed AgM version.
- NO flaky tests!
- Never let elapsed real time decide a result: a child can take many seconds to start on a loaded machine. Wait for an event, bounded only by `DEADLOCK_TIMEOUT` (`tests/_timeouts.py`); let a process that must be killed sleep `OUTLIVES_DEADLOCK`; and where a timeout is itself under test, advance the clock (`pass_time`) once the state it needs is reached.
- Keep tests fast. `just test` fails any test that overruns the CPU ceiling in its `check_cpu_budget`; `just test-budget` ranks tests by cost so the ceiling can be recalibrated, and `just test-budget test_cpu_budget=<seconds>` tries out a candidate number. Measure cost in CPU seconds, never wall clock — under `-n auto` a test's wall time tracks the load average rather than the test, while its CPU time at most about doubles on a fully loaded machine, which the ceiling's headroom absorbs.
- Do not let an assertion pass on the strength of its own test's name: pytest builds `tmp_path` from the test name, so a path in an error message can contain the word being asserted. `just test-neutral-tmp` re-runs the suite with neutrally named temp directories and fails any assertion that does.
