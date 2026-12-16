from __future__ import annotations

import unittest.mock
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.modules.roots import RootSet
from agnette.agl.runtime.request import AgentResponse
from agnette.agl.scope.program import resolve_program
from agnette.agl.scope.symbols import (
    BUILTIN_CALL_NAMES,
    BUILTIN_TYPE_STATICS,
    NON_RESERVED_BUILTIN_CALL_NAMES,
    AglScopeError,
)
from agnette.agl.semantics.type_table import create_seeded_type_table
from agnette.agl.semantics.types import (
    BUILTIN_EXCEPTIONS,
    BUILTIN_PRELUDE_TYPES,
    COMPATIBILITY_PRELUDE_TYPE_NAMES,
    OPTION_TEXT_TYPE,
    BoolType,
    EnumType,
    IntType,
    RecordType,
    TextType,
    Type,
    TypeVarType,
)
from agnette.agl.semantics.values import BoolValue, IntValue
from agnette.agl.typecheck.checker import (
    _builtin_function_signature,
    _builtin_function_signature_alternates,
    _signature_matches,
)
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, ParamSpec
from agnette.agl.typecheck.program import check_program
from agnette.agl.zones import ParamZone
from tests._agl_helpers import agl_roots, run_inline_code
from tests._process_helpers import FakeShell
from tests.agl.ir_harness import completed_bindings, run_inline_ir
from tests.agl.module_graph import load_graph, resolve_and_check_inline_entry, resolve_inline_entry

_ROOTS = agl_roots()
_STD_DIR = Path(__file__).resolve().parents[1] / "packages" / "stdlib" / "src"
_STD_OPTION = Path(__file__).resolve().parents[1] / "packages" / "stdlib" / "src" / "option.agl"
_STD_OPTIONAL = Path(__file__).resolve().parents[1] / "packages" / "stdlib" / "src" / "optional.agl"


def _check(source: str, *, default_stdlib: bool = True) -> None:
    resolve_and_check_inline_entry(source, default_stdlib=default_stdlib)


def test_core_stdlib_is_bare_by_default() -> None:
    _check("let x: Option[int] = Some(value = 1)\nprint(x)\n")


def test_no_stdlib_disables_default_open_import() -> None:
    with pytest.raises(AglScopeError, match=r"\bSome\b"):
        resolve_inline_entry("let x = Some(value = 1)\nx\n", default_stdlib=False)


def test_no_stdlib_reports_bare_print_as_undefined() -> None:
    """A bare built-in call has no reachable declaration once the standard
    library is switched off — it is an ordinary undefined-name error, not a
    silently-accepted host dispatch."""
    with pytest.raises(AglScopeError, match=r"\bprint\b"):
        resolve_inline_entry('print("hi")\n', default_stdlib=False)


def test_no_stdlib_still_allows_explicit_std_prelude_import() -> None:
    _check(
        "import std/prelude::*\nlet x: Option[int] = Some(value = 1)\nx\n",
        default_stdlib=False,
    )


def test_std_os_module_resolves_without_the_default_standard_library() -> None:
    """Every name `std/os` uses (e.g. `Option`) must be its own explicit import."""
    _check("import std/os\n()\n", default_stdlib=False)


def test_unknown_builtin_function_is_rejected() -> None:
    with pytest.raises(AglTypeError, match=r"\bmystery\b"):
        _check("builtin def mystery() -> unit\n()\n")


def test_builtin_function_signature_must_match() -> None:
    with pytest.raises(AglTypeError, match=r"\bprint\b"):
        _check("builtin def print(@arg-pos value: text) -> text\n()\n")


def test_stdlib_ask_signature_is_context_inferred_with_optional_arguments() -> None:
    graph = load_graph(
        "program def main() = ()\n", entry_path=None, roots=_ROOTS, default_stdlib=True
    )
    resolved = resolve_program(graph)
    checked = check_program(resolved)
    std_agent = checked.modules[ModuleId.from_path("std/agent")]

    ask_sig = std_agent.function_signatures["ask"]

    assert ask_sig.type_params == ("T",)
    assert ask_sig.result == TypeVarType("T")
    params = ask_sig.params
    assert params[0].name == "prompt" and params[0].type == TextType() and not params[0].has_default
    agent_param = params[1]
    assert agent_param.name == "agent" and agent_param.has_default
    assert isinstance(agent_param.type, EnumType) and agent_param.type.name == "Agent"
    assert params[2].name == "format" and params[2].type == TextType() and params[2].has_default
    assert (
        params[3].name == "strict-json" and params[3].type == BoolType() and params[3].has_default
    )
    retries_param = params[4]
    assert retries_param.name == "parse-error-retries"
    assert retries_param.type == IntType()
    assert retries_param.has_default is True


