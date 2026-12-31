"""REPL module parameters read with their type's own ``Parse``."""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from agnette.agl.ir.static_keys import HostParamKey
from agnette.agl.repl import ReplSession
from agnette.agl.runtime.arguments import OptionSome
from agnette.agl.runtime.types import HostParamInfo
from agnette.agl.semantics.values import ArrayValue, BoolValue, IntValue, TextValue
from agnette.core.origin import HostValue
from tests._agl_helpers import (
    REPO_STDLIB_ROOT,
    agent_value,
    declared_value,
    repl_session_with_root,
)

_TAGS = """\
record Tag
  text: text

instance Parse[Tag]
  def parse(source, origin) = Tag("parsed " ++ source)
"""


def _session(root: Path, seeds: Mapping[str, object], **options: Any) -> ReplSession:
    """A session over *root* whose configuration sets each named parameter of *seeds*."""

    def resolve(
        params: tuple[HostParamInfo, ...], _loaded: tuple[HostParamInfo, ...]
    ) -> Mapping[HostParamKey, HostValue]:
        return {p.key: declared_value(seeds[p.name]) for p in params if p.name in seeds}

    return repl_session_with_root(root, param_seed_resolver=resolve, **options)


def _write(root: Path, **modules: str) -> None:
    for name, source in modules.items():
        (root / f"{name}.agl").write_text(source, encoding="utf-8")


def _value(session: ReplSession, entry: str) -> object:
    result = session.eval_entry(entry)
    assert result.ok, result.diagnostics
    return result.value


def test_a_seed_is_read_by_the_parse_of_an_imported_module(tmp_path: Path) -> None:
    _write(
        tmp_path,
        tags=_TAGS,
        settings="import tags::*\n@param let wanted: Option[Tag] = None\n"
        'def shown() -> text = case wanted of | Some(value) => value.text | None => "none"\n',
    )
    session = _session(tmp_path, {"wanted": OptionSome("w")})

    assert session.eval_entry("for n in [1] do\n  ()").ok
    assert session.eval_entry("import settings").ok

    assert _value(session, "settings::shown()") == TextValue("parsed w")


