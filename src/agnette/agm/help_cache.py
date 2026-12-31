"""Rendered help pages, kept on disk so that a repeated help request loads nothing else.

``agm/main.py`` asks :func:`answer` before it imports the CLI, so this module and what it imports
stay within ``os``-level standard modules: no ``pathlib``, ``typing``, ``re`` or ``hashlib``.
The normal path hands each page it printed to :func:`keep`, with the :class:`Sources` the page
derives from; nothing here guesses which command lines ask for help.

One file per command line holds up to ``_MAX_VARIANTS`` pages, each valid for

- its *setting*: Agnette's code, the help width, the executable's directory and the environment
  variables that select an AgM home, project or git repository;
- the *surroundings* of the working directory, if the page depends on them: what project
  discovery finds from there, git included (:func:`_surroundings`). They are the same wherever
  it finds nothing, so one page then serves every directory;
- the contents of its sources, absent ones included.

A page is not kept if anything it derives from may have changed since its run started, and any
doubt or damage is a miss.
"""

from __future__ import annotations

import marshal
import os
import sys
import time
from _blake2 import blake2b

from agnette.core.cache import agm_cache_path
from agnette.core.code_fingerprint import code_fingerprint
from agnette.core.terminal import help_width

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    # What is read of a path (a key of ``_READERS``), the path, and the digest of that.
    type _Source = tuple[str, str, bytes]
    # Code, help width, the executable's directory, environment variables.
    type _Setting = tuple[bytes, int, str, tuple[tuple[str, str], ...]]
    # Setting, AgM home and surroundings (both None: any), variables, sources, page.
    type _Variant = tuple[
        _Setting,
        str | None,
        str | None,
        tuple[tuple[str, str | None], ...],
        tuple[_Source, ...],
        str,
    ]
    type _Entry = tuple[tuple[str, ...], tuple[_Variant, ...]]

#: How far a file's timestamp may lag behind the clock.
CLOCK_GRANULARITY_NS = 10_000_000

_MAX_VARIANTS = 8
_MAX_FILES = 256
_MAX_NAME = 120
_CHECKSUM = 16
# Changes with the layout of the files.
_FORMAT = b"agm-help-1"
_DEPENDENCIES = ("click", "typer")
_VARIABLES = frozenset(
    {"HOME", "PROJ_DIR", "REPO_DIR", "LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"}
)
_VARIABLE_PREFIXES = ("AGM_", "GIT_", "XDG_")


class _Uncertain(Exception):
    """What a page depends on cannot be established cheaply."""


class Sources:
    """What a page derives from, beyond Agnette's code, the help width and the environment.

    ``files`` count by content, ``directories`` by the names in them, and ``trees`` by the names
    below them and the content of their modules and manifests; any may be absent. ``variables``
    are the environment variables that ``files`` refer to. ``agm_home`` is the AgM home the page
    was rendered under if it depends on the surroundings of the working directory, else ``None``.
    """

    __slots__ = ("agm_home", "directories", "files", "trees", "variables")

    def __init__(
        self,
        *,
        files: Iterable[object] = (),
        directories: Iterable[object] = (),
        trees: Iterable[object] = (),
        variables: Iterable[str] = (),
        agm_home: object = None,
    ) -> None:
        self.files = files
        self.directories = directories
        self.trees = trees
        self.variables = variables
        self.agm_home = None if agm_home is None else str(agm_home)


# The command line being answered and when its run started; pages are kept for it alone.
_request: tuple[tuple[str, ...], int] | None = None


def answer(argv: Sequence[str]) -> str | None:
    """Return the page kept for the command line *argv*, if it is still what a run would print.

    Otherwise expect the run's page from :func:`keep`, until :func:`finish`.
    """
    global _request
    _request = (tuple(argv), time.time_ns())
    path = _entry_path(argv)
    if path is None:
        return None
    try:
        variants = _read_variants(path, argv)
        setting = _setting() if variants else None
        for variant in variants:
            if variant[0] == setting and _is_current(variant):
                return variant[-1]
    except (OSError, _Uncertain):
        pass
    return None


