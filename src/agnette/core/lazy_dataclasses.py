"""Dataclasses whose methods are generated at first use.

``@dataclass(slots=True)`` generates a class's methods, and then makes the class a second time
with slots. Across Agnette's hundreds of classes, most of whose methods a short run never calls,
that is a large part of an ``agm`` start. :func:`install_lazy_methods` makes the slotted class
right away, but with placeholders for what ``dataclasses`` generates. The first use of any of them
has ``dataclasses`` itself process the original class, and puts its results on the class.

``dataclasses`` processes a class right away, as ever, if it is not one of Agnette's own, is
invalid, or uses an option rarer than those handled here.
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import MISSING, Field, InitVar
from enum import Enum, auto
from threading import RLock
from types import CellType, CodeType, FunctionType, MemberDescriptorType, ModuleType
from typing import ClassVar, NamedTuple, cast

_FIELDS = "__dataclass_fields__"
_PARAMS = "__dataclass_params__"
# A leading, possibly qualified, name: all that ``dataclasses`` reads of a string annotation.
_LEADING_NAME = re.compile(r"(?:\s*(\w+)\s*\.)?\s*(\w+)")
_DESCRIBED_LATER = "An undocumented dataclass."
_FIELD = cast("type[object]", Field)
_FUNCTION = cast("type[object]", FunctionType)
_PROPERTY = cast("type[object]", property)
# The types of most class attributes that hold no function.
_PLAIN = frozenset({str, tuple, dict, type(None), bool, int})


class _Options(NamedTuple):
    """The arguments of ``@dataclass``, as ``dataclasses`` passes them on."""

    init: bool
    repr: bool
    eq: bool
    order: bool
    unsafe_hash: bool
    frozen: bool
    match_args: bool
    kw_only: bool
    slots: bool
    weakref_slot: bool


type _Process = Callable[[type, *tuple[bool, ...]], type]
type _Bind = Callable[[object, object, type | None], object]
type _Closure = tuple[CellType, ...]
type _MakeClass = Callable[[str, tuple[type, ...], dict[str, object]], type]


class _Role(Enum):
    """What a field is to ``__init__``, or that it is a class variable and no field at all.

    ``__init__`` takes neither an internal nor a preset field; the latter has a default.
    """

    REQUIRED = auto()
    DEFAULTED = auto()
    KEYWORD = auto()
    INTERNAL = auto()
    PRESET = auto()
    CLASS_VARIABLE = auto()


# Classes being processed that need no class with slots made of them.
_slotted_already: set[type] = set()

# Held while a class gets its methods. A forked process must not inherit it from another thread.
_generating = RLock()
os.register_at_fork(
    before=_generating.acquire,
    after_in_parent=_generating.release,
    after_in_child=_generating.release,
)


class _Generation:
    """The pending processing of *original*, whose results go to the slotted class *made*."""

    def __init__(self, process: _Process, options: _Options, roles: dict[str, _Role]) -> None:
        self.roles = roles
        self._process = process
        self._options = options
        self._placeholders: dict[str, _Placeholder] = {}
        self._original: type | None = None
        self.made: type = object

    def defer(self, namespace: dict[str, object], name: str) -> None:
        """Put a placeholder for the attribute *name* in *namespace*."""
        namespace[name] = self._placeholders[name] = _Placeholder(name, self)

    def begin(self, original: type, made: type) -> None:
        self._original, self.made = original, made

    def result(self, name: str) -> object:
        """Return the class's own attribute *name*, generating it and the others if pending."""
        made = self.made
        with _generating:
            original = self._original
            if original is not None:
                # ``dataclasses`` describes an undocumented class, which takes ``inspect``.
                original.__doc__ = original.__doc__ or _DESCRIBED_LATER
                # ``__init__`` is to set the fields of a class with slots, which ``made`` is.
                _slotted_already.add(original)
                try:
                    self._process(original, *self._options)
                finally:
                    _slotted_already.discard(original)
                generated = _attributes(original)
                # The functions generated together share most of what they enclose.
                cells: dict[int, CellType] = {}
                for deferred, placeholder in self._placeholders.items():
                    # Whoever replaced a placeholder replaced what it stands for.
                    if _attributes(made).get(deferred) is placeholder:
                        value = generated[deferred]
                        for function in (value, _attribute(value, "__annotate__")):
                            for cell in _enclosed(function):
                                cells[id(cell)] = cell
                        setattr(made, deferred, value)
                _retarget(cells.values(), original, made)
                self._original = None
            return _attributes(made)[name]