def test_relinked_parameter_is_read_again_with_new_type(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text(
        "record R\n  x: text\ninstance Parse[R]\n  def parse(source, origin) = R(source)\n"
    )
    _write(
        tmp_path,
        settings='import deps/* as dep\n@param let wanted: dep::R = dep::R("")\n',
    )
    session = _session(tmp_path, {"wanted": "seed"})
    try:
        assert _value(session, "import settings\nsettings::wanted.x") == TextValue("seed")
        old.unlink()
        (deps / "new.agl").write_text(
            'record R\n  x: text\n  y: text = "default"\ninstance Parse[R]\n'
            '  def parse(source, origin) = R(source, "new")\n'
        )
        assert not session.eval_entry("case true of | true => 1").ok
        assert _value(session, "settings::wanted.y") == TextValue("new")
    finally:
        session.close()


@pytest.mark.parametrize("new_seed", [None, 15], ids=["source-default", "new-seed"])
def test_relinked_function_retains_each_generations_parameter_seed(
    tmp_path: Path, new_seed: int | None
) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("def offset() -> int = 0\n")
    _write(
        tmp_path,
        helpers="import deps/* as dep\ndef value(@param n: int = 1) -> int = n + dep::offset()\n",
    )
    seeds: dict[str, object] = {"n": 42}
    session = _session(tmp_path, seeds)
    try:
        assert _value(
            session, "import helpers\ndef previous() -> int = helpers::value()\nprevious()"
        ) == IntValue(42)
        old.unlink()
        (deps / "new.agl").write_text("def offset() -> int = 5\n")
        if new_seed is None:
            seeds.clear()
        else:
            seeds["n"] = new_seed

        expected = IntValue(5 + (1 if new_seed is None else new_seed))
        assert _value(session, "helpers::value()") == expected
        assert _value(session, "previous()") == IntValue(42)
        assert _value(session, "helpers::value()") == expected
    finally:
        session.close()


def test_relinked_binding_forgets_a_seed_the_host_no_longer_gives(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("def offset() -> int = 0\n")
    _write(tmp_path, settings="import deps/* as dep\n@param let limit: int = 1\n")
    seeds: dict[str, object] = {"limit": 42}
    session = _session(tmp_path, seeds)
    try:
        assert _value(session, "import settings\nsettings::limit") == IntValue(42)
        old.unlink()
        (deps / "new.agl").write_text("def offset() -> int = 5\n")
        seeds.clear()

        assert _value(session, "settings::limit") == IntValue(1)
        assert _value(session, "settings::limit") == IntValue(1)
    finally:
        session.close()


def test_reading_uses_retained_function_parameter_seeds(tmp_path: Path) -> None:
    _write(
        tmp_path,
        helpers='def prefix(@param n: int = 1) -> text = "%{n}"\n',
        settings="import helpers\nrecord Tag\n  text: text\n"
        "instance Parse[Tag]\n  def parse(source, origin) = Tag(helpers::prefix() ++ source)\n"
        '@param let wanted: Tag = Tag("")\n',
    )
    session = _session(tmp_path, {"n": 7, "wanted": "x"})
    assert session.eval_entry("import helpers").ok
    assert session.eval_entry("import settings").ok
    assert _value(session, "settings::wanted.text") == TextValue("7x")


def test_reading_follows_a_loop_run_in_the_session(tmp_path: Path) -> None:
    _write(
        tmp_path,
        tags=_TAGS,
        settings='import tags::*\n@param let wanted: Tag = Tag("unset")\n',
    )
    session = _session(tmp_path, {"wanted": "w"})
    assert session.eval_entry("for x in [1, 2] do\n  print x").ok

    assert session.eval_entry("import settings").ok

    assert _value(session, "settings::wanted.text") == TextValue("parsed w")


def test_reading_sees_the_session_and_changes_nothing_in_it(tmp_path: Path) -> None:
    _write(
        tmp_path,
        state="var hits: int = 0\nvar seen: array[text] = []\n",
        tags="import state\n"
        "record Tag\n  text: text\n"
        "instance Parse[Tag]\n"
        "  def parse(source, origin) =\n"
        "    state::hits := state::hits + 1\n"
        "    state::seen.push(source)\n"
        '    Tag("%{source} %{state::hits}")\n',
        settings='import tags::*\n@param let wanted: Tag = Tag("unset")\n',
    )
    session = _session(tmp_path, {"wanted": "w"})
    assert session.eval_entry("import state\nstate::hits := 5").ok

    assert session.eval_entry("import settings").ok

    assert _value(session, "settings::wanted.text") == TextValue("w 6")
    assert _value(session, "state::hits") == IntValue(5)
    assert _value(session, "state::seen") == ArrayValue([])


def test_parameter_readings_do_not_share_working_directory(tmp_path: Path) -> None:
    original = Path.cwd()
    _write(
        tmp_path,
        settings="import std/os\n"
        "record Tag\n  text: text\n"
        "instance Parse[Tag]\n"
        "  def parse(source, origin) =\n"
        '    if source != "" => os::chdir(source) else => ()\n'
        "    Tag(os::cwd())\n"
        '@param let first: Tag = Tag("")\n'
        '@param let second: Tag = Tag("")\n',
    )
    session = _session(tmp_path, {"first": str(tmp_path), "second": ""})

    assert session.eval_entry("import settings").ok
    assert _value(session, "settings::second.text") == TextValue(str(original))
    assert Path.cwd() == original


def test_a_companion_type_is_wired_before_its_seed_is_read(tmp_path: Path) -> None:
    _write(
        tmp_path,
        patterns="@opaque\nrecord Pattern\n  source: text\n"
        "extern def compile(source: text) -> Pattern\n"
        "instance Parse[Pattern]\n  def parse(source, origin) = compile(source)\n"
        "@param let wanted: Option[Pattern] = None\n"
        'def shown() -> text = case wanted of | Some(value) => value.source | None => "none"\n',
    )
    (tmp_path / "patterns.py").write_text(
        "from agl import Pattern\n\ndef compile(source):\n    return Pattern(source=source)\n"
    )
    session = _session(tmp_path, {"wanted": OptionSome("a+")})

    assert _value(session, "import patterns\npatterns::shown()") == TextValue("a+")


@pytest.mark.parametrize(
    ("raised", "reported"),
    [('ValueError("unbalanced")', "unbalanced"), ("KeyboardInterrupt", "interrupted")],
)
def test_a_reading_that_fails_rejects_the_entry(tmp_path: Path, raised: str, reported: str) -> None:
    _write(
        tmp_path,
        patterns="@opaque\nrecord Pattern\n"
        "extern def compile(source: text) -> Pattern\n"
        "instance Parse[Pattern]\n  def parse(source, origin) = compile(source)\n"
        "@param let wanted: Option[Pattern] = None\n",
    )
    (tmp_path / "patterns.py").write_text(f"def compile(source):\n    raise {raised}\n")
    session = _session(tmp_path, {"wanted": OptionSome("(")})

    result = session.eval_entry("import patterns")

    assert not result.ok
    assert reported in " ".join(diagnostic.message for diagnostic in result.diagnostics)
    assert _value(session, "1 + 1") == IntValue(2)


def test_an_undispatchable_agent_setting_rejects_the_entry(tmp_path: Path) -> None:
    _write(tmp_path, settings=_TAGS + '@param let wanted: Tag = Tag("unset")\n')
    session = _session(
        tmp_path,
        {"wanted": "w"},
        engine_base={"agent": agent_value("AgentCommand", command="'")},
    )

    result = session.eval_entry("import settings")

    assert not result.ok
    assert "agent" in " ".join(diagnostic.message for diagnostic in result.diagnostics)


@pytest.mark.parametrize("alias", ["", "state::held[0]"])
def test_reading_cannot_change_the_process_environment(tmp_path: Path, alias: str) -> None:
    seen = 'env::getenv("SEEN")' if not alias else 'state::held[0].get("SEEN")'
    _write(
        tmp_path,
        state="import std/env\nvar held: array[env::Environ] = []\n",
        tags="import std/env\nimport state\n"
        "record Tag\n  text: text\n"
        "instance Parse[Tag]\n"
        "  def parse(source, origin) =\n"
        '    env::setenv("SEEN", source)\n'
        f"    Tag({seen})\n",
        settings='import tags::*\n@param let wanted: Tag = Tag("unset")\n',
    )
    session = _session(tmp_path, {"wanted": "w"})
    assert session.eval_entry("import std/env\nimport state\nstate::held.push(env::environ)").ok

    assert session.eval_entry("import settings").ok

    # The reading sees its own writes, through every name of the environment.
    assert _value(session, "settings::wanted.text") == TextValue("w")
    assert _value(session, 'env::hasenv("SEEN")') == BoolValue(False)
    assert _value(session, 'state::held[0].contains("SEEN")') == BoolValue(False)


def test_a_rejected_declared_setting_default_rejects_the_entry(tmp_path: Path) -> None:
    stdlib = tmp_path / "stdlib"
    shutil.copytree(REPO_STDLIB_ROOT, stdlib)
    config = stdlib / "src" / "config.agl"
    declared = "builtin var timeout: Option[duration] = None"
    assert declared in config.read_text()
    config.write_text(config.read_text().replace(declared, declared.replace("None", "Some(-1)")))
    root = tmp_path / "root"
    root.mkdir()
    _write(root, settings=_TAGS + '@param let wanted: Tag = Tag("unset")\n')

    def resolve(
        params: tuple[HostParamInfo, ...], _loaded: tuple[HostParamInfo, ...]
    ) -> Mapping[HostParamKey, HostValue]:
        return {p.key: declared_value("w") for p in params if p.name == "wanted"}

    session = ReplSession(param_seed_resolver=resolve, cwd=root, stdlib_root=stdlib)

    result = session.eval_entry("import settings\nimport std/config")

    assert not result.ok
    assert result.error is not None
    assert not session.eval_entry("settings::wanted").ok
