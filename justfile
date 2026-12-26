set shell := ["bash", "-euo", "pipefail", "-c"]

default_prefix := env_var_or_default("HOME", "") + "/.local"
prefix := default_prefix

# Display the available recipes when no recipe is specified
[private]
default:
    @just --list

# Refresh the locked project and dev dependencies, repairing moved-venv launchers
setup:
    uv sync --locked --python 3.14 --group dev --reinstall
    just setup-textmate-optional

# Install the native TextMate tests' pinned npm dependencies when npm is available
[private]
setup-textmate-optional:
    if command -v npm >/dev/null 2>&1; then \
        npm ci --prefix config/textmate/tests; \
    else \
        echo "npm not found; skipping the native TextMate test dependencies"; \
    fi

# Build the Markdown documentation into site/
docs-build:
    NO_MKDOCS_2_WARNING=1 uv run --locked --group docs mkdocs build --strict

# Serve the documentation with live reload on all interfaces
docs-serve *args:
    NO_MKDOCS_2_WARNING=1 uv run --locked --group docs mkdocs serve --strict --dev-addr 0.0.0.0:8000 {{args}}

check_coverage := "100"

# Measure coverage through sys.monitoring rather than the C trace function.
# It is the difference between a suite that costs its own runtime again and one
# where measurement is nearly free. The trade is that it does not observe the
# arc into a `with` body; `[tool.coverage.report] partial_also` in pyproject.toml
# records those lines as one-sided so the gate stays at a real 100%.
coverage_core := "sysmon"

# Ceiling on any one test's CPU cost, in the configuration below. With every core
# busy the same test costs up to about twice the CPU seconds it costs on a quiet
# machine, so keep the ceiling at least twice the quiet cost of the most expensive
# test: it then fails a real regression without tripping on a busy machine.
# Run `just test-budget` to see the ranking this number is calibrated against.
check_cpu_budget := "10"

# Delete the coverage data files a run leaves behind in the working tree
[private]
clean-coverage:
    @find . -maxdepth 1 -type f -name '.coverage*' -delete

# Each worker holds the whole collected suite and a compiled standard library, 0.8 GB at
# first and up to 1.8 GB at the end, so their number is bounded: a run peaks near 18 GB.
test_workers := "-n auto --maxprocesses 12 --dist worksteal"

# Run the test suite
test:
    trap 'just clean-coverage' EXIT; \
    COVERAGE_CORE={{coverage_core}} AGM_TEST_MAX_CPU_SECONDS={{check_cpu_budget}} \
    uv run python -m pytest tests/ -q {{test_workers}} --cov=agnette --cov=packages/stdlib/src --cov-branch --cov-fail-under={{check_coverage}} --cov-report=term:skip-covered

test_cpu_budget := ""
test_report_top := "25"

# Cost is CPU seconds — this process plus the subprocesses it reaped — not wall
# clock, so it excludes time spent descheduled and is safe to enforce with
# headroom: a busy machine still raises it, up to about twofold. Coverage
# measurement shifts it too, so a budget is only meaningful against this recipe's
# configuration; see tests/_durations.py.
#
# Report the most expensive tests, or fail any that overrun a CPU budget
test-budget:
    trap 'just clean-coverage' EXIT; \
    COVERAGE_CORE={{coverage_core}} AGM_TEST_REPORT_TOP={{test_report_top}} AGM_TEST_MAX_CPU_SECONDS={{test_cpu_budget}} \
    uv run python -m pytest tests/ -q {{test_workers}} --cov=agnette --cov=packages/stdlib/src --cov-branch --cov-fail-under=0 --cov-report=

# Re-run the suite with neutrally named temp directories, so any assertion that
# passes only because pytest names tmp_path after the test itself fails
test-neutral-tmp *args:
    AGM_TEST_NEUTRAL_TMP_PATH=1 uv run python -m pytest tests/ -q {{test_workers}} --no-cov {{args}}

# Lint and check formatting with ruff, and AgL layout style
lint:
    uv run ruff check src/ tests/ packages/stdlib/ tools/
    uv run ruff format --check src/ tests/ packages/stdlib/ tools/
    just agl-style

# Check the layout style of every AgL source, doc snippet, and test snippet
agl-style:
    uv run python tools/agl_style.py --check

# Rewrite every AgL source, doc snippet, and test snippet in the layout style
agl-style-fix:
    uv run python tools/agl_style.py --fix

# Check for dead code in the application package, stdlib companions, and tools
vulture:
    uv run python tools/vulture_check.py

# Files per `agm check` process: more share one start-up, fewer balance better
check_packages_batch := "4"

# An empty AgM home makes the packages resolve the checkout's standard library
# rather than one installed in the user's store.
#
# Check every bundled package and run its AgL tests, in parallel
check-packages:
    @agm_home=$(mktemp -d); \
    trap 'rm -rf "$agm_home"' EXIT; \
    { \
        for manifest in packages/*/package.toml; do echo "pkg check ${manifest%/package.toml}"; done; \
        find packages -name '*.agl' | sort | xargs -n {{check_packages_batch}} echo check; \
        for tests in packages/*/tests; do echo "test --quiet ${tests%/tests}"; done; \
    } | env -u AGM_STDLIB AGM_HOME="$agm_home" xargs -L 1 -P {{num_cpus()}} uv run agm

# Install the AgL Emacs mode into the user's Emacs (requires emacs)
setup-emacs *args:
    uv run python tools/install_emacs_mode.py {{args}}

