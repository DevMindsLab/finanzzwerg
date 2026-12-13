"""Test stand-in for the regex guard's child: a compile that is CPU-bound and needs almost no memory.

The pathological patterns in test_rule_engine die on the child's address-space
limit long before they use two seconds of CPU, so they cannot show that the
CPU limit works. This module replaces `regex.compile` inside a spawned child
that otherwise runs the guard's real `_compile_in_child`, limits and handler
included. Spawned children import their target by name, hence a module of its
own under tests/ (which is on sys.path for the suite and its children).
"""
from __future__ import annotations

import time

BUSY_CPU_SECONDS = 3.4  # past the guard's hard CPU limit


def busy_compile(pattern: str, flags: int = 0):
    end = time.process_time() + BUSY_CPU_SECONDS
    while time.process_time() < end:
        pass
    return pattern


def cpu_bound_child(pattern: str, conn) -> None:
    import regex

    regex.compile = busy_compile
    from app.services.regex_guard import _compile_in_child

    _compile_in_child(pattern, conn)
