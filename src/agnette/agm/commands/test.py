"""Implementation of the ``agm test [TARGET...]`` command.

Each selected file gets its own module roots, computed as ``agm check`` computes
them, and one driver that compiles it and runs its tests, each in a process of its
own (:mod:`agnette.agl.testing.runner`). Before a file of a package is compiled,
the requirements its module needs are checked against the packages mounted for it
and the Python environment; an unmet one fails the file like a compile error.

Tests are hermetic: host configuration only locates modules and packages, so
``[warnings]`` does not apply either. The exceptions are the ordinary sandbox
settings files, which confine every test's sandboxed ``exec`` with an empty
``[run]`` configuration, and the host's agent and sandbox configuration, which
applies to the agent calls of a test that allows real agents. Each warning and
error is reported once.

Exit status: 0 if every selected test passed; 1 if one did not, a file did not
compile, a target matched nothing, or nothing was selected; 2 for command-line
errors. ``--list`` follows the same rule without running anything.
"""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import Diagnostic
from agnette.agl.testing.report import ProgressReport, TextReport
from agnette.agl.testing.runner import (
    LoadedFile,
    RunSettings,
    Status,
    compile_tests,
    run_tests,
)
from agnette.agl.testing.selection import TargetError, resolve_targets
from agnette.agm.cli_support.args import TestArgs
from agnette.agm.cli_support.exec_roots import (
    print_warnings,
    try_effective_exec_roots,
)
from agnette.agm.cli_support.real_agents import host_real_agents
from agnette.agm.parser import exit_with_usage_error
from agnette.config.context import ConfigContext, current_config_context
from agnette.config.general import default_run_config
from agnette.packages.activation import load_package_pins, unmet_requirements
from agnette.packages.development import containing_development_package
from agnette.packages.manifest import ManifestError
from agnette.packages.model import is_std_package_name
from agnette.packages.python_deps import (
    module_python_requirements,
    overlay_for,
    python_requirement_failure,
)
from agnette.packages.store import context_layers, project_flag
from agnette.sandbox.prepare import SandboxContext

if TYPE_CHECKING:
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.pipeline import ParsedEntry
    from agnette.agl.warning_policy import WarningPolicy
    from agnette.packages.model import PackageInfo


def run(args: TestArgs, *, warning_policy: "WarningPolicy | None" = None) -> None:
    """Run, or with ``args.list_only`` list, the tests ``args.targets`` select.

    *warning_policy* is that of the invocation's flags (``None``: the catalog defaults).
    """
    context = current_config_context()
    try:
        targets = resolve_targets(
            args.targets,
            cwd=context.cwd,
            package_root=None if args.targets else _package_root(context),
        )
    except TargetError as exc:
        exit_with_usage_error(["test"], f"error: {exc}")
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    sandbox = SandboxContext(
        home=context.home,
        proj_dir=context.proj_dir,
        cwd=context.cwd,
        run_config=default_run_config(),
    )

    real_agents = host_real_agents(context)

    # Each file has its own roots, so their warnings repeat.
    reported: set[str] = set()

    def load(file: Path, parsed: ParsedEntry) -> LoadedFile | Sequence[Diagnostic]:
        exec_roots = try_effective_exec_roots(
            entry_path=file,
            module_paths=args.module_paths,
            cwd=context.cwd,
            home=context.home,
            proj_dir=context.proj_dir,
        )
        if isinstance(exec_roots, str):
            return (Diagnostic(exec_roots),)
        print_warnings(tuple(text for text in exec_roots.warnings if text not in reported))
        reported.update(exec_roots.warnings)
        roots = exec_roots.roots
        if unmet := _unmet_requirements(file, roots, context):
            return unmet
        return LoadedFile(
            PipelineDriver(
                get_sandbox_context=lambda: sandbox,
                resolve_agent_spec=None,
                warning_policy=warning_policy,
                real_agents=real_agents,
            ),
            PipelineDriver.prepare_parsed_entry(
                parsed, roots=roots, default_stdlib=not args.no_stdlib
            ),
        )

    compilation = compile_tests(targets, load, label_timeout=args.timeout)
    selection = compilation.selection
    report = (ProgressReport if args.quiet else TextReport)(sys.stdout, sys.stderr)
    report.compilation(compilation)
    passed = bool(selection.tests) and not compilation.failures and not selection.unmatched
    if args.list_only:
        report.listing(selection.tests)
    else:
        settings = RunSettings(
            jobs=args.jobs or os.cpu_count() or 1,
            timeout=args.timeout,
            fail_fast=args.fail_fast,
            show_output=args.show_output,
        )
        verdicts = run_tests(compilation, settings, report.verdict)
        report.summary(compilation, verdicts)
        passed = passed and all(verdict.status is Status.PASSED for verdict in verdicts)
    if not passed:
        raise SystemExit(1)


def _package_root(context: ConfigContext) -> Path | None:
    """The root of the source package containing the invocation directory, if any."""
    stores = context_layers(home=context.home, proj_dir=context.proj_dir)
    package = containing_development_package(stores, context.cwd)
    return None if package is None else package.root


def _unmet_requirements(file: Path, roots: "RootSet", context: ConfigContext) -> list[Diagnostic]:
    """One diagnostic for each requirement of *file*'s package that *roots* does not meet."""
    owned = roots.owned_tree(file)
    if owned is None:
        return []
    tree, package = owned
    name = package.manifest.name
    mounted = {other.manifest.name: other for other in roots.packages}
    messages = [
        f"package {name!r} {clause}"
        # Installing provides packages, not a newer AgM for ``std``.
        + (
            ""
            if is_std_package_name(dependency)
            else _install_hint(package, dependency, mounted.get(dependency), context)
        )
        for dependency, clause in unmet_requirements(
            package.manifest.required_dependencies(tree.tests), mounted
        )
    ]
    overlay = overlay_for(package)
    for test, specs in module_python_requirements(package, test_module=tree.tests):
        failure = python_requirement_failure(package, specs, test=test, overlay=overlay)
        if failure is not None:
            messages.append(failure)
    return [Diagnostic(message) for message in messages]


def _install_hint(
    package: "PackageInfo",
    dependency: str,
    selected: "PackageInfo | None",
    context: ConfigContext,
) -> str:
    """How to make *package*'s unmet *dependency* available.

    *selected* is the version in effect, if any. The install goes to the store that
    version comes from, and a ``[packages]`` pin holding it must change too.
    """
    flag = project_flag(None if selected is None else selected.store)
    command = f"agm pkg install --editable{flag} {shlex.quote(str(package.root))}"
    hint = f"; run `{command}` to install it"
    pins = load_package_pins(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd)
    if dependency in pins:
        hint += (
            f" and change the [packages] pin of {dependency!r}, "
            f"which selects version {pins[dependency]}"
        )
    return hint
