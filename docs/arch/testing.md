# Testing

The suite mirrors the architecture: AgL is tested pass by pass and by whole programs, commands through their CLI surface, and primitives and domain packages by focused tests. Test-writing conventions are in `tests/AGENTS.md`. Tests assert behavior, never exact help, warning, or error text.

## Strategy

- **AgL passes** have their own suites, built on shared helpers that produce a real module graph or run programs through `PipelineDriver` with fake agents and shells.
- **AgL corpora** under `tests/agl/` hold programs with scenario files that script agents, shells, and HTTP and state the expected outcome; the format is in `tests/agl/README.md`. Static rejections, multi-file programs, and package fixtures have their own suites.
- **Commands** are tested at the CLI boundary; multi-command user workflows live in `tests/test_e2e.py`, which runs the checkout's CLI in separate processes.
- **Domain and primitives** use real archives, manifests, git, filesystem, and loopback HTTP. Agents, unavailable tools, and remote HTTP are faked.
- **Forking tests** run through the isolated runner, because AgL can fork only from a single-threaded process and xdist workers are not. The isolated runner and the e2e harness share a launcher that forks each run from a preloaded process, one of each kind for all workers; `AGM_TEST_NO_ZYGOTE` turns it off to prove that nothing depends on inherited state.
- **Parallel runs** use one xdist worker per hardware thread. The controller prepares in the background what every worker needs: the compiled standard library and coverage's static analysis, the latter kept between runs in pytest's cache.

## Gates and Invariants

`just check` runs the static gates concurrently with the suite:

- **Typing, lint, dead code** — strict mypy, ruff, and vulture; use from tests alone does not keep code alive.
- **Package layering** — `tests/test_agl_dependencies.py` asserts the AgL import contract ([agl/index.md](agl/index.md)); `tests/test_startup_imports.py` keeps costly modules out of a trivial `agm` run.
- **Coverage** — 100% line and branch coverage of `src/` and `packages/stdlib/src/`. E2e `agm` processes are not measured.
- **Command coverage** — every leaf command must be dispatched by an e2e run.
- **Documentation** — every `agl` fence in the language reference and the tutorial runs through the static pipeline, and the strict docs build validates cross-links.
- **Grammar conformance** — the portable highlighting grammar is compared with the exact lexical tier ([highlighting.md](highlighting.md)).
- **AgL layout style** — `tools/agl_style.py` checks AgL sources, doc fences, and embedded test snippets.
- **Bundled packages** — `just check-packages` checks every package in `packages/`, allowing no unquoted exec hole, and runs their AgL tests.
- **Test cost** — a per-test ceiling in CPU seconds, which vary far less with machine load than elapsed time does.

The suite itself enforces:

- **Self-validation** — compiler and runtime self-checks gated by `agnette.agl.self_validation` are on for in-process tests and off in e2e subprocesses and production.
- **Hermeticity** — each test gets an empty home, no inherited AgM context, and the repository's standard library.
- **No real agents, network, or tmux** — starting an agent, sending unscripted HTTP, or running a package installer or tmux fails the test.
- **Resource limits** — a runaway allocation fails its own test, not the worker.

Outside `just check`, `just test-neutral-tmp` finds assertions that pass only because of the test's own name, `just test-budget` ranks tests by cost, and `tools/mutation_check.py` replays pinned semantic mutants. `just test-kde`, `test-textmate`, `test-sublime`, and `test-emacs` run the generated definitions and the Emacs mode in their real engines.

## Code Entry Points

- `tests/test_agl_*.py` — AgL pass suites; `tests/test_agl_e2e.py`, `test_agl_multifile.py` — acceptance suites over `tests/agl/`.
- `tests/agl/scenario_harness.py`, `isolated_runner.py`, `module_graph.py`, `ir_harness.py` — corpus harness, isolated runner, pass-level helpers.
- `tests/test_e2e.py` — command e2e suite; `tests/_zygote.py`, `_agm_zygote.py` — the shared launcher and its e2e client.
- `tests/conftest.py`, `tests/_stdlib_seed.py`, `tests/_isolation.py`, `tests/_*_helpers.py` — shared fixtures, the compiled library, guards, and fakes; `_agl_testing_helpers.py` runs a single AgL `@test`.
- `tests/_command_coverage.py`, `_durations.py`, `_coverage_*.py` — command coverage, CPU cost, coverage support.
- `tests/test_agl_highlight_*.py` — highlighting suites; `tools/highlight_*.py`, `config/{kde,textmate}/tests/` — native-engine harnesses.
- `justfile` — all gates.
