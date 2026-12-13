"""
Compile-cost guard for user-supplied regex patterns.

The `regex` timeout bounds *matching* only. Compiling a pattern with nested
bounded repeats can run for minutes or take hundreds of megabytes, so a pattern
is compiled in a spawned child with an address-space limit and only accepted
when it stays inside the time and memory budget. Nothing is compiled in the
worker process itself.

The spawned child re-imports this module, so the module must not import the
rest of the app; `regex` is imported inside the child only after its
address-space limit is in place.
"""

import logging
import multiprocessing
from multiprocessing.connection import Connection

logger = logging.getLogger(__name__)

# Budgets for compiling one pattern, measured in the child.
COMPILE_TIME_BUDGET_SECONDS = 2.0
COMPILE_MEMORY_BUDGET_MB = 128
# Wall-clock cap for the whole check in the parent: start-up of the child plus
# the compile budget.
GUARD_TIMEOUT_SECONDS = 3.0
# Address space of the child. A compile that needs more fails with MemoryError
# there instead of taking the worker's memory.
CHILD_ADDRESS_SPACE_BYTES = 256 * 1024 * 1024


class PatternTooComplex(ValueError):
    """The pattern compiles in principle but exceeds the compile time or memory budget."""


def ensure_compilable(pattern: str) -> None:
    """Compile ``pattern`` with IGNORECASE in a spawned, resource-limited child.

    Raises ValueError("pattern is not a valid regular expression: ...") for a
    syntax error and PatternTooComplex when the compile exceeds its budget or
    the child fails.
    """
    ctx = multiprocessing.get_context("spawn")  # never fork: called from threadpool threads
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_compile_in_child, args=(pattern, child_conn), daemon=True)
    try:
        process.start()
        child_conn.close()  # otherwise a dead child would look like a silent one
        try:
            report = parent_conn.recv() if parent_conn.poll(GUARD_TIMEOUT_SECONDS) else ("timeout",)
        except EOFError:
            report = ("died",)
    except OSError as exc:  # e.g. the child could not be started: fail closed like for a dead child
        report = ("failure", f"{type(exc).__name__}: {exc}")
    finally:
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
                process.join(1.0)
                if process.is_alive():
                    process.kill()
            process.join()
        parent_conn.close()
        child_conn.close()
    _judge(report, pattern)


def _judge(report: tuple, pattern: str) -> None:
    status, *details = report
    if status == "syntax_error":
        raise ValueError(f"pattern is not a valid regular expression: {details[0]}")
    if status == "ok":
        duration, peak_mb = details
        if duration <= COMPILE_TIME_BUDGET_SECONDS and peak_mb <= COMPILE_MEMORY_BUDGET_MB:
            return
    logger.warning("Regex %r rejected as too complex: %s", pattern, _reason(report))
    raise PatternTooComplex("Pattern is too complex to compile.")


def _reason(report: tuple) -> str:
    status, *details = report
    if status == "ok":
        return (
            f"compiling took {details[0]:.2f}s and {details[1]:.0f} MB "
            f"(budget {COMPILE_TIME_BUDGET_SECONDS}s, {COMPILE_MEMORY_BUDGET_MB} MB)"
        )
    if status == "failure":
        return f"the compile process failed: {details[0]}"
    if status == "timeout":
        return f"no result within {GUARD_TIMEOUT_SECONDS}s"
    return "the compile process died without a report"


def _compile_in_child(pattern: str, conn: Connection) -> None:
    """Body of the spawned child: stdlib and `regex` only, limit first."""
    import resource
    import time

    resource.setrlimit(resource.RLIMIT_AS, (CHILD_ADDRESS_SPACE_BYTES, CHILD_ADDRESS_SPACE_BYTES))
    import regex  # after the limit is in place

    started = time.monotonic()
    try:
        regex.compile(pattern, regex.IGNORECASE)
    except regex.error as exc:
        conn.send(("syntax_error", str(exc)))
    except MemoryError:
        conn.send(("failure", "MemoryError"))
    except Exception as exc:  # RecursionError, OverflowError, ...: not a pattern to store either
        conn.send(("failure", type(exc).__name__))
    else:
        conn.send(("ok", time.monotonic() - started, _peak_rss_mb()))
    finally:
        conn.close()


def _peak_rss_mb() -> float:
    """Peak RSS of this process in MB.

    Linux folds the parent's RSS at exec time into a spawned child's ru_maxrss,
    so that would report the worker's size instead of the compile's; VmHWM
    covers this image only.
    """
    import resource
    import sys

    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) / 1024  # kB
    except OSError:
        pass
    maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KiB elsewhere
    return maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
