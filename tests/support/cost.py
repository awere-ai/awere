"""The cost of some work in units that do not change with the machine's load.

A timing test that compares seconds with a fixed limit fails on a busy machine: the
clock counts the time other processes hold the CPU, and even the CPU time of the work
grows when a core is shared with its hyperthread sibling, runs at a lower frequency or
is an efficiency core. `relative_cost` divides the CPU time of the work by that of a
plain Python pass over a mebibyte measured just before and just after it in the same
thread, which slows down with the work.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

_TEXT = "ax" * (1 << 19)
_TABLE = {"a": 1, "x": 2}


def _unit() -> float:
    """The CPU time of one pass over a mebibyte of text, a dictionary lookup a
    character (16 to 50 ms on the reference machine)."""
    started = time.thread_time()
    total = 0
    for char in _TEXT:
        total += _TABLE[char]
    return time.thread_time() - started


def relative_cost(work: Callable[[], object]) -> float:
    """The CPU time of `work` in units of a plain Python pass over a mebibyte; the
    garbage collector is off meanwhile (a collection of other tests' objects is no
    cost of the work)."""
    gc.collect()
    gc.disable()
    try:
        before = _unit()
        started = time.thread_time()
        work()
        spent = time.thread_time() - started
        after = _unit()
    finally:
        gc.enable()
    return spent / ((before + after) / 2)
