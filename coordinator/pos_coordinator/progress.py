"""Progress of long command-line runs (rebuild-derived): something visibly happens.

On a terminal one status line is rewritten in place about once a second, like apt:

    ==> Deleting derived rows: offer (1,021,334 rows) … 41 s
    [ 38%] derived 180,412 of 470,874 pages · 412/s · about 12 min left

Without a terminal (a log, `docker exec` without -t) a plain line is written every
30 seconds instead. Output goes to stderr, so a command's result on stdout (the
rebuild's JSON report) stays clean.
"""

import sys
import time
from typing import TextIO


def _duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds // 3600} h {round(seconds % 3600 / 60)} min"


class Progress:
    def __init__(self, stream: TextIO | None = None, interval_s: float | None = None):
        self.stream = stream if stream is not None else sys.stderr
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interval_s = interval_s if interval_s is not None else (1.0 if self.tty else 30.0)
        self._started = self._step_started = time.monotonic()
        self._last = 0.0
        self._open_line = False

    def _write(self, text: str, final: bool) -> None:
        if self.tty:
            self.stream.write("\r\033[K" + text + ("\n" if final else ""))
            self._open_line = not final
        else:
            self.stream.write(text + "\n")
        self.stream.flush()

    def step(self, text: str) -> None:
        """A new phase, on its own line."""
        if self._open_line:
            self.stream.write("\n")
            self._open_line = False
        self._step_started = time.monotonic()
        self._write(f"==> {text}", final=True)

    def step_done(self, text: str = "done") -> None:
        self._write(f"    {text} ({_duration(time.monotonic() - self._step_started)})", final=True)

    def update(self, done: int, total: int | None, what: str, force: bool = False) -> None:
        """Count `done` of `total` (None: unknown); written at most every interval."""
        now = time.monotonic()
        if not force and now - self._last < self.interval_s:
            return
        self._last = now
        elapsed = now - self._step_started
        rate = done / elapsed if elapsed > 0 else 0.0
        parts = []
        if total:
            pct = min(100, int(done * 100 / total))
            parts.append(f"[{pct:3d}%] {what} {done:,} of {total:,}")
        else:
            parts.append(f"{what} {done:,}")
        if rate > 0:
            parts.append(f"{rate:,.0f}/s")
            if total and done < total:
                parts.append(f"about {_duration((total - done) / rate)} left")
        parts.append(f"{_duration(elapsed)} so far")
        self._write(" · ".join(parts), final=False)

    def finish(self, text: str) -> None:
        self.step(f"{text} (total {_duration(time.monotonic() - self._started)})")