def finish() -> None:
    """Expect no more pages for the command line last given to :func:`answer`."""
    global _request
    _request = None


def keep(page: str, sources: Sources | None = None) -> None:
    """Keep *page*, the whole output of the current run, for later runs of its command line.

    No *sources* means that only the code, the help width and the environment decide the page.
    """
    if _request is not None:
        argv, started_ns = _request
        keep_for([argv], page, sources or Sources(), cwd=os.curdir, started_ns=started_ns)


def keep_for(
    command_lines: Iterable[Sequence[str]],
    page: str,
    sources: Sources,
    *,
    cwd: str,
    started_ns: int,
) -> None:
    """Keep *page* as the output of each of *command_lines*, run in *cwd*.

    Rendering began at *started_ns*; if a source changed since, or its state is uncertain, the
    page is not kept. Unavailable storage is harmless.
    """
    paths = {path: argv for argv in command_lines if (path := _entry_path(argv)) is not None}
    if not paths:
        return
    seen: list[str] = []
    listed = [
        (kind, path)
        for kind, listing in (
            ("file", sources.files),
            ("directory", sources.directories),
            ("tree", sources.trees),
        )
        for path in sorted(set(map(str, listing)))
    ]
    if not all(os.path.isabs(path) for _, path in listed):
        # It names another file in each working directory.
        return
    try:
        read = tuple((kind, path, _READERS[kind](path, seen)) for kind, path in listed)
        home = sources.agm_home
        surroundings = None if home is None else _surroundings(os.path.abspath(cwd), home, seen)
        if any(_changed_since(path, started_ns) for path in seen):
            return
        variant: _Variant = (
            _setting(),
            home,
            surroundings,
            tuple((name, os.environ.get(name)) for name in sorted(set(sources.variables))),
            read,
            page,
        )
        for path, argv in paths.items():
            _write_variant(path, tuple(argv), variant)
    except (OSError, _Uncertain):
        pass


def same_surroundings(first: str, second: str, agm_home: str) -> bool:
    """Whether every page kept for the directory *first* serves *second* too, and conversely.

    Both are absolute. False if it is uncertain.
    """
    try:
        return _surroundings(first, agm_home, []) == _surroundings(second, agm_home, [])
    except (OSError, _Uncertain):
        return False


def _entry_path(argv: Sequence[str]) -> str | None:
    """The file for *argv*, whose words name it; none for words no help request needs."""
    name = "+" + "+".join(argv)
    if len(name) > _MAX_NAME or not all(
        word.isascii() and word.replace("-", "").replace("_", "").isalnum() for word in argv
    ):
        return None
    return os.path.join(agm_cache_path(), "help", name)


def _setting() -> _Setting:
    variables = tuple(
        sorted(
            (name, value)
            for name, value in os.environ.items()
            if name in _VARIABLES or name.startswith(_VARIABLE_PREFIXES)
        )
    )
    executable = os.path.dirname(os.path.abspath(sys.argv[0]))
    return (code_fingerprint(_DEPENDENCIES), help_width(), executable, variables)


def _is_current(variant: _Variant) -> bool:
    _setting, home, surroundings, variables, sources, _page = variant
    seen: list[str] = []
    if home is not None and surroundings != _surroundings(os.getcwd(), home, seen):
        return False
    return all(os.environ.get(name) == value for name, value in variables) and all(
        _READERS[kind](path, seen) == digest for kind, path, digest in sources
    )


# --- Storage ------------------------------------------------------------------------------------


def _read_variants(path: str, argv: Sequence[str]) -> tuple[_Variant, ...]:
    """The pages kept in *path* for *argv*, newest first; none if it is absent or damaged."""
    try:
        with open(path, "rb") as file:
            data = file.read()
    except FileNotFoundError:
        return ()
    payload = data[_CHECKSUM:]
    if _checksum(payload) != data[:_CHECKSUM]:
        return ()
    entry: _Entry = marshal.loads(payload)
    # A file system that ignores case gives distinct command lines one file.
    return entry[1] if entry[0] == tuple(argv) else ()