def test_canonical_builtin_signatures_name_the_shared_prelude_handles() -> None:
    """Every nominal in a canonical builtin contract is the shared prelude
    handle for that name, so it carries the same owning module and declaration
    identity the rest of the pipeline resolves that name to."""
    ask = _builtin_function_signature("ask")
    assert ask is not None
    ask_params = {param.name: param.type for param in ask.params}
    assert ask_params["parse-error-retries"] == IntType()
    ask_request = _builtin_function_signature("ask-request")
    assert ask_request is not None
    assert ask_request.result == BUILTIN_PRELUDE_TYPES["AgentRequest"]
    exec_sig = _builtin_function_signature("exec")
    assert exec_sig is not None
    assert exec_sig.result == TypeVarType("T")


def _shipped_signature(module: str, name: str) -> FunctionSignature:
    graph = load_graph(
        "program def main() = ()\n", entry_path=None, roots=_ROOTS, default_stdlib=True
    )
    checked = check_program(resolve_program(graph))
    return checked.modules[ModuleId.from_path(module)].function_signatures[name]


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("std/agent", "ask"),
        ("std/agent", "ask-request"),
        ("std/value", "render"),
        ("std/exec", "exec"),
    ],
)
def test_shipped_builtin_declares_the_options_of_its_canonical_signature(
    module: str, name: str
) -> None:
    """A built-in's named options are the defaulted parameters of its resolved declaration."""
    canonical = _builtin_function_signature(name)
    assert canonical is not None
    declared = _shipped_signature(module, name)
    assert declared.type_params == canonical.type_params

    def options(signature: FunctionSignature) -> set[str]:
        return {param.name for param in signature.params if param.has_default}

    assert options(declared) == options(canonical)


def test_shipped_render_and_exec_declare_their_options() -> None:
    render = _shipped_signature("std/value", "render")
    assert [(p.name, p.has_default) for p in render.params] == [
        ("value", False),
        ("pretty", True),
        ("quote-strings", True),
    ]
    exec_sig = _shipped_signature("std/exec", "exec")
    assert exec_sig.type_params == ("T",)
    assert exec_sig.result == TypeVarType("T")
    assert {"format", "strict-json", "parse-error-retries"} <= {
        param.name for param in exec_sig.params if param.has_default
    }


_RENDER_WITH_OPTION = "H::render(1, pretty = false)\n"
_EXEC_WITH_OPTIONS = 'H::exec::[int]("echo 1", format = "json", parse-error-retries = 1)\n'


def test_scoped_render_declaration_without_options_rejects_them() -> None:
    with pytest.raises(AglTypeError):
        _check(
            "scope H\n  builtin def render[T](@arg-pos value: T) -> text\nend H\n"
            + _RENDER_WITH_OPTION
        )


def test_scoped_render_declaration_with_options_accepts_them() -> None:
    _check(
        "scope H\n"
        "  builtin def render[T](\n"
        "    @arg-pos value: T,\n"
        "    @arg-named pretty: bool = true,\n"
        "    @arg-named quote-strings: bool = true,\n"
        "  ) -> text\n"
        "end H\n" + _RENDER_WITH_OPTION
    )


def test_scoped_exec_declaration_without_options_rejects_them() -> None:
    with pytest.raises(AglTypeError):
        _check(
            "scope H\n  builtin def exec[T]{Decodable[T]}(@arg-pos command: text) -> T\nend H\n"
            + _EXEC_WITH_OPTIONS
        )


