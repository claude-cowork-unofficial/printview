"""Keeps this process small. Python and numpy free memory, but the C library likes to hold on to it for later;
on a Pi that also slices, runs a desktop and more, it's better handed back."""
import ctypes
import logging

log = logging.getLogger("mem")
try:
    _libc = ctypes.CDLL("libc.so.6")
    _libc.malloc_trim.argtypes = [ctypes.c_size_t]
except (OSError, AttributeError):       # Windows, or a system without glibc
    _libc = None


def tune():
    """At the start, before any threads: at most two memory pools instead of eight per core."""
    if _libc:
        try:
            _libc.mallopt(-8, 2)        # M_ARENA_MAX
        except Exception:  # noqa: BLE001
            pass


def trim():
    """Give freed memory back to the system now. Takes a few milliseconds."""
    if _libc:
        try:
            _libc.malloc_trim(0)
        except Exception:  # noqa: BLE001
            pass
