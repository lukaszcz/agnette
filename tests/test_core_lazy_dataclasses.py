"""A dataclass whose methods are generated at first use behaves as any other."""

from __future__ import annotations

import dataclasses
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Barrier, Thread
from types import ModuleType
from typing import cast

import pytest

from agnette.core.lazy_dataclasses import install_lazy_methods
from tests.agl.isolated_runner import run_callable

_PRELUDE = """\
import abc, copy, dataclasses, functools, inspect, pickle, typing
from dataclasses import InitVar, KW_ONLY, asdict, astuple, dataclass, field, fields, replace
from typing import ClassVar, Generic, Protocol, TypeVar
T = TypeVar("T")
"""
_FUTURE = "from __future__ import annotations\n"

# Each defines a dataclass ``C`` and a ``make`` that returns an instance of it.
_LAZY = {
    "frozen": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    y: str = "y"
make = lambda: C(1)
""",
    "mutable": """
@dataclass(slots=True)
class C:
    '''Documented.'''
    x: int
    y: list[int] = field(default_factory=list)
make = lambda: C(1)
""",
    "field options": """
@dataclass(frozen=True, slots=True)
class C:
    x: int = field(compare=False, metadata={"a": 1})
    y: str = field(default="y", repr=False)
    z: int = field(hash=False, default=3)
    w: int = field(default=4, kw_only=True)
make = lambda: C(1)
""",
    "initialized later": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    y: int = field(init=False)
    z: list[int] = field(init=False, default_factory=list)
    def __post_init__(self) -> None:
        object.__setattr__(self, "y", self.x + 1)
make = lambda: C(1)
""",
    "keyword only": """
@dataclass(frozen=True, slots=True, kw_only=True)
class C:
    x: int = 1
    y: int
    z: int = field(default=3, kw_only=False)
make = lambda: C(y=2)
""",
    "class variable": """
@dataclass(frozen=True, slots=True)
class C:
    kind: ClassVar[str] = "kind"
    limit: ClassVar
    x: int
    limit = 3
make = lambda: C(1)
""",
    "qualified class variable": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    c: typing.ClassVar[int] = 1
make = lambda: C(1)
""",
    "spelled annotations": """
@dataclass(frozen=True, slots=True)
class C:
    x: "int"
    y: typing.Any
    z: int | None = None
    w: inspect.Signature | None = None
make = lambda: C(1, 2)
""",
    "without a signature": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    __signature__: ClassVar[int] = 1
make = lambda: C(1)
""",
    "no fields": """
@dataclass(frozen=True, slots=True)
class C:
    pass
make = C
""",
    "identity comparison": """
@dataclass(frozen=True, slots=True, eq=False, repr=False)
class C:
    x: int
make = functools.cache(lambda: C(1))
""",
    "own methods": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    def __init__(self, x: int = 7) -> None:
        object.__setattr__(self, "x", x)
    def __repr__(self) -> str: return "mine"
    def __eq__(self, other: object) -> bool: return True
    def __hash__(self) -> int: return 5
    def __getstate__(self) -> object: return 9
    def __setstate__(self, state: object) -> None: object.__setattr__(self, "x", state)
    __match_args__ = ("own",)
make = C
""",
    "own equality": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    def __eq__(self, other: object) -> bool: return True
make = lambda: C(1)
""",
    "own hash of a mutable class": """
@dataclass(slots=True)
class C:
    x: int
    def __hash__(self) -> int: return 5
make = lambda: C(1)
""",
    "derived": """
@dataclass(frozen=True, slots=True)
class A:
    '''The base.'''
    x: int
    kind: ClassVar[str] = "a"
    def show(self) -> str: return f"A{self.x}"
class Plain(A):
    __slots__ = ("extra",)
@dataclass(frozen=True, slots=True)
class C(Plain):
    y: int = 2
    x: int = 4
    def show(self) -> str: return "C" + super().show()
make = lambda: C()
""",
    "derived from a class in use": """
@dataclass(frozen=True, slots=True)
class A:
    x: int
    y: int = field(default=2, kw_only=True)
    w: int = field(init=False, default_factory=int)
A(1)
@dataclass(frozen=True, slots=True)
class C(A):
    z: int
make = lambda: C(1, 3)
""",
    "derived from an unslotted class": """
@dataclass
class A:
    x: int
    y: int = 2
@dataclass(slots=True)
class C(A):
    z: int = 3
make = lambda: C(1)
""",
    "references to itself": """
def traced(function):
    @functools.wraps(function)
    def wrapper(*args): return function(*args)
    return wrapper
class Base:
    __slots__ = "held"
    def show(self) -> str: return "base"
    @property
    def size(self) -> int: return 1
    @classmethod
    def name(cls) -> str: return cls.__name__
@dataclass(frozen=True, slots=True)
class C(Base):
    x: int
    @traced
    def show(self) -> str: return super().show() + __class__.__name__
    @property
    def size(self) -> int: return super().size + 1
    @classmethod
    def name(cls) -> str: return super().name() + str(__class__ is C)
make = lambda: C(1)
""",
    "method using a later variable": """
def define():
    @dataclass(frozen=True, slots=True)
    class C:
        __qualname__ = "C"
        x: int
        def show(self) -> str: return later
    later = "later"
    return C
C = define()
make = lambda: C(1)
""",
    "generic": """
@dataclass(frozen=True, slots=True)
class C(Generic[T]):
    x: T
make = lambda: C[int](1)
""",
    "abstract": """
class Base(abc.ABC):
    @abc.abstractmethod
    def __eq__(self, other: object) -> bool: ...
    @abc.abstractmethod
    def show(self) -> str: ...
@dataclass(frozen=True, slots=True)
class C(Base):
    x: int
make = lambda: C(1)
""",
    "protocol": """
class Shown(Protocol):
    def show(self) -> str: ...
@dataclass(frozen=True, slots=True)
class C(Shown):
    x: int
    def show(self) -> str: return str(self.x)
make = lambda: C(1)
""",
    "told of subclasses": """
told = []
class Base:
    __slots__ = ()
    def __init_subclass__(cls) -> None: told.append(cls.__qualname__)
@dataclass(frozen=True, slots=True)
class C(Base):
    x: int
make = lambda: C(1)
""",
    "initialized by hand": """
@dataclass(slots=True, init=False)
class C:
    x: int
    y: int = 2
    z: int
make = C
""",
    "default of an uninitialized field": """
@dataclass(frozen=True, slots=True)
class C:
    x: int = field(init=False, default=3)
make = C
""",
    "derived from a class with a preset field": """
@dataclass(frozen=True, slots=True)
class A:
    x: int = field(init=False, default=3)
    def show(self) -> str: return "A"
@dataclass(frozen=True, slots=True)
class C(A):
    y: int
    def show(self) -> str: return super().show() + __class__.__name__
make = lambda: C(1)
""",
    "derived from a used class with a preset field": """
@dataclass(slots=True)
class A:
    x: int = field(init=False, default=3)
A()
@dataclass(slots=True)
class C(A):
    y: int = 2
make = C
""",
}