def test_scoped_exec_declaration_with_options_accepts_them() -> None:
    _check(
        "import std/env::Environ\n"
        "import std/path::path\n"
        "\n"
        "scope H\n"
        "  builtin def exec[T]{Decodable[T]}(\n"
        "    @arg-pos command: text,\n"
        "    @arg-named env: Environ = std/env::environ,\n"
        "    @arg-named cwd: Option[path] = None,\n"
        "    @arg-named timeout: Option[text] = None,\n"
        "    @arg-named sandbox: Option[Sandbox] = None,\n"
        '    @arg-named format: text = "",\n'
        "    @arg-named strict-json: bool = false,\n"
        "    @arg-named parse-error-retries: int = 0,\n"
        "  ) -> T\n"
        "end H\n" + _EXEC_WITH_OPTIONS
    )


@pytest.mark.parametrize(
    "source",
    [
        'import std/env\nask-request("p", env = std/env::environ)\n',
        'import std/env\nAgentCommand("x").ask-request("p", env = std/env::environ)\n',
        'Session::default().ask("p", sandbox = Disabled)\n',
        'Session::default().ask("p", agent = AgentCommand("x"))\n',
        'import std/env\nSession::default().ask("p", env = std/env::environ)\n',
        'ask("p", cwd = None)\n',
        'exec("true", agent = AgentCommand("x"))\n',
    ],
)
def test_option_absent_from_the_resolved_declaration_is_rejected(source: str) -> None:
    with pytest.raises(AglTypeError):
        _check(source)


_FENCED_JSON = "```json\n7\n```"
_OMITTED_AND_DEFAULT_OPTIONS = [
    ('ask("p")', 'ask("p", format = "", strict-json = false)'),
    ('ask-request("p")', 'ask-request("p", format = "", strict-json = false)'),
    (
        'AgentCommand("x").ask("p")',
        'AgentCommand("x").ask("p", format = "", strict-json = false)',
    ),
    (
        'AgentCommand("x").ask-request("p")',
        'AgentCommand("x").ask-request("p", format = "", strict-json = false)',
    ),
    ('Session::default().ask("p")', 'Session::default().ask("p", format = "")'),
    ('exec("true")', 'exec("true", format = "", strict-json = false)'),
    ('exec::[unit]("true")', 'exec::[unit]("true", format = "", strict-json = false)'),
    ('ask::[int]("p")', 'ask::[int]("p", format = "")'),
    ('exec::[int]("true")', 'exec::[int]("true", format = "")'),
]


@pytest.mark.parametrize(("omitted", "defaulted"), _OMITTED_AND_DEFAULT_OPTIONS)
def test_passing_a_declared_default_option_equals_omitting_it(omitted: str, defaulted: str) -> None:
    is_exec = omitted.startswith("exec")
    shell = FakeShell([{"command": "true", "stdout": _FENCED_JSON}] * (2 if is_exec else 0))
    agent = unittest.mock.Mock(return_value=AgentResponse(content=_FENCED_JSON))
    with unittest.mock.patch("agnette.core.process.run_capture_result", side_effect=shell):
        bindings = completed_bindings(
            run_inline_ir(
                f"let omitted = {omitted}\nlet defaulted = {defaulted}\n", agent_dispatcher=agent
            )
        )

    assert bindings["defaulted"] == bindings["omitted"]
    shell.assert_complete()
    if is_exec or "ask-request" in omitted:
        agent.assert_not_called()
    else:
        assert agent.call_count == 2
        assert agent.call_args_list[0] == agent.call_args_list[1]


@pytest.mark.parametrize(
    "source",
    [
        'ask("p", strict-json = true)\n',
        'ask("p", format = "nope")\n',
        'exec::[int]("true", strict-json = true, format = "text")\n',
        'exec("true", format = "json")\n',
        'exec::[unit]("true", strict-json = true)\n',
    ],
)
def test_non_default_parse_options_stay_strict(source: str) -> None:
    with pytest.raises(AglTypeError):
        _check(source)