def _write_variant(path: str, argv: tuple[str, ...], variant: _Variant) -> None:
    others = [
        old
        for old in _read_variants(path, argv)
        if (old[0], old[1], old[2]) != (variant[0], variant[1], variant[2])
    ]
    entry: _Entry = (argv, (variant, *others[: _MAX_VARIANTS - 1]))
    payload = marshal.dumps(entry)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    try:
        with open(temporary, "wb") as file:
            file.write(_checksum(payload) + payload)
        os.replace(temporary, path)
    except OSError:
        _unlink(temporary)
        raise
    _prune(directory)


def _checksum(payload: bytes) -> bytes:
    return blake2b(payload, digest_size=_CHECKSUM, person=_FORMAT).digest()


def _prune(directory: str) -> None:
    """Delete the longest unwritten files beyond ``_MAX_FILES``."""
    paths = [os.path.join(directory, name) for name in os.listdir(directory)]
    if len(paths) > _MAX_FILES:
        for path in sorted(paths, key=os.path.getmtime)[:-_MAX_FILES]:
            _unlink(path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


# --- Sources ------------------------------------------------------------------------------------
# Each reader digests one source, empty if it is absent, and adds what it visited to ``seen``.


def _read(path: str) -> bytes:
    with open(path, "rb") as file:
        return file.read()


def _file_digest(path: str, seen: list[str]) -> bytes:
    seen.append(path)
    try:
        return blake2b(_read(path), digest_size=_CHECKSUM).digest()
    except (FileNotFoundError, NotADirectoryError):
        return b""


def _directory_digest(path: str, seen: list[str]) -> bytes:
    seen.append(path)
    try:
        names = sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return b""
    return blake2b(
        "\0".join(names).encode(errors="surrogateescape"), digest_size=_CHECKSUM
    ).digest()


def _tree_digest(path: str, seen: list[str]) -> bytes:
    """Digest the names below *path*, and the content of the ``.agl`` and ``package.toml`` files.

    Links to directories are not followed, as module discovery does not follow them.
    """
    seen.append(path)
    digest = blake2b(digest_size=_CHECKSUM)
    try:
        with os.scandir(path) as scan:
            entries = {entry.name: entry for entry in scan}
    except (FileNotFoundError, NotADirectoryError):
        return b""
    for name, entry in sorted(entries.items()):
        if name == "__pycache__":
            continue
        digest.update(name.encode(errors="surrogateescape") + b"\0")
        if entry.is_dir(follow_symlinks=False):
            digest.update(b"d" + _tree_digest(entry.path, seen))
        elif entry.is_dir():
            digest.update(b"l" + os.fsencode(os.readlink(entry.path)) + b"\0")
        elif name.endswith(".agl") or name == "package.toml":
            digest.update(b"f" + _file_digest(entry.path, seen))
    return digest.digest()


_READERS: dict[str, Callable[[str, list[str]], bytes]] = {
    "file": _file_digest,
    "directory": _directory_digest,
    "tree": _tree_digest,
}


def _changed_since(path: str, moment_ns: int) -> bool:
    """Whether *path* may have been written, replaced or deleted since *moment_ns*.

    A path absent along with its directory counts as unchanged: the closest directory there is may
    be any busy one, whose changes would keep the page from ever being kept.
    """
    for checked in (path, os.path.dirname(path)):
        try:
            return os.stat(checked).st_ctime_ns >= moment_ns - CLOCK_GRANULARITY_NS
        except (FileNotFoundError, NotADirectoryError):
            pass
    return False


# --- Surroundings -------------------------------------------------------------------------------


def _surroundings(cwd: str, agm_home: str, seen: list[str]) -> str:
    """What project discovery (``agm/project/layout.py``) can find from *cwd* and the environment.

    That is every ancestor of *cwd*, ``$PROJ_DIR`` and ``$REPO_DIR`` with a directory or
    repository that discovery looks for, *agm_home* itself excepted, with the state git answers
    from; empty if there is none. Adds the paths that decide this to *seen*. Raises
    :class:`_Uncertain` where git might answer by anything else.
    """
    if "GIT_DIR" in os.environ or "GIT_WORK_TREE" in os.environ:
        raise _Uncertain
    named = [os.environ.get(name, "").strip() for name in ("PROJ_DIR", "REPO_DIR")]
    places = tuple(
        _found_from(os.path.realpath(path), agm_home, seen) for path in (cwd, *filter(None, named))
    )
    if not any(places):
        return ""
    has_git = any(os.access(os.path.join(path, "git"), os.X_OK) for path in os.get_exec_path())
    return repr((places, has_git))


def _found_from(place: str, agm_home: str, seen: list[str]) -> tuple[object, ...]:
    """The ancestors of *place* that discovery looks at closer, nearest first."""
    ancestors = [place]
    while (parent := os.path.dirname(ancestors[-1])) != ancestors[-1]:
        ancestors.append(parent)
    found = [
        (directory, directory == place, os.stat(directory).st_dev, *marks)
        for directory in ancestors
        if (marks := _marks(directory, agm_home, seen))
    ]
    if not found:
        return ()
    if ".git" in place.split(os.sep) or any(
        os.path.exists(os.path.join(directory, "HEAD")) for directory in ancestors
    ):
        # Inside a git directory, or a bare repository.
        raise _Uncertain
    # Git does not look beyond a file system.
    return (os.stat(place).st_dev, *found)


def _marks(directory: str, agm_home: str, seen: list[str]) -> tuple[object, ...]:
    """The names in *directory* that make it a project or repository, and the repositories' state.

    Empty if there are none.
    """
    names = tuple(
        name
        for name in (".agm", "repo", "worktrees")
        if (path := os.path.join(directory, name)) != agm_home and os.path.isdir(path)
    )
    states = tuple(
        _git_state(path, seen)
        for path in (os.path.join(directory, ".git"), os.path.join(directory, "repo", ".git"))
        if os.path.lexists(path)
    )
    seen.extend(os.path.join(directory, name) for name in names)
    return (names, states) if names or states else ()


def _git_state(git: str, seen: list[str]) -> bytes:
    """Digest what decides git's view of the work tree with the ``.git`` *git*: its validity, root
    and branch.
    """
    link = b"" if os.path.isdir(git) else _read(git)
    target = os.fsdecode(link).removeprefix("gitdir:").strip()
    git_dir = os.path.join(os.path.dirname(git), target) if link else git
    shared = os.path.join(git_dir, "commondir")
    common = (
        os.path.join(git_dir, os.fsdecode(_read(shared)).strip())
        if os.path.exists(shared)
        else git_dir
    )
    head = os.path.join(git_dir, "HEAD")
    seen += (git, head, os.path.join(common, "config"))
    config = _read(os.path.join(common, "config"))
    worktree_config = os.path.join(git_dir, "config.worktree")
    if os.path.exists(worktree_config):
        config += _read(worktree_config)
    owner = os.geteuid()
    if (
        # Another owner's repository is subject to the user's ``safe.directory``.
        any(os.stat(path).st_uid != owner for path in (os.path.dirname(git), git, git_dir))
        or b"[include" in config.lower()
        # The branch is then not in HEAD.
        or os.path.exists(os.path.join(common, "reftable"))
    ):
        raise _Uncertain
    digest = blake2b(digest_size=_CHECKSUM)
    for part in (link, os.fsencode(common), config, _read(head)):
        digest.update(blake2b(part, digest_size=_CHECKSUM).digest())
    complete = all(os.path.isdir(os.path.join(common, name)) for name in ("objects", "refs"))
    digest.update(b"complete" if complete else b"incomplete")
    return digest.digest()