# Install the Emacs mode when emacs is available, else skip with a notice
[private]
setup-emacs-optional *args:
    if command -v emacs >/dev/null 2>&1; then \
        just setup-emacs {{args}}; \
    else \
        echo "emacs not found; skipping the AgL Emacs mode install"; \
    fi

# Run the Emacs mode's ERT suite (requires emacs)
test-emacs:
    uv run agm dev highlight emacs --output build/emacs/agl-inventory.el
    emacs --batch -L build/emacs -L config/emacs -l ert \
        $(for f in config/emacs/tests/*.el; do printf ' -l %s' "$f"; done) \
        -f ert-run-tests-batch-and-exit

# Compare generated KDE highlighting with the reference grammar (optional Pandoc 3.x)
test-kde:
    @if command -v pandoc >/dev/null 2>&1; then \
        uv run agm dev highlight kde --output build/kde/agl.xml; \
        PYTHONPATH="{{justfile_directory()}}${PYTHONPATH:+:$PYTHONPATH}" \
            uv run python config/kde/tests/test_engine.py; \
        uv run python -m tools.highlight_kde build/kde/agl.xml; \
    else \
        echo "pandoc not found; skipping the optional KDE engine suite (requires Pandoc 3.x)"; \
    fi

# Compare the generated TextMate grammar with the reference in the native engine
# Pinned npm dependencies are installed only by this optional recipe.
test-textmate:
    @if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then \
        echo "node or npm not found; skipping the native TextMate suite"; \
    else \
        just setup-textmate-optional; \
        uv run agm dev highlight textmate --output build/highlighting/AgL.tmLanguage.json; \
        uv run python tools/highlight_textmate.py build/highlighting/AgL.tmLanguage.json; \
    fi

# Compare generated Sublime syntax with the reference grammar through bat (optional)
test-sublime:
    @if ! command -v bat >/dev/null 2>&1 && ! command -v batcat >/dev/null 2>&1; then \
        echo "bat not found; skipping the native Sublime suite"; \
    else \
        uv run agm dev highlight sublime --output build/highlighting/agl.sublime-syntax; \
        uv run python tools/highlight_sublime.py build/highlighting/agl.sublime-syntax; \
    fi

# Type-check with mypy
typecheck:
    uv run mypy src/agnette/ tools/

# Run the strict docs build, type-checking, linting, dead-code and package checks, and tests
#
# The static checks read the tree while the suite runs it, so they are
# independent and run alongside it: on a green tree their cost disappears behind
# the suite's runtime entirely. The first failure ends the run -- whichever side
# it comes from, the other is killed rather than left to finish work whose
# verdict no longer matters. Both sides stay in this shell's process group, so
# the suite keeps the terminal it draws its progress on and Ctrl-C still reaches
# it; ending a side therefore walks its process tree, since there is no group of
# its own to signal.
check:
    @static_log=$(mktemp); \
    trap 'rm -f "$static_log"' EXIT; \
    kill_tree() { local kid; for kid in $(pgrep -P "$1" 2>/dev/null); do kill_tree "$kid"; done; kill "$1" 2>/dev/null || true; }; \
    ( just docs-build && just typecheck && just lint && just vulture && just check-packages ) > "$static_log" 2>&1 & \
    static=$!; \
    just test & \
    tests=$!; \
    first=0; \
    first_status=0; \
    wait -n -p first "$static" "$tests" || first_status=$?; \
    other=$(( first == static ? tests : static )); \
    if (( first_status )); then \
        kill_tree "$other"; \
        wait "$other" 2>/dev/null || true; \
        just clean-coverage; \
        printf '\n'; \
        cat "$static_log"; \
        if (( other == static )); then echo "static checks interrupted by the failure above"; fi; \
        exit "$first_status"; \
    fi; \
    other_status=0; \
    wait "$other" || other_status=$?; \
    cat "$static_log"; \
    exit "$other_status"

# Install Agnette's AgM CLI with the project's locked runtime dependencies
install-agm *args:
    @constraints_file="$(mktemp)"; \
    trap 'rm -f "$constraints_file"' EXIT; \
    uv export --locked --no-dev --no-emit-project --no-hashes --format requirements.txt > "$constraints_file"; \
    install_prefix="$(just install-prefix {{args}})"; \
    if [[ -n "$install_prefix" ]]; then export UV_TOOL_BIN_DIR="$install_prefix/bin"; fi; \
    uv tool install --python 3.14 --reinstall --force --constraints "$constraints_file" "{{justfile_directory()}}"

# Print the install prefix: the first non-option argument, if any
[private]
install-prefix *args:
    @for arg in {{args}}; do \
        if [[ "$arg" != -* ]]; then echo "$arg"; break; fi; \
    done

# Install Agnette, its user config, editor modes, and repository packages, then sync
# the active packages' Python requirements into the freshly installed environment
install *args:
    just install-agm {{args}}
    uv run python tools/install_agm_config.py {{args}}
    uv run python tools/install_highlighting.py {{args}}
    just setup-emacs-optional {{args}}
    install_prefix="$(just install-prefix {{args}})"; \
    if [[ -n "$install_prefix" ]]; then \
        agm="$install_prefix/bin/agm"; \
        export AGM_HOME="$install_prefix/.agm"; \
    else \
        agm="$(uv tool dir --bin)/agm"; \
    fi; \
    packages_dir="{{justfile_directory()}}/packages"; \
    for package in "$packages_dir"/*; do \
        [[ "$package" == "$packages_dir/stdlib" ]] && continue; \
        [[ -f "$package/package.toml" ]] || continue; \
        "$agm" pkg install --reinstall "$package"; \
    done; \
    "$agm" pkg sync
