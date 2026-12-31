# Python FFI: `extern def`

[← Index](index.md)

`extern def` declares a normal, typed, first-class AgL function whose body is a
Python function in the module's **companion**: the `.py` file beside the
`.agl` file.

<!-- agl-check: fragment -->
```agl
# mylib.agl
extern def to_slug(title: text) -> text
```

```python
# mylib.py
def to_slug(title):
    return title.lower().replace(" ", "-")
```

A call to an extern crosses the boundary in four steps:

1. AgL checks and evaluates the call like any other, applying its own defaults
   and named-argument rules.
2. Each argument is converted to its Python representation
   ([Value mapping](#value-mapping)) and passed positionally.
3. The companion function runs in the host process, unsandboxed
   ([Trust boundary](#trust-boundary)).
4. Its return value is converted back. A Python exception it raises becomes a
   catchable `ExternError` ([Returns](#returns)).

Conversion in both directions follows the value's runtime representation, not
the declared types. The declaration is therefore an obligation on the
companion: AgL trusts each return value to have the declared return type and
does not check it.

## Declarations and companions

An extern declaration has the same parameters, type parameters, defaults, and
first-class behavior as an ordinary `def`, but has no body and requires a
return annotation. Arguments are passed positionally in declaration order, after
any [type descriptors](#type-descriptors), once AgL has applied its own
defaults and named-argument rules.

### Companion names

The companion callable is found by name. By default that is the extern's final
declared member name, used verbatim (`scale` for `extern def Box::scale`),
which therefore has to be a valid Python identifier that is not a Python
keyword. `@extern-name` supplies the companion name instead, freeing the AgL
name from Python's spelling — the usual case for a kebab-case or `?`-suffixed
name:

<!-- agl-check: fragment -->
```agl
@extern-name("first_option")
extern def first?(xs: array[int]) -> Option[int]
```

```python
# Companion
from agl import option_none, option_some


def first_option(xs):
    return option_some(xs[0]) if len(xs) else option_none()
```

The supplied name is itself subject to the same rule. Every extern of a module
shares that module's one companion, wherever it is declared, so no two of them
may resolve to the same companion name.

### Loading

- An extern is allowed only in a file-backed module.
- A module with externs needs a `.py` sibling, imported once before evaluation
  begins. In a REPL session a companion is imported once until `:reset`, unless its
  file changes or its module is linked again with new declarations; functions of the
  earlier module keep the companion they had.
- A missing companion is a static error. Missing callables, import failures, and
  unsatisfied [`[python]` requirements](packages.md#resources-and-companions) of
  the owning package (for a [test module](packages.md#test-modules)'s companion,
  its `[test.python]` ones too) are errors of a run, reported before evaluation
  begins; a check that runs nothing does not report them.

### The `agl` module

During the import, the host supplies a Python module named `agl`. It is the
companion's whole interface to AgL:

| Name | Provides |
|---|---|
| `array`, `dict`, `json` | constructors of AgL containers and `json` values ([Value mapping](#value-mapping)) |
| the program's nominal classes, `nominals` | records, enums, and exceptions ([Nominal values](#nominal-values)) |
| `AglException` | the carrier that raises an AgL exception ([Raising AgL exceptions](#raising-agl-exceptions)) |
| `option_some`, `option_none`, `option` | constructors of the standard `Option` |
| `runtime` | [companion state](#companion-state), the [trace hook](#trace-hook), and [processes](#processes) |
| `transfer`, `TransferError` | [value transfer](#value-transfer) |
| `TypeContract` | the class of a [type descriptor](#type-descriptors) |
| `ProcessHostError` | the error [`runtime.processes`](#processes) raises |

```python
from agl import AglException, Box, Shape, array, dict, json
```

`agl` is available only for the companion import, so a companion imports
everything it needs at module level: an `import agl` that runs later, inside a
function, fails. The imported classes and constructors remain valid afterwards.

`option_some(value)` and `option_none()` build the standard `Option`, and
`option(value, present)` picks between them; they exist only when `std/option`
is loaded. `option` evaluates *value* eagerly, so a value that is well-defined
only when present needs the conditional form.

### Companion state

A companion that needs mutable state may retain `runtime` and allocate a value
by a stable key:

```python
import random

from agl import runtime


def rng() -> random.Random:
    return runtime.state("mylib/rng", random.Random)
```

`runtime.state(key, factory, close=None, *, keep_in_debug=False, fork=None)`
calls `factory` once per **host session** and returns that value on later
calls with the same key. A host session is one run of a program, or one REPL
session up to `:reset` or exit.

Unlike a module global, which lives as long as the imported companion module,
the value belongs to the host session active for the current extern call: each
run gets a fresh one, while a REPL session keeps one across its entries until
`:reset` or exit. Called outside an extern invocation — a companion function
called directly from Python — `runtime.state` uses a separate detached state
that is never closed automatically.

The optional arguments are recorded only on the creating call:

- **`close`** — for a value that owns a resource: a callable receiving that
  value, run once when the host session ends — on a clean return, an escaping
  exception, `std/os::exit`, an interrupt, or a SIGTERM/SIGHUP alike. Values
  are closed in reverse order of creation.
- **`keep_in_debug=True`** — the value is instead left unclosed when the
  session ends with `std/config::debug` set, so a debugging artifact (`std/fs`
  temporary paths) survives for inspection.
- **`fork`** — carries the value into a forked child process
  ([below](#state-in-forked-processes)).

```python
import requests

from agl import runtime


def session() -> requests.Session:
    return runtime.state("mylib/session", requests.Session, close=requests.Session.close)
```

A `close` that raises never replaces a run already failing: it is attached as
a note on that in-flight error, while on an otherwise clean exit it is itself
raised as the run's error.

#### State in forked processes

State is per process:

- A forked child starts with an empty state. The entries of its parent are
  inert in the child and are neither returned nor closed there, and a key first
  requested in the child calls its `factory` afresh.
- A value created with a `fork` callable is carried over: `fork(value)` runs in
  the parent just before the fork and returns the child's value, which is
  closed by the same `close` and keeps the same `keep_in_debug` and `fork`.
- If the fork does not happen, the values `fork` made are closed in the parent;
  a `fork` that raises fails the fork the same way.
- After a successful fork the parent drops its copy of each such value without
  calling `close`, so a `fork` value must not own a finalizer that acts on
  shared resources.

```python
def rng() -> random.Random:
    return runtime.state(
        "mylib/rng", random.Random, fork=lambda r: random.Random(r.getrandbits(128))
    )
```

### Trace hook

A companion may emit its own structured trace records with
`runtime.trace(kind, payload)`, tagged with the declaring module and an
attributed call site:

```python
from agl import runtime


def fetch(url: str) -> str:
    runtime.trace("http_request", {"url": url})
    ...
```

Called outside an extern invocation, it is a silent no-op. Nothing is written
when tracing is off. `runtime.tracing()` reports whether a record would be
written, so a companion can skip building a payload that tracing, off by
default, would discard.

A record's fields come in this order:

| Field | Value |
|---|---|
| `kind` | the hook's first argument |
| `ts` | its timestamp |
| `file`, `line`, `col` | the attributed source location (`null` when the call has none) |
| `pid` | the id of the process that wrote the record |
| `origin` | the extern's own declaring module; it never changes with the caller |
| `site` | the module owning the attributed location; absent when the call has none |
| every payload field | at the top level, after `site` |

A payload key of `kind`, `ts`, `file`, `line`, `col`, `pid`, `origin`, or
`site` collides with this envelope and raises `ValueError` when the record would
be written.

A payload value with no JSON representation, including a reference cycle, is
replaced by a marker rather than failing the call. A mapping nested in the
payload whose keys are not all `str` is recorded as an array of
`{"key": …, "value": …}` objects, so distinct keys never collapse into one
string.

The attributed call site is the innermost call outside the standard library
(`std`), so calls through standard-library wrappers are attributed to the call
the program author wrote. Other modules and packages are user code, so a
package's own call to its extern is attributed to that call. When the whole
active call chain is standard-library code, the immediate call or statement is
reported. The built-in records (agent requests and responses, parse results,
`exec`, `print`, and the escaping exception) follow the same rule.

### Processes

`runtime.processes` is the running program's process host, usable only inside
an extern call (elsewhere it raises `agl.ProcessHostError`). It forks the
program into child processes and carries their results back as `bytes`, so it
pairs with `agl.transfer`:

- `fork(child, sessions)` runs `child()` (returning `bytes`) in a forked
  process and returns an object with `id` and `pid`. It raises
  `agl.ProcessHostError` unless the process has a single Python thread, or if
  the OS refuses; an interrupt during the fork aborts it, and no child remains.
  `sessions` lists the ids of agent sessions (`Session.id`) to carry into the
  child as snapshots of their conversations. If one is unknown, closed,
  inherited, or its backend cannot fork, the call raises an exception and no
  child is created. A companion should let it propagate: a broad
  `except Exception` would turn it into `ExternError`. The extern call then
  raises AgL `SessionError` with operation `fork`.
- `settle(id)` blocks until the process has finished; `settle_any(ids)` until
  one has, and returns the lowest index of a finished one. An optional
  `deadline` (`time.monotonic` seconds) makes `settle_any` return `None` if it
  passes first.
- `outcome(id)` blocks, then returns `Delivered(payload)` if `child`
  returned, `Failed(message)` if it raised a Python `Exception` (also a
  failing `close` of its companion state at exit), or `Ended(exit_code, signal)`
  if it ended without a result, e.g. by `SystemExit` or a signal. These classes
  are attributes of `runtime.processes` (`runtime.processes.Delivered`, ...). A
  result delivered completely wins over the exit status. Repeating the call
  returns the same outcome. A child may return `Delivered(payload,
  failure=summary)` instead of bytes: the payload is then a delivered failure
  (say, a carried exception) described by the one-line `summary`, which the
  host never interprets, and the child tears down as one that raised.
- `decoded(id, decode)` blocks and consumes the outcome, then returns
  `decode(outcome)`. The first successful decode replaces the raw outcome;
  later calls return the stored value without calling `decode`. A decode that
  raises can be retried. After a successful decode, `outcome(id)` raises
  `ProcessHostError`; `detach(id)` releases the stored value.
- `terminate(id)` sends SIGTERM to the process and its group, then drains and
  reaps until the process ends. If it outlives a 10 second grace period, or the
  call is interrupted, the process is killed at once (SIGKILL). A finished
  process is left alone. A process ended before it delivered reports `Ended`
  with the signal. The outcome then counts as returned; a termination by
  `scope` or `end` does not count.
- `scope()` is a context manager: processes forked inside it belong to it
  (scopes nest). Leaving it by an exception, interrupts included, terminates
  the processes of the scope (nested scopes included) that are still attached;
  leaving normally does nothing.
- `end(disposition)` ends the attached processes. `Disposition.SETTLE` (an
  attribute of `runtime.processes`) waits for all of them and warns on stderr,
  one line each, about every outcome `outcome` has not returned that is not a
  clean delivery (a `Failed`, an `Ended`, a `Delivered` with a `failure`),
  naming the process by the AgL call site of the extern call that forked it;
  `TERMINATE` terminates them without warning. A companion marks a delivered
  payload as a failure with `failure`; that summary is what the warning shows.
  When tracing is on, each warning is also written to the trace.
- `detach(id)` releases the process: it is no longer awaited, terminated, or
  warned about.

The host ends the attached processes with the run (`SETTLE` at a normal end, else
`TERMINATE`) and treats each REPL entry as a scope; see
[Child processes](host-environment.md#child-processes).

An id is valid only in the process that forked it and only while attached:
unknown, detached, and inherited ids raise `agl.ProcessHostError`. Waiting
drains the results of every attached child, so none stalls on an unread result.

The child is a copy of the program at the fork. It runs in a process group of
its own with `/dev/null` as stdin, shares stdout and stderr (buffered output is
flushed before the fork), and treats SIGINT, SIGTERM, and SIGHUP as
`KeyboardInterrupt`. Before it exits it ends its own processes the same way
(`SETTLE` after a normal result, else `TERMINATE`), with half the grace period
of its parent, so none outlives it. Its
[companion state](#companion-state) is carried over as described there. The
child never returns into the companion that forked it, and never runs the
`finally` bodies pending in the parent at the fork.

## Value mapping

The mapping is injective, so conversion is directed by the actual value rather
than an extern signature.

| AgL value | Python representation | A companion builds one with |
|---|---|---|
| `unit` | `None` | `None` |
| `bool` | `bool` | `True`, `False` |
| `int` | `int` | an `int` |
| `decimal` | `decimal.Decimal` | a finite `decimal.Decimal` |
| `text` | `str` | a `str` |
| `json` | `agl.json(value)` / `AglJson` | `agl.json(value)` |
| `array[T]` | a mutable sequence view (`MutableSequence`) over the AgL array | `agl.array([...])` |
| `dict[K, V]` | a mutable mapping view (`MutableMapping`) over the AgL dict, keyed by the Python representation of `K` | `agl.dict({...})` |
| record | snapshot instance, or a live view when its declaration has a `var` field | its class ([Nominal values](#nominal-values)) |
| enum value | instance of its member record's class, live when that member has a `var` field | its member's class |
| exception | instance of its synthesized class | its class |
| trait value | opaque handle that decodes back to the identical value; it exposes no members | nothing: it only passes one back |
| function | a callback proxy, valid only inside the invocation window | nothing: it only passes one back ([Callbacks](#callbacks)) |

- **No other Python value crosses.** A bare Python `list` or `dict` is never
  an AgL boundary value and is rejected, and so are a `tuple`, a `float`, and
  any other object: [returning](#returns) one raises `ExternError`, and
  writing one into a [view](#container-views) raises `TypeError`. Construct a
  new AgL container with `agl.array([...])` or `agl.dict({...})` instead.
- **`bool` before `int`.** `bool` is considered before `int` on return because
  Python makes `bool` an `int` subclass while AgL does not.
- **`json` is always wrapped.** Wrap every JSON value, including `None` and
  scalars, with `agl.json(value)`; this keeps JSON `null` and JSON `3` distinct
  from `unit` and `int`. `agl.json` is the class `AglJson`: its `value`
  attribute holds the payload.
- **Dict keys are `Hashable`.** Every `dict` in an `extern def` signature,
  parameters and result alike, at any depth and inside callback parameter
  types, needs a `Hashable` key, assuming each type variable in the key
  `Hashable` (see [Constraint blocks](generics.md#constraint-blocks));
  otherwise it is a static error.

```python
from agl import array, dict, json

def duplicate(xs):
    return array([*xs, *xs])

def settings():
    return dict({"retries": 3})

def null_json():
    return json(None)
```

### `text` values

Every AgL `text` value is a sequence of Unicode scalar values: a companion
must return a `str` with no lone surrogate, so a companion reading an OS name
or decoding bytes checks it or decodes strictly. This is not checked at the
boundary: an invalid `str` produces text that fails wherever the program first
encodes it.

### `json` values

A `json` payload crosses without being copied or checked, so the companion
carries two obligations:

- A payload it returns or writes must be JSON-shaped — dicts keyed by `str`,
  lists, `str`, `int`, finite `decimal.Decimal`, `bool`, `None`.
- It never mutates a payload it received, nor retains and mutates one it
  passed.

A payload it receives has the same shape: its numbers are `int` or finite
`decimal.Decimal`, never `float`.

`AglJson` equality and hashing follow AgL `json` equality, not Python's:
`AglJson(True)` differs from `AglJson(1)`, `AglJson(Decimal("1.5"))` equals
`AglJson(Decimal("1.50"))`, and containers compare structurally. A
container-valued `AglJson` is therefore usable as a Python dict key.

## Nominal values

Each program receives one synthesized Python class per nominal identity:

| Declaration | Class | Instances |
|---|---|---|
| record or enum member without `var` fields | constructor with `__match_args__` | have immutable fields |
| record or enum member with a `var` field | constructor with `__match_args__` | are [live mutable views](#live-record-views) |
| exception | constructor with `__match_args__`; not an `Exception` subclass | have immutable fields |
| enum | namespace over its member classes | none: an enum value is an instance of its member's class |

```agl
record Box
  value: int

enum Shape
  | Circle(radius: int)
  | Square(side: int)
```

```python
from agl import Box, Shape, nominals

def bump(box):
    return Box(value=box.value + 1)

def area(shape):
    match shape:
        case Shape.Circle(radius=r):
            return r * r
        case Shape.Square(side=s):
            return s * s

LeftBox = nominals.left.Box
RightBox = nominals.right.Box
```

### Importing a class

- **By name.** A nominal whose final name is unique in the program, the
  modules it imports included, and does not collide with a built-in `agl` API
  can be imported directly (`from agl import Box`).
- **Enum members.** An inline member record is available below its enum scope,
  so `Shape.Circle` is its Python spelling.
- **By path.** The identity-preserving `nominals` namespace is rooted by
  module path — or by `entry` for a module with no path identity — and then by
  AgL scope (`nominals.left.Box`). Use it for name collisions and reserved
  names such as an exception named `AglException`.

A class denotes the declaration it was imported for, permanently. Redeclaring
a record, enum, or exception — for example across incremental REPL entries —
never changes the shape of a class a companion already imported: it keeps
constructing and recognizing values of the declaration it was captured from,
whether held in a module global, a closure, or a default argument. A
companion that imports afterward instead sees the redeclaration, under both
its bare name and its `nominals` path.

### Constructing and reading

- **Constructors** take keyword arguments only, exactly one per declared
  field, under the original AgL field spelling.
- **No field defaults.** A field's declared default is not applied, so
  omitting a defaulted field raises `TypeError` like any missing field. A
  default is an AgL expression, evaluated where AgL code constructs or decodes
  a value; a class also constructs where no AgL code can run, as while its
  companion is imported or on a thread the companion starts. A companion
  supplies every field, as it supplies every argument of a
  [callback](#callbacks).
- **Field names.** Python-compatible field names work with ordinary keyword
  arguments and dot access. For another legal AgL spelling, pass it through
  `**` and retrieve it with `getattr`, for example
  `Prompt(**{"ask-prompt": "continue"})` and `getattr(prompt, "ask-prompt")`.
- **Snapshots.** Records without `var` fields are immutable snapshots:
  assigning a field raises `AttributeError`. Fields are encoded eagerly when a
  snapshot nominal object is built, so a nested array, dictionary, or mutable
  record field is already a live view.
- **Exceptions.** Exception classes are plain Python objects, not `Exception`
  subclasses. They cross as values. To raise one from a companion, wrap it in
  `AglException`, as described in
  [Raising AgL exceptions](#raising-agl-exceptions).

### Live record views

A record or enum-member record with at least one `var` field crosses as a
live view:

- Reading an attribute reads the current AgL field.
- Assigning a `var` field decodes the Python value and updates the AgL value
  in place; assigning an unmarked field raises `AttributeError`.
- The view is unhashable and compares by AgL value equality.
- Reading a function-typed field yields a callback proxy under the
  [invocation window](#callback-invocation-window), whichever closure the
  field currently holds and however the view was obtained.

## Opaque values

An [`@opaque`](attributes.md#opaque) record is the way a companion hands AgL a
handle that source cannot build.

- **The companion** mints a value through the record's synthesized class like
  any other nominal value. It supplies the declared fields and is responsible
  for the type arguments it claims.
- **Source** can only read its fields (read-only; a `var` field is a static
  error), store it, and pass it back to externs, which receive the same class.
- A generic opaque record is one class for every instantiation.

```python
from agl import Handle

def open_handle(id, label):
    return Handle(id=id, label=label)

def id_of(handle):
    return handle.id
```

Whatever else the companion needs to associate with the handle belongs in
[companion state](#companion-state), keyed by a field of the handle. A record
made while the host [reads a parameter](host-environment.md#a-types-own-parse) is
the exception: it must carry what it needs in its fields, because companion state
made during the reading is gone in the run, where a key into it finds nothing or
another object.

An opaque record with a [`Parse`](traits.md#parse) instance, whose `parse`
typically calls an extern, can be a
[host parameter](host-environment.md#parameter-types) read from text.

A [trait value](traits.md#trait-values) also crosses as an opaque handle, but
one the companion does not own: it can neither create nor read one, only pass
it back.

## Container views

Arrays and dicts are lazy, mutable views over the original AgL container.

- **Write-through.** Mutating a view mutates the caller's value, including a
  view stored inside a nominal field. Mutable-record views have the same
  write-through behavior for their `var` fields.
- **Lifetime.** Views hold only their container and remain usable after an
  extern call returns; retaining one is therefore part of the companion's
  contract. The one exception is a function value: reading one out of a view
  needs the extern call that owns it, as described in
  [Callback invocation window](#callback-invocation-window).
- **Identity.** Two views over the same AgL container compare equal and hash
  alike, but they need not be the same Python object.
- **Not built-in containers.** Views are not built-in `list` or `dict`. Use
  `list(view)` or `dict(view)` for a detached Python snapshot. A slice of an
  array view is such a `list` too, so wrap it with `agl.array` to return it.
- **Writes.** A view encodes and decodes elements lazily, so a companion may
  write any supported boundary value. An unsupported write raises `TypeError`.

### Dict keys

A dict view works over any key type.

- **Representation.** Keys cross as values of their type do (`str`, `int`,
  `decimal.Decimal`, `bool`, `AglJson`, and record, enum-member and exception
  instances), and iteration yields them in insertion order, as originally
  inserted.
- **Matching.** A lookup, `in`, write, or `del` converts the Python key to an
  AgL key and matches by AgL equality, so `Decimal("1.5")` finds a stored
  `1.50` (writing through it keeps the stored key), and an `int` key never
  finds a `decimal` or `bool` one.
- **`json` keys.** A `json` key crosses as `AglJson`, so `AglJson(True)` and
  `AglJson(1)` are distinct keys; a bare `str`, `int`, `Decimal`, or `bool` is
  a `text`, `int`, `decimal`, or `bool` key.
- **Errors.** An unhashable Python object (a list, dict, live record view) or
  one with no AgL key form raises `TypeError`. A missing key raises `KeyError`.
- **Unchecked key type.** Keys a companion writes must have the dict's key
  type; like written values, they are not checked.

`agl.dict` builds a dict from any such keys, given as a Python `dict` or an
iterable of `(key, value)` pairs; a later pair replaces an earlier key that is
AgL-equal.

## Callbacks

An AgL function passed to an extern is a Python callable.

<!-- agl-check: fragment -->
```agl
extern def apply(f: (int) -> int, value: int) -> int

def increment(value: int) -> int = value + 1

program def main() -> unit = print (apply(increment, 4))    # 5
```

```python
# Companion

def apply(f, value):
    return f(value)
```

- **Every function value crosses alike**, whether a declared function, a
  lambda, a partial application, or a constructor (`Point`, `Slot::Filled`, or
  one spelled through an alias).
- **Calling convention.** The companion calls it positionally; its AgL arity
  applies, and Python keyword arguments are not accepted. Its Python arguments
  are decoded as ordinary extern return values, and its result is encoded as an
  ordinary extern argument.
- **Nesting.** A callback may itself call another extern.
- **Trust.** As with every extern declaration, the companion is responsible for
  honoring the declared types, including parametric type positions.
- **One direction only.** Python callables do not cross in the other
  direction: a companion cannot return a bare Python function as an AgL
  function value. It can return a callback it received.

## Callback invocation window

A callback is valid only on the thread running the program while an extern
call is active. A companion may retain a callback and invoke it during a later extern
call on that thread, including a nested extern call. Calling it after the
outermost extern call returns, or from another thread, raises a Python-side
error before AgL execution resumes.

Obtaining a callback follows the same window: an AgL function crosses only
inside an extern call, so reading a function out of a retained view outside
every call raises rather than yielding a callback nothing could invoke. Per-call
context — the callback encoder and `runtime` state alike — belongs to the
calling thread's context; a thread the companion spawns sees it only when it
runs in a copy of that context (`contextvars.copy_context()`).

## Transparent callback exceptions

If a callback raises an AgL exception, that exception passes through companion
frames without becoming `ExternError`. The companion can let it escape, or
catch `AglException` and re-raise the same carrier; AgL then resumes the
original raise with the same exception value, type, and fields.

```python
import time

from agl import AglException, runtime


def timed(f):
    start = time.monotonic()
    try:
        return f()
    except AglException:
        runtime.trace("callback_failed", {"seconds": time.monotonic() - start})
        raise
```

A companion must not replace this carrier with an ordinary Python exception if
it intends the AgL exception to remain catchable by its original type.

## Raising AgL exceptions

A companion may create an AgL exception with its synthesized exception class
and raise it through `AglException`. AgL receives it as an ordinary `raise`,
so its `catch` clauses match it normally.

<!-- agl-check: fragment -->
```agl
exception ParseFailure extends Exception
  input: text

extern def parse_config(input: text) -> json

program def main() -> unit =
  try print (parse_config("x")) catch ParseFailure as e => print "failed on %{e.input}"
```

```python
from agl import AglException, ParseFailure

def parse_config(input):
    raise AglException(ParseFailure(message="invalid input", input=input))
```

`AglException` requires a synthesized AgL exception value. Every other Python
value, including a record, enum, scalar, container, callable, or arbitrary
object, raises a Python-side `TypeError`. `str()` of an `AglException` is the
wrapped AgL exception's `message` field.

## Value transfer

`agl.transfer.dumps(obj)` serializes any boundary value, or an `AglException`
carrier, to `bytes`; `agl.transfer.loads(data)` rebuilds it. The copy is deep:
nested arrays, dicts, and records are new objects, internal sharing and
reference cycles are preserved, and a function value carries copies of its
captured variables (a `var` shared by two transferred closures stays shared
between their copies). Every value kind transfers, opaque records included; a
carrier keeps its exception value and its source span, so `loads` returns an
`AglException` that re-raises as the original exception, with the original
span.

```python
from agl import AglException, transfer


def copy(value):
    return transfer.loads(transfer.dumps(value))


def reraise(f):
    try:
        return f()
    except AglException as error:
        raise transfer.loads(transfer.dumps(error)) from None
```

A payload is valid in the run that produced it and in every process forked
within that run; any other run, including a REPL session after `:reset`,
rejects it. Sharing is preserved only within one payload: two payloads each
carry their own copy of a `var` captured by both. Module-level bindings are not
captures, so a transferred function reads the receiving process's module-level
`var`s. `loads` raises `agl.TransferError` for a payload from any other run, a
truncated or corrupt payload, or one naming anything other than program values;
`dumps` raises it for a Python value with no boundary representation. A payload
that passes these checks is trusted to be the output of `dumps`; its content is
otherwise the producing companion's responsibility. Like a callback, a function
value exists only during an extern call, so `loads` may run only inside one;
`dumps` has no such restriction.

## Returns

A companion is trusted to return a value of the declared return type. A
wrong-typed return is a companion bug: the boundary does not detect it, and the
program is free to fail later, at an unrelated point, with an error the program
cannot catch.

How a call ends, seen from AgL:

| The companion | The extern call |
|---|---|
| returns a value of the declared type | evaluates to that value |
| returns a representable value of another type | evaluates to it, undetected |
| returns a value with no boundary representation (such as a bare `list`) | raises `ExternError` with an empty `python-type` |
| returns a `decimal.Decimal` outside the fixed decimal context's range, or non-finite | raises `ExternError` ([Numbers: int and decimal](types.md#numbers-int-and-decimal)) |
| raises `AglException` | raises the carried exception ([Raising AgL exceptions](#raising-agl-exceptions)) |
| raises another Python `Exception` | raises `ExternError`, whose `python-type` holds the original exception class name |
| lets a session-snapshot failure of `runtime.processes.fork` escape ([Processes](#processes)) | raises `SessionError` |
| calls `repr()` on a view of a cyclic value | raises [`CyclicValueError`](exceptions.md#cyclicvalueerror) |
| raises a `BaseException` that is not an `Exception` | does not catch it: it still propagates |

An [`ExternError`](exceptions.md#externerror)'s `function` names the extern.

### Type parameters

The boundary does not enforce parametricity, so what a companion may return at
a type-parameter position follows from the declaration:

- A type parameter that a `Decodable` entry names is the type the call resolves
  it to ([Type descriptors](#type-descriptors)).
- A type parameter that no `Decodable` entry names accepts any value. One value
  may fill two distinct type-variable positions (`f[T, U](xs, xs)`). A
  companion is trusted to respect the parametricity rules its AgL declaration
  promises; violations are latent and can produce an incorrect result later.
- A type parameter that no value parameter mentions and no `Decodable` entry
  names gives the companion no runtime type information. The companion must
  then return a value valid at every instantiation (for `-> array[T]`, an empty
  array). For a result type the caller chooses, declare a `Decodable` entry
  instead.

### Arguments and writes

Arguments are not re-checked. A value a companion writes into a live `array`,
`dict`, or mutable-record view must have the declared type, but the write does
not check it: a representable value of the wrong type is accepted, with the same
consequence as a wrong-typed return.

## Type descriptors

A `Decodable[T]` entry in an `extern def`'s [constraint
block](generics.md#constraint-blocks) makes the companion receive `T`'s
descriptor as an `agl.TypeContract`, so a **type-directed** extern can
produce a value of a type that no argument fixes.

<!-- agl-check: fragment -->
```agl
enum Team
  | @doc("Invoices and refunds.") Billing
  | Technical

record Rule
  @doc("Substring of the ticket subject.")
  pattern: text
  team: Team
  urgent: bool

record Routing
  fallback: Team
  rules: array[Rule]

@extern-name("from_yaml")
extern def from-yaml[T]{Decodable[T]}(source: text) -> T

program def main(config: text, overrides: text = "[]") -> unit =
  let routing: Routing = from-yaml(config)
  for rule in from-yaml::[array[Rule]](overrides) do
    print "override: '%{rule.pattern}' goes to %{rule.team}"
  for rule in routing.rules do
    if rule.urgent => print "'%{rule.pattern}' pages %{rule.team}"
  print "everything else goes to %{routing.fallback}"
```

```python
# Companion
import yaml

from agl import TypeContract, array


def build(target: TypeContract, data):
    match target.kind:
        case "text" | "int" | "bool":
            return data
        case "array":
            return array([build(target.items, item) for item in data])
        case "enum":  # a fieldless member is written as its tag
            return target.members[data].nominal()
        case "record":
            return target.nominal(
                **{
                    field.name: build(field.contract, data[key])
                    for key, field in target.fields.items()
                }
            )
    raise ValueError(f"unsupported target {target.label}")


def from_yaml(target, source):
    return build(target, yaml.safe_load(source))
```

### What the companion receives

- **Position.** The descriptors lead the companion's arguments, one per
  `Decodable` entry in block order, before the receiver and the declared
  arguments.
- **`Show` entries.** A [`Show[T]`](traits.md#show) entry passes, in its place
  among the descriptors, a function taking a value of the type and returning its
  text as `show` does: `lines(show_item, items)` for
  `extern def lines[T]{Show[T]}(items: array[T]) -> text`. Without the entry
  nothing is passed for it.
- **`Complete` entries.** A [`Complete[T]`](traits.md#complete) entry likewise
  passes a function taking a prefix and returning the candidates as `completions`
  does.
- **`Parse` entries.** A [`Parse[T]`](traits.md#parse) entry passes, likewise,
  a function taking the text alone and returning the value `parse` reads from it
  at the default origin, `Program`; a companion cannot pass another.
- **Other entries.** `Eq` and `Hashable` entries pass nothing. An extern's
  constraint block may name only builtin traits, never a user trait.
- **No source form.** There is no attribute to write and no AgL value for a
  descriptor.

### How the type is resolved

A type parameter a `Decodable` entry names resolves like any type argument:
from the arguments, an explicit `::[…]` type argument, or the expected type — an
annotation, a `:=` target, a parameter type, or an expected function type.

- **No default.** An unresolved one is a static error asking for `::[…]`.
- **Any type parameter.** The entry may name any type parameter, including one
  the value parameters mention
  (`extern def f[T]{Decodable[T]}(value: T) -> text`).
- **Decodable types only.** Its type is decodable as for
  [`Decodable`](generics.md#decodable-type-parameters): a function, exception,
  or type without a finite JSON Schema is a static error.
- **Forwarding.** An enclosing generic `def` forwards its own
  `Decodable`-constrained parameter: the descriptor of `array[T]` or
  `dict[text, T]` is composed from the caller's at run time.

A descriptor is resolved per **occurrence**. A reference (`let load: text ->
Routing = from-yaml`, `from-yaml::[Routing]`), a method projection, and a
partial application (`from-yaml::[Routing](?)`) resolve it where they occur,
and every call through the resulting function value delivers that occurrence's
descriptor. Each occurrence resolves independently of the others.

### `TypeContract`

A `TypeContract` describes the resolved type:

| Attribute | Meaning |
|---|---|
| `kind` | `"text"`, `"int"`, `"decimal"`, `"bool"`, `"json"`, `"array"`, `"dict"`, `"record"`, `"enum"`, `"member"`, or `"unit"` |
| `label` | the type's printed name, such as `array[Team]`; library types are qualified, such as `std/option::Option[Team]` |
| `doc` | a record's, enum's, or member's `@doc`, else `None` |
| `nominal` | a record's or member's synthesized class, an enum's namespace class, else `None` |
| `fields` | record or member fields keyed by JSON name, in declaration order: `(name, doc, contract)`, with the declared name and the field's `@doc` |
| `members` | enum member contracts keyed by JSON tag, in declaration order |
| `items` | an array's element contract, else `None` |
| `keys`, `values` | a dict's key and value contracts, else `None` |
| `schema` | a fresh copy of the type's self-contained [derived JSON Schema](agent-calls.md#derived-json-schema); `{"type": "null"}` for `unit` |

- `Option[T]` and every other enum, generic or not, have kind `"enum"`.
- A recursive type is a cyclic graph: each recursive type is one shared
  contract object wherever it recurs, so a walk over one keeps a visited set.
- A contract is immutable, only the host creates one, and contracts compare by
  identity.
- `TypeContract` is importable from `agl` for annotations and `isinstance`
  checks.

The companion constructs a value of the type. It builds a record or member by
calling `nominal` with declared field names, as in the example above, and
everything else as the [value mapping](#value-mapping) prescribes.

## Trust boundary

A companion runs unsandboxed and in-process with the privileges of the host
process. Load only companions you trust as much as the AgL program.
