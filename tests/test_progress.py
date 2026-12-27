import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from mkimg.progress import Progress
from mkimg.runtime import Runtime


class ProgressTests(unittest.TestCase):
    def test_plain_has_no_cursor_controls(self):
        output = io.StringIO()
        with redirect_stderr(output), Progress("board", "auto") as ui:
            ui.step("prepare")
            ui.step("cleanup")
        self.assertIn("board", output.getvalue())
        self.assertIn("DONE", output.getvalue())
        self.assertNotIn("\033", output.getvalue())

    def test_failure_tail_is_safe_and_binary_output_is_separate(self):
        ctx = Runtime("config", "work", "out", object(), "fixture")
        ctx._entered = True
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as ctx.run_dir, redirect_stderr(
            output
        ), patch.dict(os.environ, {"TERM": "xterm"}), patch.object(
            output, "isatty", return_value=True
        ), tempfile.TemporaryFile() as binary:
            with self.assertRaisesRegex(ValueError, "fail"), Progress(
                "board", "auto"
            ) as ui:
                ui.start(ctx)
                ui.step("publish")
                ctx.run(
                    ["/bin/sh", "-c", 'printf data; printf "\\033[2Jwarning\\n" >&2'],
                    stdout=binary,
                )
                self.assertEqual(
                    ctx.run(["/bin/echo", "value"], capture=True), "value\n"
                )
                raise ValueError("fail")
            binary.seek(0)
            self.assertEqual(binary.read(), b"data")
        self.assertIn("warning", output.getvalue())
        self.assertIn("ERROR", output.getvalue())
        self.assertNotIn("\033[2J", output.getvalue())
