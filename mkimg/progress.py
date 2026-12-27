"""Build-only terminal display. Never route captured or image bytes through it."""
import os
import shutil
import sys
import tempfile
import threading
import time


_LABELS = {
    "prepare": "Install packages and prepare rootfs",
    "staged": "Staged hooks",
    "layout": "Size image and write partition table",
    "mount": "Format and mount volumes",
    "transfer": "Copy root filesystem",
    "mounted": "Mounted hooks",
    "configure": "Configure boot and fstab",
    "configured": "Configured hooks",
    "release": "Unmount and detach volumes",
    "publish": "Publish image",
    "cleanup": "Clean workspace",
}


def _clean(text):
    return "".join(ch if ch.isprintable() else " " for ch in text)


def _clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


class Progress:
    def __init__(self, name, mode, total=0):
        self.total = total
        self.name = _clean(name)
        self.stream = sys.stderr
        self.live = (
            mode == "auto" and self.stream.isatty() and os.getenv("TERM") != "dumb"
        )
        self.color = self.live and "NO_COLOR" not in os.environ
        self.steps = ()
        self.command = ""
        self.log = self.thread = None
        self.stop = threading.Event()
        self.lines = 0

    def __enter__(self):
        self.begin = time.monotonic()
        if not self.live:
            self._write(f"[+] Building {self.name}\n")
        return self

    def start(self, ctx):
        # Enter the runtime's private mount namespace before starting threads.
        if self.live:
            self.log = tempfile.TemporaryFile(dir=ctx.run_dir)
            ctx.progress = self
            self.thread = threading.Thread(target=self._refresh, daemon=True)
            self.thread.start()

    def step(self, key):
        now = time.monotonic()
        label = _LABELS.get(key, key)
        self.command = ""
        self.steps += ((label, now),)
        if not self.live:
            if len(self.steps) > 1:
                self._write(
                    f"#{len(self.steps)-1} DONE {_clock(now-self.steps[-2][1])}\n"
                )
            self._write(f"#{len(self.steps)} {label}\n")

    def _write(self, text):
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, UnicodeError):
            self.stop.set()

    def _refresh(self):
        while not self.stop.wait(0.15):
            self._draw(None)

    def _draw(self, result):
        now = time.monotonic()
        steps = self.steps
        size = shutil.get_terminal_size((80, 24))
        width = max(1, size.columns - 2)
        rows = []

        def row(text, style="0", right=""):
            if right and width > len(right) + 4:
                text = text[: width - len(right) - 1].ljust(width - len(right)) + right
            text = text[:width]
            rows.append(f"\033[{style}m{text}\033[0m" if self.color else text)

        status = result or "BUILDING"
        row(
            f"[+] {status}  {self.name}",
            "1;31" if result == "ERROR" else "1;36",
            _clock(now - self.begin),
        )
        if self.total and width >= 32 and size.lines >= 8:
            done = len(steps) if result == "DONE" else max(0, len(steps) - 1)
            length = min(42, width - 22)
            filled = length * done // self.total
            blocks = "━" if (self.stream.encoding or "").lower() == "utf-8" else "="
            row(
                "    " + blocks * filled + "·" * (length - filled)
                if blocks == "━"
                else "    " + blocks * filled + "-" * (length - filled),
                "36",
                f"{done}/{self.total} stages",
            )
        for i, (label, start) in enumerate(steps):
            last = i == len(steps) - 1
            end = now if last else steps[i + 1][1]
            state = (result or "|/-\\"[int(now * 6) % 4]) if last else "DONE"
            style = {"DONE": "32", "ERROR": "1;31"}.get(state, "1;33")
            row(f" {state:>5}  [{i+1:02}] {label}", style, _clock(end - start))
        if result != "DONE" and self.log is not None and (result or self.command):
            if self.command:
                row("    > " + _clean(self.command), "36")
            fd = self.log.fileno()
            data = os.pread(fd, 8192, max(0, os.fstat(fd).st_size - 8192))
            limit = max(1, min(size.lines - 5, 10 if result else 4))
            for line in data.decode("utf-8", "replace").splitlines()[-limit:]:
                row("    | " + _clean(line), "2")
        if len(rows) >= size.lines:
            rows = rows[:1] + rows[-max(1, size.lines - 2) :]
        rewind = f"\033[{self.lines}A" if self.lines else ""
        self._write(
            rewind
            + "\r"
            + "".join("\033[2K" + line + "\r\n" for line in rows)
            + "\033[J"
        )
        self.lines = len(rows)

    def __exit__(self, kind, value, tb):
        result = "ERROR" if kind else "DONE"
        self.stop.set()
        if self.thread and self.thread.ident is not None:
            self.thread.join()
        try:
            if self.live:
                self._draw(result)
            else:
                self._write(
                    f"[+] {result} {self.name} {_clock(time.monotonic()-self.begin)}\n"
                )
        finally:
            if self.log is not None:
                self.log.close()
