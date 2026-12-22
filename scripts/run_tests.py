"""Run unittest discovery in spawned workers, scheduling one TestCase class at a time."""

from __future__ import annotations

from collections import deque
from contextlib import redirect_stderr, redirect_stdout
import io
import multiprocessing
from multiprocessing.connection import Connection, wait
import os
import signal
import sys
from time import monotonic
import unittest


def cases(suite: unittest.TestSuite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def worker(pipe: Connection) -> None:
    # Discover in each interpreter: keep unittest's imports, load_tests and
    # actual case instances (including non-picklable async contexts) intact.
    groups = {}
    for test in cases(unittest.defaultTestLoader.discover("tests")):
        groups.setdefault(type(test), []).append(test)
    units = list(groups.values())
    pipe.send([(f"{cls.__module__}.{cls.__qualname__}", [t.id() for t in tests])
               for cls, tests in groups.items()])

    for index in iter(pipe.recv, None):
        start = monotonic()
        output = io.StringIO()
        # unittest also mirrors captured streams locally on failure. Send
        # only its complete, formatted report to avoid interleaved copies.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            runner = unittest.TextTestRunner(stream=output, verbosity=0, buffer=True)
            result = runner.run(unittest.TestSuite(units[index]))
        failures = len(result.errors) + len(result.failures) + len(result.unexpectedSuccesses)
        pipe.send((result.testsRun, len(result.skipped), failures, monotonic() - start,
                   "" if result.wasSuccessful() else output.getvalue()))


def available_cpus() -> int:
    if hasattr(os, "process_cpu_count"):
        return os.process_cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def main() -> int:
    jobs = int(os.environ.get("JOBS") or available_cpus())
    if jobs < 1:
        sys.exit("JOBS must be positive")
    start = monotonic()
    next_report = start + 15
    ctx = multiprocessing.get_context("spawn")
    processes = {}
    active = {}
    manifest = None
    pending = deque()
    durations = []
    discovered = ran = skipped = failed = 0
    incomplete = False
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, signal.default_int_handler)
    print(f"Discovering tests in {jobs} workers", flush=True)
    try:
        for _ in range(jobs):
            pipe, child = ctx.Pipe()
            process = ctx.Process(target=worker, args=(child,))
            processes[pipe] = process
            active[pipe] = None
            process.start()
            child.close()

        # The parent owns the shared queue. One in-flight job per pipe
        # identifies a lost class even if its worker exits without a result.
        while active:
            ready = wait(active, timeout=max(0, next_report - monotonic()))
            if monotonic() >= next_report:
                running = ["discovery" if i is None else manifest[i][0] for i in active.values()]
                print("Still running: " + ", ".join(running), flush=True)
                next_report = monotonic() + 15
            for pipe in ready:
                index = active[pipe]
                try:
                    message = pipe.recv()
                    if index is None:
                        if manifest is None:
                            manifest = message
                            pending.extend(range(len(manifest)))
                            discovered = sum(len(ids) for _, ids in manifest)
                            print(f"Discovered {discovered} tests in {len(manifest)} classes", flush=True)
                        elif message != manifest:
                            raise RuntimeError("Workers discovered different tests")
                    else:
                        name, ids = manifest[index]
                        count, skips, failures, elapsed, output = message
                        ran += count
                        skipped += skips
                        failed += failures
                        durations.append((elapsed, name))
                        if output:
                            print(output, end="", flush=True)
                        if count != len(ids):
                            incomplete = True
                            print(f"{name}: expected {len(ids)} tests, ran {count}", flush=True)
                    if pending:
                        active[pipe] = pending.popleft()
                        pipe.send(active[pipe])
                    else:
                        pipe.send(None)
                        del active[pipe]
                except (EOFError, OSError) as error:
                    index = active[pipe]
                    name = "discovery" if index is None else manifest[index][0]
                    raise RuntimeError(f"Lost worker {processes[pipe].pid} during {name}") from error

        for process in processes.values():
            process.join()
            if process.exitcode:
                raise RuntimeError(f"Test worker {process.pid} exited with {process.exitcode}")
    except (KeyboardInterrupt, RuntimeError) as error:
        print(str(error) or "Interrupted", flush=True)
        incomplete = True
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, signal.SIG_IGN)
        for pipe, process in processes.items():
            pipe.close()
            if process.is_alive():
                process.kill()
        for process in processes.values():
            if process.pid is not None:
                process.join()

    ok = not incomplete and discovered > 0 and ran == discovered and failed == 0
    print(f"{'OK' if ok else 'FAILED'} discovered={discovered} ran={ran} skipped={skipped} failed={failed} "
          f"wall={monotonic() - start:.2f}s")
    for elapsed, name in sorted(durations, reverse=True)[:5]:
        print(f"  {elapsed:6.2f}s  {name}")
    return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