@pytest.mark.parametrize("callee", ["ask", "exec"])
def test_parse_options_reach_runtime(callee: str) -> None:
    shell_calls = [{"command": "echo 7", "stdout": _FENCED_JSON}] if callee == "exec" else []
    shell = FakeShell(shell_calls)
    agent = unittest.mock.Mock(return_value=AgentResponse(content=_FENCED_JSON))
    # A computed mismatch is checked at runtime; fenced JSON needs the lenient override.
    source = f"""\
import std/config

let codec = "text"
let rejected =
  try
    let n: int = {callee}("echo 7", format = codec)
    false
  catch RangeError =>
    true

std/config::strict-json := true
let parsed: int = {callee}("echo 7", format = "", strict-json = false)
"""
    with unittest.mock.patch("agnette.core.process.run_capture_result", side_effect=shell):
        bindings = completed_bindings(run_inline_ir(source, agent_dispatcher=agent))

    assert bindings["rejected"] == BoolValue(True)
    assert bindings["parsed"] == IntValue(7)
    shell.assert_complete()
    assert agent.call_count == (0 if shell_calls else 1)


@pytest.mark.parametrize("receiver", ["agent", "Session::default()"])
def test_agentic_strict_json_distinguishes_omission_from_false(receiver: str) -> None:
    agent = unittest.mock.Mock(return_value=AgentResponse(content=_FENCED_JSON))
    source = f"""\
import std/config

def count[A]{{Agentic[A]}}(a: A, strict: Option[bool] = None) -> int =
  a.ask("count", strict-json = strict, parse-error-retries = 0)

std/config::strict-json := true
std/config::agent := AgentCommand("worker")
let agent = std/config::agent
let worker = {receiver}
let rejected =
  try
    let _ = count(worker)
    false
  catch AgentParseError =>
    true
let parsed = count(worker, Some(false))
"""
    bindings = completed_bindings(run_inline_ir(source, agent_dispatcher=agent))

    assert bindings["rejected"] == BoolValue(True)
    assert bindings["parsed"] == IntValue(7)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("print", "builtin def print[T](@arg-pos value: T, extra: int) -> unit\n()\n"),
        ("print", "builtin def print[T](@arg-pos item: T) -> unit\n()\n"),
        ("ask-request", "builtin def ask-request(@arg-pos prompt: text) -> ExecResult\n()\n"),
        ("exec", "builtin def exec(@arg-pos command: int) -> ExecResult\n()\n"),
        ("copy", "builtin def copy(@arg-pos value: int) -> int\n()\n"),
        ("shallow-copy", "builtin def shallow-copy[T](@arg-pos value: T) -> unit\n()\n"),
    ],
)
def test_builtin_function_signature_mismatches_are_rejected(name: str, source: str) -> None:
    with pytest.raises(AglTypeError) as exc:
        _check(source)
    assert exc.value.span is not None
    assert exc.value.span.start_line == 1
    assert name in str(exc.value)


def _ps(name: str, t: Type, has_default: bool = False) -> ParamSpec:
    return ParamSpec(name=name, type=t, kind=ParamZone.STANDARD, has_default=has_default)


def test_builtin_signature_helpers_cover_negative_paths() -> None:
    table = create_seeded_type_table()
    sig = FunctionSignature(params=(_ps("value", TextType()),), result=TextType())
    assert _builtin_function_signature("unknown") is None
    assert _builtin_function_signature_alternates("unknown", type_table=table) == ()
    assert not _signature_matches(
        sig,
        FunctionSignature(params=(_ps("value", IntType()),), result=TextType()),
        table,
    )
    assert not _signature_matches(
        FunctionSignature(params=(_ps("value", IntType()),), result=TextType()),
        FunctionSignature(
            params=(_ps("value", RecordType(name="R")),),
            result=TextType(),
        ),
        table,
    )
    assert _signature_matches(
        FunctionSignature(
            params=(_ps("value", RecordType(name="R")),),
            result=TextType(),
        ),
        FunctionSignature(
            params=(_ps("value", RecordType(name="R")),),
            result=TextType(),
        ),
        table,
    )
    assert not _signature_matches(
        FunctionSignature(
            params=(_ps("value", EnumType(name="Actual")),),
            result=TextType(),
        ),
        FunctionSignature(
            params=(_ps("value", EnumType(name="Expected")),),
            result=TextType(),
        ),
        table,
    )


