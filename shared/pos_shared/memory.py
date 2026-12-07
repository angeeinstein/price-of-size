"""Giving memory back to the system after a busy phase.

CPython frees objects into glibc's allocator, which keeps freed memory per thread
arena instead of returning it to the system: after a burst of work (pages parsed in
worker threads, a model run) a process stays at its peak size while idle. trim()
runs the garbage collector and asks glibc to return what it holds (malloc_trim);
MALLOC_ARENA_MAX=2 in the images keeps the number of arenas small to begin with.
"""

import ctypes
import ctypes.util
import gc
import logging
import os

log = logging.getLogger(__name__)

_libc = None
_checked = False


def _malloc_trim():
    global _libc, _checked
    if not _checked:
        _checked = True
        name = ctypes.util.find_library("c")
        try:
            lib = ctypes.CDLL(name) if name else None
            _libc = lib if lib is not None and hasattr(lib, "malloc_trim") else None
        except OSError:
            _libc = None  # not glibc (musl, macOS): gc alone
    return _libc


def trim() -> None:
    """Collect garbage and return free heap memory to the system (glibc only)."""
    gc.collect()
    libc = _malloc_trim()
    if libc is not None:
        try:
            libc.malloc_trim(0)
        except Exception:  # noqa: BLE001 - best effort
            log.debug("malloc_trim failed", exc_info=True)


def rss_bytes() -> int | None:
    """This process's resident memory (Linux), for logs and the status page."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None
