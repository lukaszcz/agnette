"""Repeated program executions observe current source and isolated host state."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

import pytest

from agnette.agl import artifact_cache, artifact_storage
from agnette.agl.modules.ids import ModuleId
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.program_host import RunResult
from agnette.agl.scope.program import resolve_program
from agnette.agl.semantics.values import IntValue
from agnette.agl.typecheck.program import check_program
from tests._agl_helpers import agl_roots, run_inline_code
from tests.agl.ir_harness import make_inline_graph_from_files, write_module_file


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("print([1, 2, 3].map(fn(n: int) -> int => n * 2)[2])", "6\n"),
        ("print(case 1 of | 1 => 2 | _ => 3)", "2\n"),
        ("var counter = 0\ncounter := counter + 1\nprint(counter)", "1\n"),
    ],
    ids=["library-method", "match", "fresh-mutable-state"],
)
def test_repeated_executions_produce_the_expected_output(
    source: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    for _ in range(2):
        result = run_inline_code(runtime, source)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [("def helper() -> int = 7\n", "7\n"), ('def helper() -> text = "new"\n', "new\n")],
    ids=["same-size-edit", "changed-return-type"],
)
def test_edited_imports_change_the_next_execution(
    tmp_path: Path, replacement: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "helper.agl"
    path.write_text("def helper() -> int = 1\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import helper::*\nprint(helper())\n"
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "1\n"

    path.write_text(replacement)
    result = run_inline_code(runtime, source, roots=roots)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == expected


def test_imported_exec_inference_follows_the_current_builtin_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "lib.agl").write_text('def greet() = shell("printf hello")\n')
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    roots = agl_roots(tmp_path)
    override = (
        "scope Custom\n"
        "  builtin record ShellResult\n"
        "    stdout: text\n"
        "    exit-code: int\n"
        "    stderr: text\n"
        "end Custom\n"
    )
    # Both transitions: an override after a plain entry, and a plain entry after an override.
    for declarations in ("", override, ""):
        source = f"import lib::*\n{declarations}print(greet().stdout)\n"
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "hello\n"


def test_a_witness_of_a_cached_module_is_spelled_as_when_it_was_first_resolved(
    tmp_path: Path,
) -> None:
    """A cached module's rejected ``case`` is spelled at its own region, from memory or disk."""
    (tmp_path / "other.agl").write_text("enum Color\n  | Red\n  | Blue\n")
    library = tmp_path / "lib.agl"
    header = "import other\nscope S\n  use other::Color\n"
    arms = "  def f(v: Color) -> int = case v of | Red => 0@@\nend S\n"
    library.write_text(header + arms.replace("@@", ""))
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def reports() -> list[tuple[str, int | None]]:
        result = run_inline_code(
            runtime, "import lib\n()", roots=agl_roots(tmp_path), default_stdlib=False
        )
        return [(found.message, found.line) for found in result.diagnostics]

    cold, memory = reports(), reports()
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    disk = reports()

    [(message, line)] = cold
    assert "Blue" in message and "other::" not in message
    assert line == 4
    assert memory == disk == cold
    library.write_text(header + arms.replace("@@", " | Blue => 1"))
    assert reports() == []