def test_standard_library_declares_every_public_builtin() -> None:
    from agnette.agl.parser.parser import parse_program
    from agnette.agl.syntax.nodes import EnumDef, ExceptionDef, FuncDef, RecordDef

    items = [
        item
        for path in sorted(_STD_DIR.glob("*.agl"))
        for item in parse_program(path.read_text()).body.items
    ]
    records = {item.name for item in items if isinstance(item, RecordDef) and item.is_builtin}
    enums = {item.name for item in items if isinstance(item, EnumDef) and item.is_builtin}
    exceptions = {item.name for item in items if isinstance(item, ExceptionDef) and item.is_builtin}
    builtin_functions = [item for item in items if isinstance(item, FuncDef) and item.is_builtin]
    functions = {item.name for item in builtin_functions if not item.scope_path}
    statics = {
        ("::".join(segment.name for segment in item.scope_path), item.name)
        for item in builtin_functions
        if item.scope_path and (not item.params or item.params[0].name != "self")
    }

    session_nominals = {"SessionTransport", "Session", "SessionStats", "SessionError"}
    assert session_nominals <= records | enums | exceptions
    assert session_nominals <= set(BUILTIN_PRELUDE_TYPES)
    assert records | enums | exceptions == (
        set(BUILTIN_PRELUDE_TYPES) - set(COMPATIBILITY_PRELUDE_TYPE_NAMES)
        | set(BUILTIN_EXCEPTIONS)
        | {OPTION_TEXT_TYPE.name, "Optional"}
    )
    assert exceptions == set(BUILTIN_EXCEPTIONS) | {"SessionError"}
    assert functions == set(BUILTIN_CALL_NAMES) | set(NON_RESERVED_BUILTIN_CALL_NAMES)
    assert statics == {
        ("::".join(owner_path), static_name)
        for owner_path, names in BUILTIN_TYPE_STATICS.items()
        for static_name in names
    }


def test_std_option_declares_the_builtin_option_and_keeps_its_host_identity() -> None:
    from agnette.agl.parser.parser import parse_program
    from tests.agl.ir_harness import lower_ir

    program = parse_program(_STD_OPTION.read_text())
    from agnette.agl.syntax.nodes import EnumDef

    enums = {
        item.name for item in program.body.items if isinstance(item, EnumDef) and item.is_builtin
    }
    assert enums == {"Option"}

    executable = lower_ir("program def main() -> unit = ()\n")
    option = executable.builtin_nominals.resolve("Option")
    option_descriptor = executable.nominals[option]
    assert option_descriptor.module_id == ModuleId.from_path("std/option")
    assert {variant.name for variant in option_descriptor.variants} == {"None", "Some"}
    assert all(variant.member in executable.nominals for variant in option_descriptor.variants)


def test_std_optional_declares_the_builtin_optional_and_is_in_the_prelude() -> None:
    from agnette.agl.parser.parser import parse_program
    from agnette.agl.syntax.nodes import EnumDef

    program = parse_program(_STD_OPTIONAL.read_text())
    enums = {
        item.name for item in program.body.items if isinstance(item, EnumDef) and item.is_builtin
    }

    assert enums == {"Optional"}
    _check("let value: Optional[path] = Default\n()\n")


def test_unknown_builtin_type_is_rejected() -> None:
    with pytest.raises(AglTypeError, match=r"\bMystery\b"):
        _check("builtin record Mystery\n  value: int\n()\n")


def test_builtin_type_alias_target_must_be_text() -> None:
    with pytest.raises(AglTypeError, match=r"\bpath\b"):
        _check("builtin type path = int\n()\n", default_stdlib=False)


def test_builtin_type_alias_must_not_be_generic() -> None:
    with pytest.raises(AglTypeError, match=r"\bpath\b"):
        _check("builtin type path[T] = text\n()\n", default_stdlib=False)


def test_path_names_text_without_the_standard_library() -> None:
    _check('let p: path = "a"\nlet t: text = p\nlet back: path = t\n()\n', default_stdlib=False)


def test_a_declared_path_type_replaces_the_reserved_text_alias() -> None:
    with pytest.raises(AglTypeError):
        _check('record path\n  value: int\nlet p: path = "a"\n()\n', default_stdlib=False)


def test_url_type_alias_is_bare_visible_through_the_prelude() -> None:
    """Unlike ``path``, ``url`` is a plain alias forwarded by an ordinary
    prelude export, not a globally reserved ``builtin type`` name — it needs
    the standard library, and only its type name is bare."""
    _check('let value: url = "https://example.org"\n()\n')