class _Placeholder:
    """Stands for the generated attribute *name* of a class until its first use."""

    def __init__(self, name: str, generation: _Generation) -> None:
        self._name = name
        self.generation = generation

    def __get__(self, instance: object, owner: type | None = None) -> object:
        value = self.generation.result(self._name)
        # Calling this on the class itself, and a function on one of its instances, binds it.
        bind = cast("_Bind | None", _attribute(type(value), "__get__"))
        return value if bind is None else bind(value, instance, owner)


class _Description:
    """Stands for the docstring that ``dataclasses`` gives the undocumented class *made*."""

    def __init__(self, generation: _Generation) -> None:
        self._generation = generation

    def __get__(self, instance: object, owner: type | None = None) -> str:
        made = self._generation.made
        try:
            signature = str(inspect.signature(made))
        except (TypeError, ValueError):
            signature = ""
        made.__doc__ = made.__name__ + signature.replace(" -> None", "")
        return made.__doc__


def install_lazy_methods(package: str = "agnette") -> None:
    """Generate the methods of every dataclass later defined under *package* at first use.

    Does nothing if ``dataclasses`` no longer works as this module expects.
    """
    process = cast("_Process | None", getattr(dataclasses, "_process_class", None))
    parameters = cast(
        "Callable[[*tuple[bool, ...]], object] | None",
        getattr(dataclasses, "_DataclassParams", None),
    )
    make_slotted = cast(
        "Callable[[type, *tuple[object, ...]], type] | None",
        getattr(dataclasses, "_add_slots", None),
    )
    if (
        process is None
        or parameters is None
        or make_slotted is None
        or _parameters(make_slotted) != ("cls", "is_frozen", "weakref_slot", "defined_fields")
        or _parameters(process) != ("cls", *_Options._fields)
        or _parameters(_attribute(parameters, "__init__")) != ("self", *_Options._fields)
    ):
        return
    prefix = f"{package}."

    def add_slots(cls: type, *arguments: object) -> object:
        return cls if cls in _slotted_already else make_slotted(cls, *arguments)

    def process_class(cls: type, *arguments: bool) -> type:
        options = _Options(*arguments)
        made = None
        if cls.__module__.startswith(prefix):
            made = _slotted(cls, options, process)
        if made is None:
            return process(cls, *options)
        setattr(made, _PARAMS, parameters(*options))
        return made

    setattr(dataclasses, "_process_class", process_class)
    setattr(dataclasses, "_add_slots", add_slots)


def _slotted(cls: type, options: _Options, process: _Process) -> type | None:
    """Return the slotted class for *cls*, its methods pending; ``None`` if it needs them now."""
    namespace: dict[str, object] = dict(_attributes(cls))
    frozen = options.frozen
    if (
        not (options.match_args and options.slots)
        or options.order
        or options.unsafe_hash
        or options.weakref_slot
        or "__slots__" in namespace
        or (frozen and ("__setattr__" in namespace or "__delattr__" in namespace))
    ):
        return None
    roles = _roles(cls, namespace, options)
    if roles is None:
        return None
    names = tuple(name for name, role in roles.items() if role is not _Role.CLASS_VARIABLE)
    inherited: set[str] = set()
    for base in cls.__mro__[1:-1]:
        slots = cast("str | Mapping[str, object]", _attributes(base).get("__slots__", ()))
        inherited.update((slots,) if isinstance(slots, str) else slots)
    for name in (*names, "__dict__", "__weakref__"):
        namespace.pop(name, None)
    namespace["__qualname__"] = cls.__qualname__
    namespace["__slots__"] = tuple(name for name in names if name not in inherited)
    positional = (_Role.REQUIRED, _Role.DEFAULTED)
    namespace.setdefault(
        "__match_args__", tuple(name for name in names if roles[name] in positional)
    )
    if (replace := _attribute(dataclasses, "_replace")) is not None:
        namespace.setdefault("__replace__", replace)
    if frozen:
        _add_pickling(namespace, names)
    generation = _Generation(process, options, roles)
    _add_placeholders(namespace, options, generation)
    made = cast("_MakeClass", type(cls))(cls.__name__, cls.__bases__, namespace)
    for member in _attributes(cls).values():
        if type(member) in _PLAIN:
            continue
        if (
            type(member) is _FUNCTION
            and _attribute(member, "__closure__") is None
            and not _attribute(member, "__dict__")
        ):
            # Nothing enclosed, and nothing wrapped: most methods.
            continue
        if isinstance(member, _PROPERTY):
            for accessor in ("fget", "fset", "fdel"):
                _retarget(_enclosed(_attribute(member, accessor)), cls, made)
        else:
            _retarget(_enclosed(_unwrapped(member)), cls, made)
    generation.begin(cls, made)
    return made