def test_editing_an_unannotated_exported_binding_type_invalidates_the_warm_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source edit that changes an unannotated exported binding's inferred
    type invalidates the warm cache: the importer never sees a stale type."""
    path = tmp_path / "store.agl"
    path.write_text("let value = 1\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\nprint(value)\n"
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "1\n"

    path.write_text('let value = "changed"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "changed\n"


def test_warm_cached_importer_reflects_a_changed_unannotated_transitive_binding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cached library importer's own source never changes, but its
    transitive dependency's unannotated binding does: the importer is
    rechecked (not served stale from cache) and observes the new type/value."""
    store_path = tmp_path / "store.agl"
    mid_path = tmp_path / "mid.agl"
    mid_path.write_text("import store\ndef get() = store::value\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import mid::*\nprint(get())\n"

    store_path.write_text("let value = 1\n")
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "1\n"

    store_path.write_text('let value = "changed"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "changed\n"


def test_editing_a_folded_constant_invalidates_the_warm_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A constant a module folds into another of its bindings is part of that
    module's own source, so editing it re-lowers the module rather than
    serving the previously folded text."""
    path = tmp_path / "store.agl"
    path.write_text('let part = "one"\nlet whole = "[%{part}]"\n')
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\nprint(whole)\n"
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "[one]\n"

    path.write_text('let part = "two"\nlet whole = "[%{part}]"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "[two]\n"


def test_invalid_import_edit_is_rejected_and_can_be_repaired(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "helper.agl"
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import helper::*\nprint(helper())\n"
    path.write_text("def helper() -> int = 1\n")
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "1\n"

    path.write_text('def helper() -> int = "bad"\n')
    failed = run_inline_code(runtime, source, roots=roots)
    assert not failed.ok
    assert failed.diagnostics
    assert capsys.readouterr().out == ""

    path.write_text("def helper() -> int = 9\n")
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "9\n"


def test_same_named_imports_are_isolated_between_roots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    for name, value in (("first", 1), ("second", 7), ("first", 1)):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        (root / "helper.agl").write_text(f"def helper() -> int = {value}\n")
        result = run_inline_code(
            runtime, "import helper::*\nprint(helper())\n", roots=agl_roots(root)
        )
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == f"{value}\n"


def test_a_params_flip_invalidates_a_warm_checked_module_cache(tmp_path: Path) -> None:
    """A cross-module ``@config`` target's ``@param``-ness is rechecked, not cached stale."""
    helper = tmp_path / "helper.agl"
    source = "import helper\n\n@config(helper::value = 2)\nprogram def main() -> unit = ()\n"
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    accepted = []
    for declaration in ("@param let", "let", "@param let"):
        helper.write_text(f"{declaration} value: int = 1\n")
        result = runtime.run(source, roots=agl_roots(tmp_path), entry_path=tmp_path / "main.agl")
        accepted.append(not result.diagnostics)

    assert accepted == [True, False, True]


def test_the_size_of_a_cached_library_does_not_grow_with_its_imports(tmp_path: Path) -> None:
    """Its files hold what it declares, not every declaration it can see."""
    names = "text array dict math option pair either result time random json toml".split()
    imports = {"one": names[:1], "twelve": names}
    for name, modules in imports.items():
        (tmp_path / f"{name}.agl").write_text(
            "".join(f"import std/{module}\n" for module in modules) + 'def greet() -> text = "hi"\n'
        )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def added(source: str) -> dict[str, int]:
        """Run *source*; return the size of each kind of file it adds to the session's cache."""
        cache = Path(os.environ["XDG_CACHE_HOME"])
        before = {path for path in cache.rglob("*") if path.is_file()}
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        artifact_storage.finish_prune()
        sizes: Counter[str] = Counter()
        for path in cache.rglob("*"):
            if path.is_file() and path not in before:
                sizes[path.suffix] += path.stat().st_size
        return sizes

    # The standard library's own files are not counted below.
    added("".join(f"import std/{name}\n" for name in names) + "()")
    one, twelve = (added(f"import {name}\nprint({name}::greet())") for name in imports)

    assert 0 < sum(twelve.values()) < 4 * sum(one.values())
    # A copy of the declarations in sight would not fit, even those of the prelude alone.
    assert 0 < one[".checked"] < 32 * 1024
    assert 0 < twelve[".checked"] < 32 * 1024


_SHARED_LIBRARY_SRC = (
    "record Box\n"
    "  value: int\n"
    "def Box::doubled(self) = self.value * 2\n"
    "def increment(x: int) = x + 1\n"
    "record Duo[A, B]\n"
    "  first: A\n"
    "  second: B\n"
    "type Count = int\n"
    "enum Shape\n"
    "  | Circle(radius: int)\n"
    "  | Square(side: int)\n"
    "exception Failure\n"
    "  code: int\n"
    "let limit = 10\n"
    "trait Sized[A]\n"
    "  def size(x: A) -> int\n"
)
_SHARED_ENTRY_SRC = (
    "import util::*\n"
    "import shapes::*\n"
    "record Local\n"
    "  box: Box\n"
    "  pair: Duo[Count, Shape]\n"
    "def Local::sum(self) = twice(self.box) + increment(limit) + self.pair.first\n"
    "def Box::tripled(self) = self.value * 3\n"
    "let local = Local(box = Box(value = 1), pair = Duo(first = 2, second = Circle(radius = 1)))\n"
    "local.sum() + Box(value = 2).tripled()\n"
)


@pytest.fixture
def shared_libraries(tmp_path: Path) -> Path:
    write_module_file(tmp_path, "shapes", _SHARED_LIBRARY_SRC)
    write_module_file(tmp_path, "util", "import shapes::*\ndef twice(b: Box) = b.doubled() * 2\n")
    return tmp_path


def test_programs_importing_the_same_libraries_each_get_their_own_result(
    shared_libraries: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    *declarations, value = _SHARED_ENTRY_SRC.splitlines()
    program = "\n".join((*declarations, f"print({value}@@)"))
    entries = [program.replace("@@", addend) for addend in ("", " + 1", " + 2")]

    for entry in (*entries, "import shapes::*\nprint(limit)", entries[0]):
        result = run_inline_code(runtime, entry, roots=agl_roots(shared_libraries))
        assert result.ok, result.diagnostics

    assert capsys.readouterr().out == "23\n24\n25\n10\n23\n"


def test_an_entry_over_compiled_libraries_fails_as_in_a_cold_compile(
    shared_libraries: Path,
) -> None:
    entries = {
        "unknown-value": "import shapes::*\nmissing()",
        "unknown-import-item": "import shapes::nothing\n()",
        "unknown-member": "import shapes::*\nShape::Triangle(side = 1)",
        "unimported-value": "import util::*\nincrement(1)",
        "field-collision": "import shapes::*\ndef Box::value(self) = 1\n()",
        "inherited-field-collision": (
            "import shapes::*\n"
            "exception Sub extends Failure\n"
            "  detail: text\n"
            "def Sub::code(self) = 1\n"
            "()"
        ),
        "uninhabited": "import shapes::*\nrecord Loop\n  next: Loop\n()",
        "unknown-type": "import shapes::*\nrecord Bad\n  thing: Missing\n()",
        "body": "import shapes::*\ndef bad() -> Count = true\n()",
    }
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def run(entry: str) -> RunResult:
        roots = agl_roots(shared_libraries)
        return run_inline_code(runtime, entry, roots=roots, default_stdlib=False)

    cold = {}
    for index, (name, entry) in enumerate(entries.items()):
        # An edited library is compiled anew.
        write_module_file(shared_libraries, "shapes", f"{_SHARED_LIBRARY_SRC}# {index}\n")
        cold[name] = list(run(entry).diagnostics)
    for _ in range(2):  # check the libraries, then share their preparation
        assert run("import util::*\nimport shapes::*\nlet found = limit").ok

    assert all(cold.values())
    assert {name: list(run(entry).diagnostics) for name, entry in entries.items()} == cold


def test_a_long_lived_process_keeps_many_libraries_apart(tmp_path: Path) -> None:
    """More libraries of one name, and more libraries in all, than a process keeps compiled."""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    count = 70
    for index in range(count):
        write_module_file(tmp_path / str(index), "helper", f"def helper() -> int = {index}\n")

    def run(index: int) -> None:
        roots = agl_roots(tmp_path / str(index))
        source = "import helper::*\nlet found = helper()\n"
        result = run_inline_code(runtime, source, roots=roots, default_stdlib=False)
        assert result.ok, result.diagnostics
        assert result.bindings["found"] == IntValue(index)

    for index in (*range(count), 0, count - 1):
        run(index)


def test_a_persisted_entry_lacking_a_module_is_a_miss_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modules importing each other share an entry, which may hold only some of them."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    modules = {
        "entry": "import ping::*\nstart(1)\n",
        "ping": "import pong\ndef start(n: int) -> int = n\n",
        "pong": "import ping\ndef next(n: int) -> int = ping::start(n)\n",
    }
    graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
    checked = check_program(resolve_program(graph))
    retainable = artifact_cache.retained_module_sources(graph)
    ping = ModuleId.from_path("ping")
    assert len(retainable) == 2
    artifact_cache.clear_retained_artifacts()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "other-cache"))

    artifact_cache.retain_checked_modules(retainable, {ping: checked.modules[ping]})
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    assert artifact_cache.retained_checked_modules(retainable).keys() == {ping}


