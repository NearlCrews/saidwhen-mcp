"""POSIX subprocess execution with hard time and combined-output ceilings."""

from __future__ import annotations

import contextlib
import math
import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import BinaryIO, Final, cast

_READ_SIZE: Final = 64 * 1024
# Parent variables a child tool may need to locate programs, the user's home
# and temporary directories, and its locale. Everything else stays behind:
# the parent environment holds API keys and every value loaded from dotenv
# files, which no helper executable needs.
_CHILD_ENV_NAMES: Final = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "SHELL",
        "LANG",
        "TZ",
        "__CF_USER_TEXT_ENCODING",
    }
)
_CHILD_ENV_PREFIXES: Final = ("LC_",)


class ProcessOutputLimitError(RuntimeError):
    """A child exceeded its combined stdout/stderr byte budget."""


class ProcessTimeoutError(TimeoutError):
    """A child exceeded its wall-clock deadline."""


@dataclass(slots=True, frozen=True)
class ProcessResult:
    """Bounded subprocess result with byte-oriented output."""

    args: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes


def _signal_group(process: subprocess.Popen[bytes], signum: signal.Signals) -> bool:
    """Signal the child's whole process group; ``False`` when no member is left."""
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        return False
    except OSError:
        # macOS refuses a group whose only member is an unreaped zombie.
        with contextlib.suppress(OSError):
            process.send_signal(signum)
    return True


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    """Stop the child's process group: SIGTERM, up to one second, then SIGKILL.

    The child itself may already have exited while a process it started still
    runs, so the group is signalled either way. A group keeps its number for
    as long as it has a member, but once it is empty and the child is reaped
    the number could be reused. Both signals are therefore sent without delay,
    and the second only when the first found somebody.
    """
    if not _signal_group(process, signal.SIGTERM):
        return
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=1)
    _signal_group(process, signal.SIGKILL)
    # SIGKILL should make this wait short. It is still time-bounded so a
    # kernel/filesystem anomaly cannot hang sync.
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=1)


def _validate_run_arguments(argv: list[str], timeout: float, max_output_bytes: int) -> None:
    """Reject malformed ``run`` arguments before any process starts."""
    if not argv or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv):
        raise ValueError("argv must contain non-NUL strings")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive finite number")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    if (
        isinstance(max_output_bytes, bool)
        or not isinstance(max_output_bytes, int)
        or max_output_bytes < 0
    ):
        raise ValueError("max_output_bytes must be a non-negative integer")


def minimal_child_env() -> dict[str, str]:
    """Return the allowlisted subset of this process's environment."""
    return {
        name: value
        for name, value in os.environ.items()
        if name in _CHILD_ENV_NAMES or name.startswith(_CHILD_ENV_PREFIXES)
    }


class _OutputPump:
    """Drain stdout/stderr nonblockingly while enforcing one combined byte cap."""

    def __init__(self, selector: selectors.BaseSelector, max_output_bytes: int) -> None:
        self.selector = selector
        self.max_output_bytes = max_output_bytes
        self.stdout = bytearray()
        self.stderr = bytearray()

    def register(self, process: subprocess.Popen[bytes]) -> None:
        process_stdout = process.stdout
        process_stderr = process.stderr
        if process_stdout is None or process_stderr is None:  # pragma: no cover
            raise RuntimeError("subprocess output pipes were not created")
        os.set_blocking(process_stdout.fileno(), False)
        os.set_blocking(process_stderr.fileno(), False)
        self.selector.register(process_stdout, selectors.EVENT_READ, self.stdout)
        self.selector.register(process_stderr, selectors.EVENT_READ, self.stderr)

    def read(self, key: selectors.SelectorKey) -> None:
        key_stream = cast(BinaryIO, key.fileobj)
        target = key.data
        try:
            bytes_left = self.max_output_bytes - len(self.stdout) - len(self.stderr)
            chunk = os.read(key_stream.fileno(), min(_READ_SIZE, bytes_left + 1))
        except BlockingIOError:
            return
        if not chunk:
            self.selector.unregister(key_stream)
            key_stream.close()
            return
        target.extend(chunk)
        if len(self.stdout) + len(self.stderr) > self.max_output_bytes:
            raise ProcessOutputLimitError("subprocess exceeded its combined output byte limit")


def run(argv: list[str], *, timeout: float, max_output_bytes: int) -> ProcessResult:
    """Run ``argv`` while incrementally draining and bounding both outputs.

    The child gets no stdin and sees only :func:`minimal_child_env`.
    """
    _validate_run_arguments(argv, timeout, max_output_bytes)

    process = subprocess.Popen(
        argv,
        env=minimal_child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    selector = selectors.DefaultSelector()
    output = _OutputPump(selector, max_output_bytes)
    deadline = time.monotonic() + timeout
    try:
        output.register(process)

        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProcessTimeoutError("subprocess exceeded its timeout")
            events = selector.select(min(remaining, 0.25))
            if not events and process.poll() is not None:
                # One final nonblocking pass drains pipe data written just
                # before child exit; subsequent EOF events unregister them.
                events = selector.select(0)
            for key, _mask in events:
                output.read(key)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProcessTimeoutError("subprocess exceeded its timeout")
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as error:
            raise ProcessTimeoutError("subprocess exceeded its timeout") from error
        return ProcessResult(tuple(argv), returncode, bytes(output.stdout), bytes(output.stderr))
    except BaseException:
        _stop_process(process)
        raise
    finally:
        selector.close()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()
