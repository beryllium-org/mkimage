import io
import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mkimg import cli
from mkimg.runtime import RuntimeInterrupted


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = SimpleNamespace(
            name="demo-{version}", version_format="%Y-%m-%d", hooks=()
        )

    def test_check_validates_without_root_or_work_paths(self) -> None:
        output = io.StringIO()
        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate") as validate,
            patch.object(cli.os, "geteuid", side_effect=AssertionError("root check")),
            redirect_stdout(output),
        ):
            status = cli.main(["--check", "-c", "board"])

        self.assertEqual(status, 0)
        validate.assert_called_once_with(self.profile, Path("board"), host=True)

    def test_json_plan_describes_profile_without_runtime(self) -> None:
        description = {"actions": [{"stage": "prepare"}]}
        output = io.StringIO()
        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate") as validate,
            patch.object(cli.plan, "describe", return_value=description) as describe,
            patch.object(cli, "_version", return_value="2026-12-26"),
            patch.object(cli.os, "geteuid", side_effect=AssertionError("root check")),
            patch.object(cli, "_execution_api", side_effect=AssertionError("runtime")),
            redirect_stdout(output),
        ):
            status = cli.main(["--plan", "--json", "-c", "board"])

        self.assertEqual(status, 0)
        validate.assert_called_once_with(self.profile, Path("board"), host=False)
        describe.assert_called_once_with(self.profile, Path("board"), "2026-12-26")
        self.assertIn('"stage": "prepare"', output.getvalue())

    def test_json_requires_plan(self) -> None:
        output = io.StringIO()
        with redirect_stderr(output):
            status = cli.main(["--json", "-c", "board"])

        self.assertEqual(status, 2)

    def test_execution_uses_legacy_flags_and_runs_stages_in_contract_order(self) -> None:
        events: list[str] = []
        runtime_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        ctx = SimpleNamespace(released=False)

        class FakeRuntime:
            def __init__(self, *args: object, **kwargs: object) -> None:
                self.args = args
                self.kwargs = kwargs
                runtime_calls.append((args, kwargs))

            def __enter__(self) -> SimpleNamespace:
                return ctx

            def __exit__(self, *exc: object) -> bool:
                return False

        def release() -> None:
            events.append("release")
            ctx.released = True

        ctx.release = release
        rootfs = SimpleNamespace(
            prepare=lambda _: events.append("prepare"),
            measure=lambda _: events.append("measure") or 123,
            transfer=lambda _: events.append("transfer"),
        )
        disk = SimpleNamespace(layout=lambda _, size: events.append(f"layout:{size}"))
        filesystems = SimpleNamespace(mount=lambda _: events.append("mount"))
        boot = SimpleNamespace(configure=lambda _: events.append("configure"))
        output = SimpleNamespace(publish=lambda _: events.append("publish"))
        api = (FakeRuntime, rootfs, disk, filesystems, boot, output)

        hooks = (
            SimpleNamespace(stage="staged", fn=lambda _: events.append("hook:staged")),
            SimpleNamespace(stage="mounted", fn=lambda _: events.append("hook:mounted")),
            SimpleNamespace(
                stage="configured", fn=lambda _: events.append("hook:configured")
            ),
        )
        self.profile.hooks = hooks
        stages = (
            "prepare",
            "staged",
            "layout",
            "mount",
            "transfer",
            "mounted",
            "configure",
            "configured",
            "release",
            "publish",
        )

        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate") as validate,
            patch.object(cli.plan, "stages", return_value=stages),
            patch.object(cli, "_version", return_value="2026-12-26") as version,
            patch.object(cli, "_execution_api", return_value=api),
            patch.object(cli.os, "geteuid", return_value=0),
        ):
            status = cli.main(
                ["-c", "board", "-w", "work", "-o", "out", "--ci", "-ff", "-x"]
            )

        self.assertEqual(status, 0)
        validate.assert_called_once_with(self.profile, Path("board"), host=True)
        version.assert_called_once_with(self.profile)
        self.assertEqual(
            runtime_calls,
            [
                (
                    (
                        Path("board"),
                        Path("work"),
                        Path("out"),
                        self.profile,
                        "2026-12-26",
                    ),
                    {"ci": True, "raw": True, "fast": True},
                )
            ],
        )
        self.assertEqual(
            events,
            [
                "prepare",
                "hook:staged",
                "measure",
                "layout:123",
                "mount",
                "transfer",
                "hook:mounted",
                "configure",
                "hook:configured",
                "release",
                "publish",
            ],
        )

    def test_root_is_required_only_for_execution(self) -> None:
        with (
            patch.object(cli.os, "geteuid", return_value=1000),
            patch.object(cli.plan, "load") as load,
            patch.object(cli, "_execution_api") as execution_api,
        ):
            status = cli.main(["-c", "board", "-w", "work", "-o", "out"])

        self.assertNotEqual(status, 0)
        load.assert_not_called()
        execution_api.assert_not_called()

    def test_stage_failure_returns_nonzero_and_never_publishes(self) -> None:
        ctx = SimpleNamespace(released=False, release=Mock())

        class FakeRuntime:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def __enter__(self) -> SimpleNamespace:
                return ctx

            def __exit__(self, *exc: object) -> bool:
                return False

        output = SimpleNamespace(publish=Mock())
        api = (
            FakeRuntime,
            SimpleNamespace(prepare=Mock(side_effect=ValueError("bad input"))),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            output,
        )

        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate"),
            patch.object(
                cli.plan, "stages", return_value=("prepare", "release", "publish")
            ),
            patch.object(cli, "_version", return_value="2026-12-26"),
            patch.object(cli, "_execution_api", return_value=api),
            patch.object(cli.os, "geteuid", return_value=0),
        ):
            status = cli.main(["-c", "board", "-w", "work", "-o", "out"])

        self.assertNotEqual(status, 0)
        ctx.release.assert_not_called()
        output.publish.assert_not_called()

    def test_publish_refuses_an_unreleased_runtime(self) -> None:
        ctx = SimpleNamespace(released=False)

        class FakeRuntime:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def __enter__(self) -> SimpleNamespace:
                return ctx

            def __exit__(self, *exc: object) -> bool:
                return False

        output = SimpleNamespace(publish=Mock())
        api = (
            FakeRuntime,
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            output,
        )
        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate"),
            patch.object(cli.plan, "stages", return_value=("publish",)),
            patch.object(cli, "_version", return_value="2026-12-26"),
            patch.object(cli, "_execution_api", return_value=api),
            patch.object(cli.os, "geteuid", return_value=0),
            redirect_stderr(io.StringIO()),
        ):
            status = cli.main(["-c", "board", "-w", "work", "-o", "out"])

        self.assertNotEqual(status, 0)
        output.publish.assert_not_called()

    def test_sigterm_returns_nonzero_and_skips_publish(self) -> None:
        ctx = SimpleNamespace(released=False)
        handlers: dict[int, object] = {}

        def install_handler(signum: int, handler: object) -> object:
            previous = handlers.get(signum, signal.SIG_DFL)
            handlers[signum] = handler
            return previous

        def send_sigterm(_: object) -> None:
            handler = handlers[signal.SIGTERM]
            if not callable(handler):
                raise AssertionError("SIGTERM handler was not installed")
            handler(signal.SIGTERM, None)

        class FakeRuntime:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def __enter__(self) -> SimpleNamespace:
                return ctx

            def __exit__(self, *exc: object) -> bool:
                return False

        output = SimpleNamespace(publish=Mock())
        api = (
            FakeRuntime,
            SimpleNamespace(prepare=send_sigterm),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            output,
        )
        stderr = io.StringIO()
        with (
            patch.object(cli.plan, "load", return_value=self.profile),
            patch.object(cli.plan, "validate"),
            patch.object(
                cli.plan, "stages", return_value=("prepare", "release", "publish")
            ),
            patch.object(cli, "_version", return_value="2026-12-26"),
            patch.object(cli, "_execution_api", return_value=api),
            patch.object(cli.os, "geteuid", return_value=0),
            patch.object(cli.signal, "signal", side_effect=install_handler),
            redirect_stderr(stderr),
        ):
            status = cli.main(["-c", "board", "-w", "work", "-o", "out"])

        self.assertEqual(status, 128 + signal.SIGTERM)
        self.assertIn("signal", stderr.getvalue())
        output.publish.assert_not_called()

    def test_signal_exit_status_is_nonzero(self) -> None:
        self.assertEqual(cli._signal_exit_status(signal.SIGINT), 128 + signal.SIGINT)
        self.assertEqual(cli._signal_exit_status(signal.SIGTERM), 128 + signal.SIGTERM)

    def test_config_is_normalized_for_runtime_only_for_file_and_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            profile_file = base / "profile.py"
            profile_file.write_text("profile = None\n", encoding="utf-8")
            config_dir = base / "board"
            config_dir.mkdir()

            for config, runtime_config in (
                (profile_file, base),
                (config_dir, config_dir),
            ):
                with self.subTest(config=config):
                    runtime_calls: list[
                        tuple[tuple[object, ...], dict[str, object]]
                    ] = []

                    class FakeRuntime:
                        def __init__(self, *args: object, **kwargs: object) -> None:
                            runtime_calls.append((args, kwargs))

                        def __enter__(self) -> SimpleNamespace:
                            return SimpleNamespace(released=False)

                        def __exit__(self, *exc: object) -> bool:
                            return False

                    api = (
                        FakeRuntime,
                        SimpleNamespace(),
                        SimpleNamespace(),
                        SimpleNamespace(),
                        SimpleNamespace(),
                        SimpleNamespace(publish=Mock()),
                    )
                    with (
                        patch.object(
                            cli.plan, "load", return_value=self.profile
                        ) as load,
                        patch.object(cli.plan, "validate") as validate,
                        patch.object(cli.plan, "stages", return_value=()),
                        patch.object(cli, "_version", return_value="2026-12-26"),
                        patch.object(cli, "_execution_api", return_value=api),
                        patch.object(cli.os, "geteuid", return_value=0),
                    ):
                        status = cli.main(
                            ["-c", str(config), "-w", "work", "-o", "out"]
                        )

                    self.assertEqual(status, 0)
                    load.assert_called_once_with(config)
                    validate.assert_called_once_with(
                        self.profile, config, host=True
                    )
                    args, kwargs = runtime_calls[0]
                    self.assertEqual(args[0], runtime_config)
                    self.assertEqual(
                        args[1:],
                        (Path("work"), Path("out"), self.profile, "2026-12-26"),
                    )
                    self.assertEqual(
                        kwargs, {"ci": False, "raw": False, "fast": False}
                    )

    def test_runtime_interrupted_returns_signal_exit_status(self) -> None:
        for signum in (
            signal.SIGINT,
            signal.SIGTERM,
            signal.SIGQUIT,
            signal.SIGHUP,
        ):
            with self.subTest(signum=signum):
                ctx = SimpleNamespace(released=False)

                class FakeRuntime:
                    def __init__(self, *args: object, **kwargs: object) -> None:
                        pass

                    def __enter__(self) -> SimpleNamespace:
                        return ctx

                    def __exit__(self, *exc: object) -> bool:
                        return False

                def interrupt(_runtime_ctx: object) -> None:
                    raise RuntimeInterrupted(
                        signum, f"received signal {signum}; build is poisoned"
                    )

                api = (
                    FakeRuntime,
                    SimpleNamespace(prepare=interrupt),
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(),
                    SimpleNamespace(publish=Mock()),
                )
                stderr = io.StringIO()
                with (
                    patch.object(cli.plan, "load", return_value=self.profile),
                    patch.object(cli.plan, "validate"),
                    patch.object(cli.plan, "stages", return_value=("prepare",)),
                    patch.object(cli, "_version", return_value="2026-12-26"),
                    patch.object(cli, "_execution_api", return_value=api),
                    patch.object(cli.os, "geteuid", return_value=0),
                    redirect_stderr(stderr),
                ):
                    status = cli.main(["-c", "board", "-w", "work", "-o", "out"])

                self.assertEqual(status, 128 + signum)
                self.assertIn("interrupted by signal", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