def test_url_type_alias_is_undefined_without_the_standard_library() -> None:
    with pytest.raises(AglTypeError, match=r"\burl\b"):
        _check('let value: url = "https://example.org"\n()\n', default_stdlib=False)


def test_url_record_type_is_reachable_only_through_a_qualified_route() -> None:
    with pytest.raises(AglTypeError, match=r"\bUrl\b"):
        _check("def f(value: Url) -> unit = ()\n()\n")
    _check("import std/url\ndef f(value: url::Url) -> unit = ()\n()\n")


def test_builtin_type_shape_must_match() -> None:
    with pytest.raises(AglTypeError, match=r"\bExecResult\b"):
        _check("builtin record ExecResult\n  stdout: text\n()\n")


def test_builtin_record_shape_must_match_field_default_presence() -> None:
    """A ``builtin`` declaration adding a default the host contract does not
    have is a structural mismatch, distinct from a field type/name mismatch."""
    with pytest.raises(AglTypeError, match=r"\bSessionStats\b"):
        _check(
            "builtin record SessionStats\n"
            "  input-tokens: int\n"
            "  output-tokens: int\n"
            "  cost: decimal\n"
            "  context-percent: decimal = 0.0"
            "\n()\n",
            default_stdlib=False,
        )


_SESSION_FIELDS = (
    "  id: text\n  agent: Agent\n  transport: SessionTransport\n  sandbox: AgentSandbox\n"
)


def test_builtin_session_must_be_opaque() -> None:
    """``Session`` is host-minted: a ``builtin`` declaration must carry ``@opaque``."""
    declare = "builtin record Session\n" + _SESSION_FIELDS + "()\n"
    with pytest.raises(AglTypeError, match=r"\bSession\b"):
        _check(declare, default_stdlib=False)
    _check("@opaque\n" + declare, default_stdlib=False)


def test_builtin_record_must_not_be_opaque_unless_the_host_contract_is() -> None:
    with pytest.raises(AglTypeError, match=r"\bSessionStats\b"):
        _check(
            "@opaque\nbuiltin record SessionStats\n"
            "  input-tokens: int\n"
            "  output-tokens: int\n"
            "  cost: decimal\n"
            "  context-percent: decimal\n()\n",
            default_stdlib=False,
        )


@pytest.mark.parametrize(
    ("command", "claude"),
    [
        pytest.param(
            "AgentCommand(command: text)",
            'AgentClaude(model: text, thinking: text = "")',
            id="missing-default",
        ),
        pytest.param(
            'AgentCommand(command: text = "")',
            'AgentClaude(model: text = "", thinking: text = "")',
            id="extra-default",
        ),
    ],
)
def test_builtin_enum_member_shape_must_match_field_default_presence(
    command: str, claude: str
) -> None:
    """An enum member's field default presence is part of the host contract."""
    with pytest.raises(AglTypeError, match=r"\bAgent\b"):
        _check(
            "builtin enum Agent\n"
            f"  | {command}\n"
            f"  | {claude}\n"
            '  | AgentCodex(model: text = "", thinking: text = "")\n'
            '  | AgentPi(provider: text = "", model: text = "", thinking: text = "")\n'
            "()\n",
            default_stdlib=False,
        )


def test_std_core_source_builtin_shape_is_not_masked_by_seed(
    tmp_path: Path,
) -> None:
    stdlib_root = tmp_path / "stdlib"
    core_path = stdlib_root / "src" / "prelude.agl"
    core_path.parent.mkdir(parents=True)
    core_path.write_text("builtin enum Agent\n  | AgentCommand(command: int)\n")
    graph = load_graph(
        "program def main() = ()\n",
        entry_path=None,
        roots=RootSet(roots=frozenset(), stdlib_roots=frozenset({stdlib_root})),
        default_stdlib=True,
    )

    with pytest.raises(AglTypeError):
        check_program(resolve_program(graph))


def test_builtin_option_shape_must_match() -> None:
    with pytest.raises(AglTypeError, match=r"\bOption\b"):
        _check("builtin\nenum Option[T] =\n  | None\n  | Some(value: T, extra: int)\n()\n")