# What the standard library processes at once.
_EAGER = {
    "annotations by hand": """
@dataclass(frozen=True, slots=True)
class C:
    __annotations__ = {"x": int}
make = lambda: C(1)
""",
    "unslotted": """
@dataclass(frozen=True)
class C:
    x: int = 1
make = C
""",
    "ordered": """
@dataclass(frozen=True, slots=True, order=True)
class C:
    x: int = 1
make = C
""",
    "hashed though mutable": """
@dataclass(slots=True, unsafe_hash=True)
class C:
    x: int = 1
make = C
""",
    "weakly referenced": """
@dataclass(slots=True, weakref_slot=True)
class C:
    x: int = 1
make = C
""",
    "matching nothing": """
@dataclass(slots=True, match_args=False)
class C:
    x: int = 1
make = C
""",
    "initialization variable": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    start: InitVar[int] = 2
    def __post_init__(self, start: int) -> None: object.__setattr__(self, "x", start)
make = lambda: C(1)
""",
    "documented field": """
@dataclass(frozen=True, slots=True)
class C:
    x: int = field(default=1, doc="The number.")
make = C
""",
    "renamed markers": """
Initial, Constant, Number = InitVar[int], ClassVar[int], InitVar
@dataclass(frozen=True, slots=True)
class C:
    x: int
    c: Constant = 1
make = lambda: C(1)
""",
    "renamed initialization variable": """
Initial = InitVar[int]
@dataclass(frozen=True, slots=True)
class C:
    x: int
    c: Initial = 1
    def __post_init__(self, c: int) -> None: pass
make = lambda: C(1)
""",
    "keyword marker": """
@dataclass(frozen=True, slots=True)
class C:
    x: int
    _: KW_ONLY
    y: int = 1
make = lambda: C(1)
""",
    "derived from a used class with a class variable": """
@dataclass(frozen=True, slots=True)
class A:
    x: int
    kind: ClassVar[str] = "a"
A(1)
@dataclass(frozen=True, slots=True)
class C(A):
    y: int = 2
make = lambda: C(1)
""",
}

_INVALID = {
    "mutable default": "@dataclass(slots=True)\nclass C:\n    x: list[int] = []\n",
    "required after default": "@dataclass(slots=True)\nclass C:\n    x: int = 1\n    y: int\n",
    "required after an inherited default": "@dataclass(slots=True)\nclass A:\n    x: int = 1\n"
    "@dataclass(slots=True)\nclass C(A):\n    y: int\n",
    "field without annotation": "@dataclass(slots=True)\nclass C:\n    x = field(default=1)\n",
    "class variable factory": "@dataclass(slots=True)\nclass C:\n"
    "    x: ClassVar[int] = field(default_factory=int)\n",
    "frozen from mutable": "@dataclass(slots=True)\nclass A:\n    x: int\n"
    "@dataclass(frozen=True, slots=True)\nclass C(A):\n    y: int\n",
    "mutable from frozen": "@dataclass(frozen=True, slots=True)\nclass A:\n    x: int\n"
    "@dataclass(slots=True)\nclass C(A):\n    y: int\n",
    "slots twice": "@dataclass(slots=True)\nclass C:\n    __slots__ = ()\n",
    "own assignment in a frozen class": "@dataclass(frozen=True, slots=True)\nclass C:\n"
    "    def __setattr__(self, name: str, value: object) -> None: ...\n",
}

# In a slotted class whose own methods call ``super()``, the standard library leaves some method
# referring to the class that the slotted one replaced.
_STANDARD_DEFECT = "TypeError: super(type, obj): "

_USES = (
    "C.__doc__",
    "C.__slots__",
    "C.__match_args__",
    "C.__qualname__",
    "C.__hash__ is None",
    "C.__dataclass_params__",
    "C.__init__.__qualname__",
    "C.__init__.__annotations__",
    "sorted(C.__abstractmethods__)",
    "dataclasses.is_dataclass(C)",
    "[repr(f) for f in fields(C)]",
    "typing.get_type_hints(C)",
    "str(inspect.signature(C))",
    # Reading the annotations of a class adds caches of them to it.
    "sorted(name for name in dir(C) if not name.startswith('__annot'))",
    "repr(make())",
    "str(make())",
    "make() == make()",
    "make() == 1",
    "make() != make()",
    "make() < make()",
    "hash(make()) == hash(make())",
    "{make(): 1}[make()]",
    "asdict(make())",
    "astuple(make())",
    "replace(make(), x=5)",
    "replace(make(), unknown=5)",
    "copy.replace(make(), x=5)",
    "copy.copy(make())",
    "copy.deepcopy(make())",
    "pickle.loads(pickle.dumps(make())).x",
    "make().__reduce_ex__(4)[2]",
    "setattr(make(), 'x', 2)",
    "setattr(make(), 'unknown', 2)",
    "delattr(make(), 'x')",
    "object.__new__(C).__init__()",
    "[getattr(make(), f.name) for f in fields(C)]",
    "make().__weakref__",
    "hasattr(make(), '__dict__')",
    "(make().show(), make().size, make().name())",
    "make().show()",
    "told",
    "C.kind",
    "C.y",
)


@pytest.fixture
def processed(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Generate methods late; yields the classes the standard library has processed so far."""
    names: list[str] = []
    standard = cast("Callable[..., type]", getattr(dataclasses, "_process_class"))

    def recording(
        cls: type,
        init: bool,
        repr: bool,
        eq: bool,
        order: bool,
        unsafe_hash: bool,
        frozen: bool,
        match_args: bool,
        kw_only: bool,
        slots: bool,
        weakref_slot: bool,
    ) -> type:
        names.append(cls.__qualname__)
        options = (init, repr, eq, order, unsafe_hash, frozen, match_args, kw_only, slots)
        return standard(cls, *options, weakref_slot)

    monkeypatch.setattr(dataclasses, "_process_class", recording)
    # Restored at teardown, undoing the installation.
    monkeypatch.setattr(dataclasses, "_add_slots", getattr(dataclasses, "_add_slots"))
    install_lazy_methods()
    monkeypatch.setitem(sys.modules, "other", ModuleType("other"))
    yield names
    for package in ("agnette", "other"):
        sys.modules.pop(f"{package}.sample", None)


def _define(source: str, *, package: str = "agnette", future: str = _FUTURE) -> dict[str, object]:
    """Run *source* as a module of *package*; only Agnette's own dataclasses are lazy."""
    module = ModuleType(f"{package}.sample")
    sys.modules[module.__name__] = module
    namespace = cast("dict[str, object]", vars(module))
    exec(future + _PRELUDE + source, namespace)
    return namespace


def _outcome(source: str, use: str, package: str, future: str = _FUTURE) -> str:
    """What *use* gives as the first use of the classes of *source*."""
    namespace = _define(source, package=package, future=future)
    try:
        result = repr(cast("object", eval(use, namespace)))
    except Exception as error:
        result = f"{type(error).__name__}: {error}"
    return re.sub("at 0x[0-9a-f]+", "at", result.replace("other.sample", "agnette.sample"))


@pytest.mark.parametrize("name", [*_LAZY, *_EAGER])
def test_every_first_use_is_as_with_the_standard_library(processed: list[str], name: str) -> None:
    source = {**_LAZY, **_EAGER}[name]
    different = {}
    for use in _USES:
        lazy, standard = (_outcome(source, use, package) for package in ("agnette", "other"))
        if lazy != standard and not standard.startswith(_STANDARD_DEFECT):
            different[use] = (lazy, standard)

    assert different == {}


@pytest.mark.parametrize("name", _LAZY)
def test_methods_are_generated_by_the_first_use_only(processed: list[str], name: str) -> None:
    namespace = _define(_LAZY[name])
    assert processed.count("C") == 0

    subject = namespace["C"]
    assert isinstance(subject, type)
    first = cast("object", getattr(subject, "__dataclass_fields__"))

    assert processed.count("C") == 1
    assert getattr(subject, "__dataclass_fields__") is first
    assert cast("object", vars(subject)["__dataclass_fields__"]) is first
    assert processed.count("C") == 1


@pytest.mark.parametrize("name", _EAGER)
def test_rarer_classes_are_processed_at_once(processed: list[str], name: str) -> None:
    _define(_EAGER[name])

    assert processed.count("C") == 1


@pytest.mark.parametrize("use", ["repr(make())", "C.__init__.__annotations__", "fields(C)"])
def test_evaluated_annotations_are_processed_at_once(processed: list[str], use: str) -> None:
    source = "@dataclass(frozen=True, slots=True)\nclass C:\n    x: int\nmake = lambda: C(1)\n"
    lazy = _outcome(source, use, "agnette", future="")

    assert processed == ["C"]
    assert lazy == _outcome(source, use, "other", future="")


@pytest.mark.parametrize("name", _INVALID)
def test_an_invalid_class_fails_where_it_is_defined(processed: list[str], name: str) -> None:
    failures: list[BaseException] = []
    for package in ("agnette", "other"):
        with pytest.raises((TypeError, ValueError)) as failed:
            _define(_INVALID[name], package=package)
        failures.append(failed.value)

    assert repr(failures[0]) == repr(failures[1])


def test_an_attribute_replaced_before_the_first_use_stays(processed: list[str]) -> None:
    namespace = _define(_LAZY["frozen"])
    subject = namespace["C"]
    setattr(subject, "__repr__", lambda self: "replaced")

    assert repr(cast("Callable[[], object]", namespace["make"])()) == "replaced"


def test_threads_share_the_first_use(processed: list[str]) -> None:
    namespace = _define(_LAZY["frozen"])
    make = cast("Callable[[], object]", namespace["make"])
    start = Barrier(8)
    results: list[str] = []

    def use() -> None:
        start.wait()
        results.append(repr(make()))

    threads = [Thread(target=use) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == ["C(x=1, y='y')"] * 8
    assert processed.count("C") == 1


def _first_use_in_a_forked_process(_workdir: Path) -> int:
    install_lazy_methods()
    make = cast("Callable[[], object]", _define(_LAZY["frozen"])["make"])
    child = os.fork()
    if child == 0:
        os._exit(0 if repr(make()) == "C(x=1, y='y')" else 1)
    return os.waitpid(child, 0)[1]


def test_a_forked_process_can_be_the_first_user(tmp_path: Path) -> None:
    assert run_callable(_first_use_in_a_forked_process, tmp_path).value == 0


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("make().show()", "'baseC'"),
        ("make().size", "2"),
        ("make().name()", "'CTrue'"),
        ("setattr(make(), 'z', 2)", "FrozenInstanceError: cannot assign to field 'z'"),
        ("delattr(make(), 'z')", "FrozenInstanceError: cannot delete field 'z'"),
    ],
)
def test_methods_refer_to_the_slotted_class(processed: list[str], use: str, expected: str) -> None:
    assert _outcome(_LAZY["references to itself"], use, "agnette") == expected


def test_a_library_without_generic_replacement_gives_classes_none(
    processed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(dataclasses, "_replace", raising=False)

    assert not hasattr(_define(_LAZY["frozen"])["C"], "__replace__")


@pytest.mark.parametrize("missing", ["_process_class", "_DataclassParams", "_add_slots"])
def test_an_unfamiliar_standard_library_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    def unfamiliar(cls: type) -> type:
        return cls

    for name in ("_process_class", "_add_slots"):
        monkeypatch.setattr(dataclasses, name, getattr(dataclasses, name))
    for replacement in (unfamiliar, None):
        monkeypatch.setattr(dataclasses, missing, replacement)
        expected = cast("object", getattr(dataclasses, "_process_class"))

        install_lazy_methods()

        assert getattr(dataclasses, "_process_class") is expected