def _roles(
    cls: type, namespace: Mapping[str, object], options: _Options
) -> dict[str, _Role] | None:
    """Return the role of each field of *cls*, or ``None`` if ``dataclasses`` must judge them."""
    roles: dict[str, _Role] = {}
    for base in cls.__mro__[-2:0:-1]:
        parameters = cast("_Options | None", getattr(base, _PARAMS, None))
        if parameters is not None:
            base_roles = _roles_of_base(base)
            if base_roles is None or parameters.frozen != options.frozen:
                return None
            roles.update(base_roles)
    annotations = cast("dict[str, object]", namespace.get("__annotations__", {}))
    # Absent ``from __future__ import annotations``, only evaluating them gives the annotations.
    if "__annotate_func__" in namespace or any(
        isinstance(value, _FIELD) and name not in annotations for name, value in namespace.items()
    ):
        return None
    scope = _attributes(sys.modules[cls.__module__])
    for name, annotation in annotations.items():
        role = _role(annotation, _attribute(cls, name, MISSING), scope, options)
        if role is None:
            return None
        roles[name] = role
    defaulted = False
    for role in roles.values():
        if options.init and role is _Role.REQUIRED and defaulted:
            # It cannot follow a parameter with a default.
            return None
        defaulted = defaulted or role is _Role.DEFAULTED
    return roles


def _roles_of_base(base: type) -> dict[str, _Role] | None:
    """Return the roles of the fields that the dataclass *base* has or inherits."""
    fields = next(
        _attributes(owner)[_FIELDS] for owner in base.__mro__ if _FIELDS in _attributes(owner)
    )
    if isinstance(fields, _Placeholder):
        return fields.generation.roles
    known = cast("tuple[Field[object], ...]", dataclasses.fields(base))
    if len(known) != len(cast("dict[str, object]", fields)):
        return None
    return {field.name: _role_of_field(field, kw_only=field.kw_only is True) for field in known}


def _role(
    annotation: object, value: object, scope: Mapping[str, object], options: _Options
) -> _Role | None:
    """Return the role of a field given its *annotation* and class attribute *value*.

    ``None`` for a field that is invalid or needs more than a role.
    """
    meaning = _meaning(annotation, scope)
    if meaning is ClassVar:
        return None if isinstance(value, _FIELD) else _Role.CLASS_VARIABLE
    if (
        meaning is MISSING
        or meaning is InitVar
        or isinstance(meaning, InitVar)
        or meaning is dataclasses.KW_ONLY
        or _attribute(meaning, "__origin__") is ClassVar
    ):
        return None
    if isinstance(value, _FIELD):
        field = cast("Field[object]", value)
        kw_only = options.kw_only if field.kw_only is MISSING else field.kw_only is True
        default: object = field.default
        if _attribute(field, "doc") is not None:
            return None
        role = _role_of_field(field, kw_only=kw_only)
    else:
        # The slot of an inherited field.
        default = MISSING if isinstance(value, MemberDescriptorType) else value
        if options.kw_only:
            role = _Role.KEYWORD
        else:
            role = _Role.REQUIRED if default is MISSING else _Role.DEFAULTED
    return None if _attribute(type(default), "__hash__") is None else role


