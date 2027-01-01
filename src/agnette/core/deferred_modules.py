"""Library modules that are loaded when first used instead of when first imported.

The libraries of every run import whole tool sets that only rare paths call: ``dataclasses``
needs ``inspect`` and the parser behind it, for one. :func:`defer_modules` puts a stand-in
for such a module in ``sys.modules``, which each ``import`` of it then finds. Taking anything
from the stand-in turns it into the module itself.
"""

from __future__ import annotations

import sys
from _thread import RLock
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from types import ModuleType

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from importlib.abc import Loader

#: What the libraries of a program run import and a typical one leaves unused. Each is a
#: plain module of the standard library, whose own imports never lead back to it.
RARELY_USED = (
    "_colorize",
    "argparse",
    "bz2",
    "copy",
    "csv",
    "difflib",
    "dis",
    "fnmatch",
    "hmac",
    "inspect",
    "linecache",
    "locale",
    "lzma",
    "platform",
    "queue",
    "secrets",
    "selectors",
    "shlex",
    "shutil",
    "subprocess",
    "tempfile",
    "textwrap",
    "tokenize",
    "traceback",
)


class _DeferredModule(ModuleType):
    """A module whose body has not run. Python asks it only for names it does not have yet."""

    _deferral_loader: Loader
    _deferral_lock: RLock
    _deferral_over: bool

    def __getattr__(self, name: str) -> object:
        with self._deferral_lock:
            # Another thread may have loaded it meanwhile, or its own body be asking.
            if not self._deferral_over:
                self._deferral_over = True
                try:
                    self._deferral_loader.exec_module(self)
                except BaseException:
                    self._deferral_over = False
                    raise
                _become_plain(self)
        value: object = ModuleType.__getattribute__(self, name)
        return value


def _become_plain(module: ModuleType) -> None:
    module.__class__ = ModuleType


def defer_modules(names: Iterable[str]) -> None:
    """Defer loading those of the modules *names* that are not loaded yet.

    A module that is built in, absent or a package is left alone.
    """
    for name in names:
        if name in sys.modules:
            continue
        spec = PathFinder.find_spec(name)
        if spec is None or spec.loader is None or spec.submodule_search_locations is not None:
            continue
        module = module_from_spec(spec)
        module.__class__ = _DeferredModule
        assert isinstance(module, _DeferredModule)
        module._deferral_loader = spec.loader
        module._deferral_lock = RLock()
        module._deferral_over = False
        sys.modules[name] = module