def test_builtin_shape_error_names_the_declaration_in_any_cache_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad ``Option`` is reported as ``Option`` whether or not the standard
    library's modules were already parsed.

    ``Optional`` reuses ``Option``'s members, so a redeclared ``Option`` makes
    both invalid, and only ``Option`` names a declaration the author wrote.
    Which module set the checker sees depends on the artifact caches, so the
    two halves of the run below have to agree.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    clear_parsed_module_cache()
    bad_option = "builtin\nenum Option[T] =\n  | None\n  | Some(value: T, extra: int)\n()\n"
    for warm_cache in (False, True):
        if warm_cache:
            _check("let x: Option[int] = Some(value = 1)\nprint(x)\n")
        with pytest.raises(AglTypeError, match=r"\bOption\b") as exc:
            _check(bad_option)
        assert exc.value.span is not None
        assert exc.value.span.start_line == 1


def test_builtin_optional_must_reference_option_members() -> None:
    with pytest.raises(AglTypeError, match=r"\bOptional\b"):
        _check(
            "builtin enum Option[T]\n"
            "  | None\n"
            "  | Some(value: T)\n"
            "\n"
            "scope Fake\n"
            "  record None\n"
            "  record Some[T]\n"
            "    value: T\n"
            "end Fake\n"
            "\n"
            "builtin enum Optional[T]\n"
            "  | Fake::Some[T]\n"
            "  | Fake::None\n"
            "  | Default\n"
            "()\n",
            default_stdlib=False,
        )


def test_builtin_agent_sandbox_must_reference_the_builtin_sandbox_record() -> None:
    with pytest.raises(AglTypeError, match=r"\bAgentSandbox\b"):
        _check(
            "scope Fake\n"
            "  record Sandbox\n"
            "end Fake\n"
            "\n"
            "builtin enum AgentSandbox\n"
            "  | Disabled\n"
            "  | Native\n"
            "  | Fake::Sandbox\n"
            "()\n"
        )


def test_builtin_exception_shape_must_match() -> None:
    with pytest.raises(AglTypeError, match=r"\bExecError\b"):
        _check(
            "builtin\n"
            "exception Exception\n"
            "  @arg-named message: text\n"
            "builtin\n"
            "exception ExecError extends Exception\n"
            "  command: text\n"
            "()\n"
        )


def test_exception_base_must_be_exception_type() -> None:
    with pytest.raises(AglTypeError, match=r"\bNotAnException\b"):
        _check(
            "record NotAnException\n"
            "  message: text\n"
            "exception Bad extends NotAnException\n"
            "  code: int\n"
            "()\n"
        )


def test_implicit_exception_base_bypasses_lexical_shadowing() -> None:
    _check("scope S\n  record Exception\n  exception Foo\nend S\n\n()\n")


def test_exception_fields_cannot_duplicate_inherited_fields() -> None:
    with pytest.raises(AglTypeError, match=r"\bBad\b") as exc:
        _check("exception Bad extends Exception\n  message: text\n()\n")
    assert "message" in str(exc.value)
    assert exc.value.span is not None
    assert exc.value.span.start_line == 2


def test_exception_in_field_type_is_built_before_record() -> None:
    _check(
        "exception Local extends Exception\n"
        "  code: int\n"
        "record Wrapper\n"
        "  err: Local\n"
        'Wrapper(err = Local(message = "m", code = 1))\n'
    )


def test_exception_extends_concrete_exception_inherits_field_kinds() -> None:
    # Exercises builder.py _build_exception branch: base_registered is not None
    # (concrete exception A extending concrete exception B, both user-defined).
    _check(
        "exception Base extends Exception\n"
        "  code: int\n"
        "exception Derived extends Base\n"
        "  detail: text\n"
        'Derived(message = "m", code = 1, detail = "d")\n'
    )


def test_exception_in_applied_field_type_is_built_before_rejection() -> None:
    with pytest.raises(AglTypeError, match=r"\bLocal\b"):
        _check(
            "exception Local extends Exception\n"
            "  code: int\n"
            "record Wrapper\n"
            "  err: Local[int]\n"
            "()\n"
        )


