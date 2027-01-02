"""Signal primitives: waits that take signals only while blocked, and held-signal sections.

A handler that raises can skip cleanup: between any two bytecodes, and under ``sys.monitoring``
(e.g. branch coverage) CPython even unwinds the frame of a branch whose callback ran the handler
without running that frame's ``finally`` blocks or class ``__exit__``. Code that changes the
owner of an OS resource therefore runs with signals held, and cleanup that must survive a
skipped frame is owned by a generator, which finalization still runs.

Only the signals with a Python handler are held (:func:`handled_signals`): no Python code runs
for the others, so holding them would add no atomicity and only take away the user's fallback
(e.g. Ctrl-\\ or Ctrl-Z). A held section must not run foreign code or block (but on a SIGKILLed
child), as no handler can interrupt it.
"""

from __future__ import annotations

import functools
import math
import os
import select
import signal
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager

__all__ = [
    "SignalMask",
    "SignalWakeup",
    "handled_signals",
    "held_signals",
    "signal_wakeup",
    "start_signal_free",
]

SignalMask = set[int | signal.Signals]
_DRAIN_CHUNK = 512

# What ``valid_signals`` makes anew on each call; a platform's never change.
_VALID_SIGNALS = signal.valid_signals()


def handled_signals() -> SignalMask:
    """The signals that now have a Python handler: the only ones whose delivery runs Python code.

    A section holding them does not cover a handler installed inside it for another signal.
    """
    return {number for number in _VALID_SIGNALS if callable(signal.getsignal(number))}


@contextmanager
def held_signals(numbers: Iterable[int] | None = None) -> Iterator[SignalMask]:
    """Block *numbers* (default: :func:`handled_signals`) in the calling thread.

    Yields the previous mask, restored on exit. A blocked signal stays pending and is delivered
    when the mask is restored. Python runs pending handlers as ``pthread_sigmask`` returns, so
    one may raise just after the block or the restore; the mask is restored regardless.
    """
    held = handled_signals() if numbers is None else numbers
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, held)
        yield previous
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def start_signal_free(thread: threading.Thread) -> None:
    """Start *thread* with the handled signals held, so that it never takes one.

    A signal the kernel delivers to another thread still runs its Python handler in the main
    thread, even where that holds it. The caller's mask is restored after the start, which may
    run a pending handler.
    """
    with held_signals():
        thread.start()


class SignalWakeup:
    """A wait's signal discipline: the handled signals are held except inside :meth:`unheld`.

    A raising handler therefore raises only from a blocking call, and the rest of the wait
    (reads, reaping, releases) is atomic, as long as no other thread takes the signal (the mask
    is per thread; Python runs every handler in the main thread). The wait must therefore run
    any blocking call or foreign code (callbacks, I/O that can stall) through :meth:`unheld`.

    Python runs signal handlers only between bytecodes, so a signal landing after the unhold
    but before ``poll`` enters the kernel would leave ``poll`` blocked, handler pending. The
    signal's C handler also writes to a self-pipe (``signal.set_wakeup_fd``); :meth:`poll` also
    waits on :attr:`fd`, so such a poll returns, after which Python-level handlers run (a
    raising one propagates). A handler that does not raise leaves the wait to resume.

    Bytes the pipe receives are forwarded to the wakeup fd that was installed before (e.g.
    an event loop's). Only the main thread can install a wakeup fd: elsewhere :attr:`fd` is
    ``None`` and the poll behaves as without it. Made only by :func:`signal_wakeup`.
    """

    def __init__(self, unheld: SignalMask, held: SignalMask) -> None:
        self.fd: int | None = None
        self._unheld = unheld
        self._held = held
        self._write_fd = -1
        self._previous = -1

    def _install(self) -> None:
        read_fd, self._write_fd = os.pipe()
        self.fd = read_fd
        try:
            os.set_blocking(read_fd, False)
            os.set_blocking(self._write_fd, False)
            self._previous = signal.set_wakeup_fd(self._write_fd, warn_on_full_buffer=False)
        except BaseException:
            self._close()
            raise

    def _uninstall(self) -> None:
        """Restore the previous wakeup fd, forward what is left, and close the pipe."""
        if self.fd is None:
            return
        try:
            signal.set_wakeup_fd(self._previous)
            self._drain()
        finally:
            self._close()

    def unheld[R](self, call: Callable[[], R]) -> R:
        """Run the blocking *call* with the signals the wait holds unheld; held again after.

        Branch-free, so no monitoring callback can unwind it past the re-hold.
        """
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, self._unheld)
            return call()
        finally:
            signal.pthread_sigmask(signal.SIG_BLOCK, self._held)

    def poll(self, poller: select.poll, deadline: float | None = None) -> list[int] | None:
        """Poll *poller* and the pipe until *deadline* (``time.monotonic``, ``None``: none).

        Returns the ready fds other than the pipe (none after a signal), or ``None`` once
        *deadline* has passed. *poller* is left with the fds it had.
        """
        timeout = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            timeout = math.ceil(remaining * 1000)
        if self.fd is not None:
            poller.register(self.fd, select.POLLIN)
        try:
            polled = self.unheld(functools.partial(poller.poll, timeout))
        finally:
            if self.fd is not None:
                poller.unregister(self.fd)
        return [fd for fd, _ in polled if not self._consume(fd)]

    def _consume(self, fd: int) -> bool:
        """Drain the pipe if *fd* is it; whether it was."""
        if fd != self.fd:
            return False
        self._drain()
        return True

    def _drain(self) -> None:
        assert self.fd is not None
        while True:
            try:
                data = os.read(self.fd, _DRAIN_CHUNK)
            except BlockingIOError:
                return
            if self._previous >= 0:
                try:
                    os.write(self._previous, data)
                except OSError:
                    # A full or closed pipe of the previous owner must not break this wait.
                    pass

    def _close(self) -> None:
        assert self.fd is not None
        try:
            os.close(self.fd)
        finally:
            os.close(self._write_fd)
            self.fd = None


@contextmanager
def signal_wakeup() -> Iterator[SignalWakeup]:
    """Hold the handled signals for the block but inside its :class:`SignalWakeup`'s ``unheld``.

    The block's own code, the wakeup's release included, is atomic: no handler runs in it. The
    block must not block or run foreign code (callbacks, writes that can stall) but through
    ``unheld``, or no signal can interrupt it. Nothing persists past the block, so enter it only
    after any ``os.fork``; a forked child must enter its own. The wakeup pipe is installed in
    the main thread only.
    """
    held = handled_signals()
    with held_signals(held) as unheld:
        wakeup = SignalWakeup(unheld, held)
        if threading.current_thread() is threading.main_thread():
            wakeup._install()
        try:
            yield wakeup
        finally:
            wakeup._uninstall()
