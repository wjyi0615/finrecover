"""Bounded POSIX process execution for backup operations."""

import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO


class OperationError(Exception):
    """Only fixed, public diagnostics belong here."""


class ToolTimeout(OperationError):
    """The external process exceeded its deadline."""


def run_tool(
    command: list[str],
    env: dict[str, str],
    cwd: Path,
    timeout: float,
    stage: str,
    lock_fd: int | None = None,
    output_limit: int = 4 * 1024 * 1024,
    *,
    stdin_file: BinaryIO | None = None,
    stdout_chunk: Callable[[bytes], None] | None = None,
) -> bytes:
    """Bound captured output. An optional separately bounded sink receives stdout chunks."""
    try:
        process = subprocess.Popen(
            command,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL if stdin_file is None else stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=() if lock_fd is None else (lock_fd,),
        )
    except OSError:
        # The program name is fixed by FinRecover, never user input, so it is safe to show.
        name = Path(command[0]).name
        raise OperationError(
            f"{stage}: cannot start {name}. Install it and make sure it is on PATH."
        ) from None
    output = bytearray()
    total = 0
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ToolTimeout(
                        f"{stage}: timed out; operation was not confirmed successful."
                    )
                for key, _ in selector.select(min(remaining, 0.2)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stdout and stdout_chunk is not None:
                        stdout_chunk(chunk)
                        continue
                    total += len(chunk)
                    if total > output_limit:
                        raise OperationError(f"{stage}: tool output exceeded the safety limit.")
                    if key.fileobj is process.stdout:
                        output.extend(chunk)
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ToolTimeout(
                    f"{stage}: timed out; operation was not confirmed successful."
                ) from None
        if code != 0:
            cause = "terminated by signal" if code < 0 else f"exited with code {code}"
            raise OperationError(
                f"{stage}: {cause}; check credentials, connectivity and tool compatibility. "
                "Raw tool diagnostics are suppressed."
            )
        return bytes(output)
    finally:
        # Also kill descendants holding pipes/locks after the group leader exits.
        with suppress(ProcessLookupError):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except PermissionError:
                # On macOS a group leader exiting during stream rejection can
                # briefly give EPERM before waitpid sees it. Reap if possible,
                # then signal remaining descendants. A real denial propagates.
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=0.25)
                os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()
        process.stderr.close()
