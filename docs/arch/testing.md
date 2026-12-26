# Testing

The suite mirrors the architecture: AgL is tested pass by pass plus whole-program acceptance corpora, commands through their CLI surface, and primitives and domain packages by focused unit tests. The suite lives under `tests/`; `tests/AGENTS.md` holds the test-writing conventions.

## Strategy

- **AgL passes** have their own suites. Scope and typecheck suites build a real `ModuleGraph` (`tests/agl/module_graph.py`); evaluation helpers (`tests/agl/ir_harness.py`) run programs through `PipelineDriver` with fake agents and shells.
- **AgL corpora** under `tests/agl/` (format: `tests/agl/README.md`): programs with multi-scenario sidecars run through one scenario harness (`tests/agl/scenario_harness.py`), which scripts agents, shells, and HTTP and asserts each scenario's expectations, exact static warnings included. Static rejections, multi-file programs, and package fixtures have their own suites.
- **Isolated runner** (`tests/agl/isolated_runner.py`) runs a scenario or callable in a fresh single-threaded process, because AgL forking requires a single-threaded process and xdist workers carry a second thread. Runs fork from a preloaded per-worker zygote; a cold subprocess is the fallback and, under `AGM_TEST_NO_ZYGOTE`, the proof that behavior does not depend on inherited state. A scenario can script each forked process by fork path.
- **The test runner** and instance completion fork, so their suites, `agm test`'s included, run through the isolated runner.
- **Test effects** (fakes, blocking, real agents) run one `@test` in-process through `PipelineDriver` on a `TestContext` (`tests/_agl_testing_helpers.py`); "real" agents are fake CLIs and transports, "real" HTTP a scripted or loopback server.
- **Commands** are tested at the CLI boundary; multi-command user workflows live in `tests/test_e2e.py`. The e2e harness runs the checkout's CLI without installation, each invocation in its own process forked from a preloaded launcher that shares its framework with the isolated runner (`tests/_zygote.py`).
- **Domain and primitives** have unit tests using real archives, manifests, git, filesystem, and loopback HTTP; external boundaries (agents, unavailable tools, remote HTTP) are faked.

Tests assert behavior, never exact help, warning, or error text.

## Gates and Invariants

- **Static typing and lint** — strict mypy and ruff, configured in `pyproject.toml`.
- **Package layering** — `tests/test_agl_dependencies.py` asserts the AgL import contract ([agl/index.md](agl/index.md)) and keeps `core`/`util` below both subsystems.
- **Startup imports** — `tests/test_startup_imports.py` keeps costly modules only some runs need (third-party libraries, agent session backends, the AgL test runner) out of a trivial `agm` run.
- **Coverage** — 100% line and branch coverage of `src/` and `packages/stdlib/src/` via `sys.monitoring` (hence Python 3.14). Isolated children are measured and combined; e2e `agm` processes are not. `packages/sysone`'s companion is not measured.
- **Command coverage** — every leaf command must be dispatched by an e2e run, observed by `tests/_command_coverage.py`; help and parser rejections do not count.
- **Documented examples compile** — every `agl` fence under `docs/agl/reference/` and `docs/tutorial/` runs through the static pipeline (`tests/test_agl_doc_snippets.py`).
- **Docs build** — strict `mkdocs build` (`just docs-build`), which also validates cross-links.
- **Grammar conformance** — `tests/test_agl_highlight_conformance.py` compares the portable grammar with the exact lexical tier ([highlighting.md](highlighting.md)).
- **AgL layout style** — `tools/agl_style.py` formats and checks `.agl` sources, doc fences, and embedded snippets in its `SOURCE_DIRS`; of the bundled packages, the standard library and `devel` are covered.
- **Self-validation** — compiler invariant self-checks, the extern return-type check, and completion's error re-raising are gated by `agnette.agl.self_validation`: on for in-process tests, off in e2e subprocesses and production.
- **Hermeticity** — autouse fixtures give each test an empty `HOME`, strip inherited AgM context, pin `AGM_STDLIB` to the repository stdlib, and bound git discovery.
- **Memory cap** — `tests/conftest.py` lets each test, and every process it starts, allocate 512 MiB beyond what its worker holds, so runaway allocation fails that test with `MemoryError`; `justfile` bounds the number of workers.
- **Stack exhaustion** — a test exhausting Python's stack is marked `own_thread`, since CPython under coverage then leaves an exception being handled on the thread; `tests/conftest.py` fails any test that does.
- **No real agents or network** — spawning an agent or sandbox CLI, unscripted HTTP, or a package installer fails the test (`tests/_isolation.py`, `tests/conftest.py`); e2e subprocesses are guarded by `PATH` shims (`tests/test_e2e.py`).
- **Bundled packages** — `just check-packages` runs `agm pkg check` and `agm check` over every package in `packages/`, and `agm test` over those with a `tests/` directory (`packages/devel`, tested in AgL).
- **Dead code** — `tools/vulture_check.py` (`just vulture`); use from tests alone does not count.
- **Vacuous-assertion guard** — `just test-neutral-tmp`, outside `just check`, reruns with neutrally named temp directories.
- **Optional mutation gate** — `tools/mutation_check.py` replays the pinned semantic mutants in `tools/mutations.json`, outside `just check`.

## Test Cost

Per-test cost is measured in CPU seconds (`tests/_durations.py`), which exclude descheduled time; `just test` enforces a per-test ceiling with headroom for machine load, and `just test-budget` ranks tests to recalibrate it. A test is charged the same wherever it runs: launcher children are charged back to it. Fixtures and launchers reuse immutable compilation where roots agree and keep runtime state fresh. Coverage's static analysis is shared with xdist workers and zygotes (`tests/_coverage_metadata.py`), and the controller prefetches report parsing (`tests/_coverage_reports.py`); measured data never is. `just check` runs the static gates concurrently with the suite.

## Highlighting Engines and Editor Modes

Outside `just check`, `just test-kde`, `just test-textmate`, and `just test-sublime` compare CLI-generated definitions with the reference grammar interpreter in real engines (Pandoc/skylighting, TextMate/Oniguruma, bat/syntect); the suite itself runs native pytest probes for each engine whose tool is present. The Emacs mode (`config/emacs/`) has its own suite, `just test-emacs`. Harnesses live in `tools/highlight_{engine,kde,textmate,sublime}*.py` and `config/{kde,textmate}/tests/`.

## Code Entry Points

- `tests/test_agl_*.py` — AgL pass suites; `tests/test_agl_e2e.py`, `test_agl_multifile.py` — acceptance suites over `tests/agl/`.
- `tests/agl/scenario_harness.py`, `isolated_runner.py` — corpus scenario harness and isolated runner.
- `tests/test_e2e.py` — command e2e suite (`run_agm`); `tests/_zygote.py`, `_agm_zygote.py` — shared preforking launcher and its e2e client.
- `tests/conftest.py`, `tests/_isolation.py`, `tests/_*_helpers.py`, `tests/agl/_*_helpers.py` — shared fixtures, in-process guards, and fakes.
- `tests/_command_coverage.py`, `_durations.py`, `_coverage_*.py` — command coverage, CPU cost, coverage support.
- `tests/test_agl_highlight_*.py` — highlighting tiers, Markdown rendering, portable conformance, and target contracts.
- `justfile` — standard gates; optional `test-kde`, `test-textmate`, `test-sublime`, `test-emacs`.
