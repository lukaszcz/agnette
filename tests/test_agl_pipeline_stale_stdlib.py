"""Default stdlib resolution failures become diagnostics, never escaping exceptions.

``PipelineDriver.prepare_program``/``prepare_parsed_entry`` are non-raising:
every load, override, or scope failure becomes a ``PreparedProgram``
diagnostic. A mismatched or unresolvable active store ``std`` package must follow
that same contract rather than escaping from default root resolution.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.pipeline import PipelineDriver
from tests._agl_helpers import discover_program_declarations_from_source
from tests._package_helpers import write_installed_package

_SOURCE = "program def main() -> unit = ()"


@pytest.fixture
def mismatched_store_std(monkeypatch: pytest.MonkeyPatch) -> None:
    """Activate a store ``std`` whose version differs from the running AgM."""
    monkeypatch.delenv("AGM_STDLIB")
    write_installed_package(Path.home(), "std", version="0.0.1")


@pytest.fixture
def malformed_std_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the store's package activation index unreadable."""
    monkeypatch.delenv("AGM_STDLIB")
    index = Path.home() / ".agm" / "packages" / "index.toml"
    index.parent.mkdir(parents=True)
    index.write_text("not valid = [", encoding="utf-8")


@pytest.mark.parametrize("failure", ["mismatched_store_std", "malformed_std_activation"])
def test_stdlib_resolution_failure_is_captured_as_a_diagnostic(
    failure: str, request: pytest.FixtureRequest
) -> None:
    request.getfixturevalue(failure)

    prepared = PipelineDriver.prepare_program(_SOURCE)

    assert prepared.resolved is None
    assert [item.severity for item in prepared.diagnostics] == ["error"]


@pytest.mark.usefixtures("mismatched_store_std")
def test_stdlib_version_mismatch_surfaces_from_discover_programs() -> None:
    prepared = PipelineDriver.prepare_program(_SOURCE)
    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.programs == ()
    assert discovery.diagnostics == prepared.diagnostics
    assert [item.severity for item in discovery.diagnostics] == ["error"]
    assert "0.0.1" in discovery.diagnostics[0].message  # names the installed version


@pytest.mark.usefixtures("mismatched_store_std")
def test_help_program_discovery_degrades_to_empty_on_a_stdlib_mismatch() -> None:
    """The ``--help``/completion path degrades gracefully."""
    assert discover_program_declarations_from_source(_SOURCE) == ()