_UNRELATED_INSTANCE_CASES = {
    # Another enum of the record, with its own instance.
    "owning-enum": {
        "base": (
            "trait Tr[A]\n  def m(self) -> text\n"
            "record R\n  v: int\n"
            "enum E\n  | ::R\n  | Other\n"
            'instance Tr[E]\n  def m(self) = "E"\n'
        ),
        "user": "import base::*\ndef run() -> text = R(v = 1).m()\n",
        "extra": (
            'import base::*\nenum F\n  | base::R\n  | Extra\ninstance Tr[F]\n  def m(self) = "F"\n'
        ),
    },
    # Another trait's instance for the receiver's type, naming a type of its own.
    "other-trait": {
        "base": (
            "trait Conv[A, B]\n  def conv(self) -> text\n"
            "trait Plain[A]\n  def conv(self) -> text\n"
            'instance Plain[int]\n  def conv(self) = "E"\n'
        ),
        "user": "import base::*\ndef run() -> text = 5.conv()\n",
        "extra": (
            'import base::*\nrecord T\n  v: int\ninstance Conv[int, T]\n  def conv(self) = "F"\n'
        ),
    },
}


@pytest.mark.parametrize(
    "modules", _UNRELATED_INSTANCE_CASES.values(), ids=_UNRELATED_INSTANCE_CASES
)
def test_an_unrelated_modules_instances_select_no_method_cold_or_warm(
    tmp_path: Path, modules: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    user = "import user\nprint(user::run())\n"
    both = "import user\nimport extra\nprint(user::run())\n"
    for name, entries in {"cold": [both], "warm": [user, both]}.items():
        for module, source in modules.items():
            write_module_file(tmp_path / name, module, source)
        for entry in entries:
            result = run_inline_code(runtime, entry, roots=agl_roots(tmp_path / name))
            assert result.ok, result.diagnostics
            assert capsys.readouterr().out == "E\n"


_AMBIGUOUS_METHOD_CASES = {
    "two-traits": {
        "base": "record R\n  v: int\n",
        "first": (
            "import base::*\ntrait First[A]\n  def m(self) -> text\n"
            'instance First[R]\n  def m(self) = "a"\n'
        ),
        "second": (
            "import base::*\ntrait Second[A]\n  def m(self) -> text\n"
            'instance Second[R]\n  def m(self) = "b"\n'
        ),
    },
    "two-owning-enums": {
        "base": "record R\n  v: int\ntrait Tr[A]\n  def m(self) -> text\n",
        "first": (
            'import base::*\nenum E\n  | base::R\n  | Other\ninstance Tr[E]\n  def m(self) = "a"\n'
        ),
        "second": (
            'import base::*\nenum F\n  | base::R\n  | Extra\ninstance Tr[F]\n  def m(self) = "b"\n'
        ),
    },
}


@pytest.mark.parametrize("modules", _AMBIGUOUS_METHOD_CASES.values(), ids=_AMBIGUOUS_METHOD_CASES)
def test_an_ambiguous_method_reads_the_same_cold_or_warm(
    tmp_path: Path, modules: dict[str, str]
) -> None:
    user = "import base::*\nimport first::*\nimport second::*\ndef run() -> text = R(v = 1).m()\n"
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def rejection(root: Path, *compiled_before: str) -> list[str]:
        for name, source in {**modules, "user": user}.items():
            write_module_file(root, name, source)
        for name in compiled_before:
            assert run_inline_code(runtime, f"import {name}\n()", roots=agl_roots(root)).ok
        result = run_inline_code(runtime, "import user\n()", roots=agl_roots(root))
        assert not result.ok
        return [diagnostic.message for diagnostic in result.diagnostics]

    assert rejection(tmp_path / "warm", "second") == rejection(tmp_path / "cold")


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_overlap_between_modules_names_both_cold_or_warm(tmp_path: Path, warm: bool) -> None:
    write_module_file(tmp_path, "convs", "trait Conv[A, B]\n  def conv(x: A, y: B) -> text\n")
    write_module_file(
        tmp_path,
        "sources",
        'import convs::*\nrecord X\ninstance[B] Conv[X, B]\n  def conv(x, y) = "from X"\n',
    )
    write_module_file(
        tmp_path,
        "targets",
        'import convs::*\nrecord Y\n\n\ninstance[A] Conv[A, Y]\n  def conv(x, y) = "to Y"\n',
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    if warm:
        for module in ("sources", "targets"):
            assert run_inline_code(runtime, f"import {module}\n()", roots=roots).ok

    result = run_inline_code(runtime, "import sources\nimport targets\n()", roots=roots)

    [diagnostic] = result.diagnostics
    [related] = diagnostic.related
    assert diagnostic.source_label is not None and diagnostic.source_label.endswith("targets.agl")
    assert diagnostic.line == 5
    assert related.source_label is not None and related.source_label.endswith("sources.agl")
    assert related.line == 3
