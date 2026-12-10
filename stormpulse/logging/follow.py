"""One long-lived subprocess, read a batch of lines at a time and never ahead.

The caller takes what it will ship; the rest waits in the pipe, where a full
buffer blocks the writer. Nothing here knows what the lines mean.
"""

from __future__ import annotations

import os
import select
import subprocess
import time


class FollowPipe:
    """A running command whose stdout is drained on demand, line by line."""

    _CHUNK_BYTES = 65536
    # Once a read holds lines it waits only this long for more of the burst.
    _SETTLE_SECONDS = 0.05
    _EXIT_WAIT_SECONDS = 1.0
    _TERMINATE_GRACE_SECONDS = 3.0

    def __init__(self, argv: list[str]) -> None:
        """Start ``argv``; ``FileNotFoundError`` or ``OSError`` when it cannot."""
        self._proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            shell=False,
        )
        assert self._proc.stdout is not None
        self._fd = self._proc.stdout.fileno()
        os.set_blocking(self._fd, False)
        self._buffer = b""
        self._ended = False

    def lines(self, max_lines: int, wait: float) -> list[str]:
        """Up to ``max_lines`` complete lines; waits ``wait`` for the first only."""
        out: list[str] = []
        deadline = time.monotonic() + wait
        while True:
            while b"\n" in self._buffer and len(out) < max_lines:
                line, _, self._buffer = self._buffer.partition(b"\n")
                out.append(line.decode("utf-8", errors="replace"))
            if len(out) >= max_lines or self._ended:
                return out
            remaining = self._SETTLE_SECONDS if out else deadline - time.monotonic()
            if not self._fill(remaining):
                return out

    def _fill(self, remaining: float) -> bool:
        """Read one chunk within ``remaining``; False when nothing came."""
        try:
            ready = remaining > 0 and select.select([self._fd], [], [], remaining)[0]
            if not ready:
                return False
            chunk = os.read(self._fd, self._CHUNK_BYTES)
        except BlockingIOError:
            return True
        except (OSError, ValueError):
            self._ended = True
            return False
        if not chunk:
            self._ended = True
            return False
        self._buffer += chunk
        return True

    def buffered_bytes(self) -> int:
        return len(self._buffer)

    @property
    def ended(self) -> bool:
        """True once the output closed or could not be read: nothing more will come."""
        return self._ended

    def exit_code(self) -> int | None:
        """The exit code if the command has exited on its own, else None.

        Output closes a moment before the exit can be collected, so an ended
        stream waits up to a second for it.
        """
        if not self._ended:
            return self._proc.poll()
        try:
            return self._proc.wait(timeout=self._EXIT_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            return None

    def close(self) -> None:
        """End the command and reap it; safe to call twice."""
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=self._TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        if self._proc.stdout is not None and not self._proc.stdout.closed:
            self._proc.stdout.close()
        self._ended = True