@pytest.mark.parametrize("field_type", ("int", "int = 1"))
def test_exception_extends_cycle_is_uninhabitable(field_type: str) -> None:
    # A extends B and B extends A: an `extends` cycle gives neither side
    # independent evidence to become inhabited, so both stay uninhabited —
    # the same inhabitation fixpoint that rejects field recursion.
    with pytest.raises(AglTypeError) as exc:
        _check(
            f"exception A extends B\n  a: {field_type}\n"
            f"exception B extends A\n  b: {field_type}\n()\n"
        )
    assert exc.value.span is not None
    assert exc.value.span.start_line in (1, 3)


def test_lowerer_skips_builtin_function_definitions() -> None:
    from tests.agl.ir_harness import lower_ir

    source = "builtin def print[T](@arg-pos value: T) -> unit\nprogram def main() = ()\n"
    lower_ir(source, default_stdlib=False)


def test_copy_and_shallow_copy_source_declared_calls_are_classified() -> None:
    """Runs without the standard library: ``copy``/``shallow-copy`` are
    ``std/prelude``'s own built-in names too, so declaring them again while it
    is loaded would be a duplicate rather than exercising this call-site
    classification."""
    _check(
        "builtin def copy[T](@arg-pos value: T) -> T\n"
        "builtin def shallow-copy[T](@arg-pos value: T) -> T\n"
        "let _ = copy(1)\n"
        "shallow-copy(1)\n",
        default_stdlib=False,
    )


@pytest.mark.parametrize(
    ("use", "failing_expr"),
    [
        pytest.param('let result: {target} = exec("true")\n', 'exec("true")', id="direct-call"),
        pytest.param('let run: text -> {target} = exec\nrun("true")\n', "exec", id="reference"),
        pytest.param(
            'let run = exec::[{target}]\nrun("true")\n',
            "exec::[int -> int]",
            id="type-application",
        ),
    ],
)
def test_builtin_free_function_instantiation_checks_declared_bound(
    use: str, failing_expr: str
) -> None:
    declarations = (
        "builtin trait Decodable[A]\n"
        "builtin def exec[T]{Decodable[T]}(@arg-pos command: text) -> T\n"
    )
    _check(declarations + use.format(target="int"), default_stdlib=False)

    source = declarations + use.format(target="int -> int")
    with pytest.raises(AglTypeError, match="Decodable") as exc:
        _check(source, default_stdlib=False)
    span = exc.value.span
    assert span is not None
    assert span.start_line == 3
    assert source[span.start_offset : span.end_offset] == failing_expr


def test_enum_member_named_like_a_builtin_is_reached_only_qualified() -> None:
    _check('enum E\n  | print\nlet x: E = E::print()\nprint("x")\nx\n')


def test_bare_builtin_name_runs_the_builtin_beside_a_same_named_enum_member(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        'enum Mode\n  | print\n  | Other\nprint("x")\n',
    )

    assert list(result.diagnostics) == [], " | ".join(d.message for d in result.diagnostics)
    assert result.error is None
    assert capsys.readouterr().out == "x\n"


def test_builtin_exception_own_fields_are_standard_zone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A builtin exception's own fields follow the standard zone, so they
    accept positional arguments in a constructor call."""
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        'print(IndexError(1, 2, message = "m").index)\n',
    )

    assert list(result.diagnostics) == [], " | ".join(d.message for d in result.diagnostics)
    assert result.error is None
    assert capsys.readouterr().out == "1\n"


def test_builtin_exception_inherited_message_stays_named_only() -> None:
    """``Exception``'s ``message`` keeps the named-only zone every builtin
    exception inherits, so it can never be passed positionally."""
    with pytest.raises(AglTypeError) as exc:
        _check('IndexError("m", 1, 2)\n')
    assert exc.value.span is not None
    assert exc.value.span.start_line == 1


def test_source_defined_exception_extends_base_with_message() -> None:
    _check('raise Abort(message = "stop")\n')


def test_builtin_exception_constructor_resolves_without_the_standard_library() -> None:
    """``Abort`` is a host builtin identity available whether or not
    ``std/prelude`` is loaded — the scope resolver seeds its constructor
    candidate ambiently (module id ``std/prelude``) regardless. With the
    standard library switched off, that candidate's owner has no entry in
    the shared whole-program type table (built only from each module's own,
    non-builtin declarations), so resolving it must fall back to the local
    always-seeded builtin environment instead of assuming the whole-program
    pre-pass always populated it."""
    _check('raise Abort(message = "stop")\n', default_stdlib=False)