def _role_of_field(field: "Field[object]", *, kw_only: bool) -> _Role:
    if not field.init:
        return _Role.INTERNAL if field.default is MISSING else _Role.PRESET
    if kw_only:
        return _Role.KEYWORD
    required = field.default is MISSING and field.default_factory is MISSING
    return _Role.REQUIRED if required else _Role.DEFAULTED


def _meaning(annotation: object, scope: Mapping[str, object]) -> object:
    """Return what the string *annotation* names first in *scope*, ``None`` if nothing there.

    ``MISSING`` if *annotation* is no string.
    """
    if not isinstance(annotation, str):
        return MISSING
    name = annotation.partition("[")[0]
    if name.isidentifier():
        return scope.get(name)
    leading = _LEADING_NAME.match(annotation)
    if leading is None:
        return None
    if leading[1] is None:
        return scope.get(leading[2])
    module = scope.get(leading[1])
    known = module is dataclasses or module is sys.modules["typing"]
    return _attribute(module, leading[2]) if known else None


def _add_pickling(namespace: dict[str, object], names: tuple[str, ...]) -> None:
    """Have a frozen class pickled as ``dataclasses`` would, reading no ``Field``.

    Loading a compiled program restores thousands of objects, so each field is set by its slot.
    """
    setters: list[Callable[[object, object], None]] = []

    def __getstate__(self: object) -> list[object]:
        return [cast("object", getattr(self, name)) for name in names]

    def __setstate__(self: object, state: list[object]) -> None:
        if len(setters) != len(names):
            setters[:] = [_slot_setter(type(self), name) for name in names]
        for setter, value in zip(setters, state):
            setter(self, value)

    namespace.setdefault("__getstate__", __getstate__)
    namespace.setdefault("__setstate__", __setstate__)


def _slot_setter(cls: type, name: str) -> Callable[[object, object], None]:
    return cast("Callable[[object, object], None]", _attribute(_attribute(cls, name), "__set__"))


def _add_placeholders(
    namespace: dict[str, object], options: _Options, generation: _Generation
) -> None:
    """Put a placeholder in *namespace* for everything ``dataclasses`` would generate."""
    hashed = "__hash__" in namespace and not (
        # Defining ``__eq__`` alone also sets ``__hash__`` to ``None``.
        namespace["__hash__"] is None and "__eq__" in namespace
    )
    if options.eq and not hashed:
        if options.frozen:
            generation.defer(namespace, "__hash__")
        else:
            namespace["__hash__"] = None
    if not namespace.get("__doc__"):
        namespace["__doc__"] = _Description(generation)
    generation.defer(namespace, _FIELDS)
    for name, generated in (
        ("__init__", options.init),
        ("__repr__", options.repr),
        ("__eq__", options.eq),
        ("__setattr__", options.frozen),
        ("__delattr__", options.frozen),
    ):
        if generated and name not in namespace:
            generation.defer(namespace, name)


def _parameters(function: object) -> tuple[str, ...]:
    """Return the parameter names of *function*, without loading ``inspect`` for them.

    Empty if it is not written in Python.
    """
    code = _attribute(function, "__code__")
    if not isinstance(code, CodeType):
        return ()
    return code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]


def _unwrapped(function: object) -> object:
    """Return what *function* wraps at the innermost, or itself."""
    while (wrapped := _attribute(function, "__wrapped__")) is not None:
        function = wrapped
    return function


def _attribute(owner: object, name: str, default: object = None) -> object:
    return cast("object", getattr(owner, name, default))


def _attributes(owner: type | ModuleType) -> Mapping[str, object]:
    """Return what *owner* itself defines."""
    return cast("Mapping[str, object]", vars(owner))


def _enclosed(function: object) -> _Closure:
    """Return what *function* encloses; nothing if it is no function."""
    return cast("_Closure | None", _attribute(function, "__closure__")) or ()


def _retarget(cells: Iterable[CellType], old: type, new: type) -> None:
    """Have *cells*, such as the one behind ``super()``, refer to *new* instead of *old*."""
    for cell in cells:
        try:
            content = cast("object", cell.cell_contents)
        except ValueError:
            # An empty cell refers to nothing.
            continue
        if content is old:
            cell.cell_contents = new
