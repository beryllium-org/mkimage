from __future__ import annotations

import argparse
import json
import os
import pprint
import signal
import stat
import sys
from datetime import date
from pathlib import Path
from types import FrameType, ModuleType

from . import plan
from .plan import Profile
from .progress import Progress
from .runtime import RuntimeInterrupted


class _SignalInterrupt(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(f"received signal {signum}")
        self.signum = signum


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a Beryllium OS image.")
    parser.add_argument(
        "-c", "--config_dir", "--config-dir", dest="config", type=Path, required=True
    )
    parser.add_argument("-w", "--work_dir", "--work-dir", dest="work", type=Path)
    parser.add_argument("-o", "--out_dir", "--out-dir", dest="out", type=Path)
    parser.add_argument(
        "-ff",
        "--fast-forward",
        dest="fast_forward",
        action="store_true",
        help="Use fast xz compression.",
    )
    parser.add_argument(
        "-x",
        "--no-compress",
        dest="no_compress",
        action="store_true",
        help="Publish an uncompressed image.",
    )
    parser.add_argument("--ci", action="store_true", help="Use CI build settings.")
    parser.add_argument(
        "--progress",
        choices=("auto", "plain"),
        default="auto",
        help="Live terminal stages or plain command logs.",
    )
    parser.add_argument("--plan", action="store_true", help="Describe the build plan.")
    parser.add_argument(
        "--check", action="store_true", help="Validate the profile and inputs."
    )
    parser.add_argument(
        "--json", action="store_true", help="Render --plan output as JSON."
    )
    return parser


def _version(profile: Profile) -> str:
    return date.today().strftime(profile.version_format)


def _signal_exit_status(signum: int) -> int:
    return 128 + signum


def _on_signal(signum: int, frame: FrameType | None) -> None:
    raise _SignalInterrupt(signum)


def _runtime_config_root(config: Path) -> Path:
    """Return the config root Runtime consumes.

    A validated regular profile file is represented by its parent directory
    because the runtime stages and metadata tools always consume a config
    directory; directories pass through unchanged. Plan loading and
    validation keep the original path.
    """
    try:
        info = os.lstat(config)
    except OSError:
        return config
    if stat.S_ISREG(info.st_mode):
        return config.parent
    return config


def _execution_api() -> (
    tuple[type[object], ModuleType, ModuleType, ModuleType, ModuleType, ModuleType]
):
    from .runtime import Runtime
    from . import boot, disk, filesystems, output, rootfs

    return Runtime, rootfs, disk, filesystems, boot, output


def _run_hooks(profile: Profile, stage: str, ctx: object) -> None:
    for hook in profile.hooks:
        if hook.stage == stage:
            hook.fn(ctx)


def _execute(args: argparse.Namespace, profile: Profile, version: str) -> None:
    runtime_cls, rootfs, disk, filesystems, boot, output = _execution_api()
    previous_handlers: dict[int, object] = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.signal(signum, _on_signal)

        mode = "plain" if args.ci else args.progress
        stages = tuple(
            stage
            for stage in plan.stages(profile)
            if stage not in ("staged", "mounted", "configured")
            or any(hook.stage == stage for hook in profile.hooks)
        )
        with Progress(
            _runtime_config_root(args.config).name, mode, len(stages) + 1
        ) as ui, runtime_cls(
            _runtime_config_root(args.config),
            args.work,
            args.out,
            profile,
            version,
            ci=args.ci,
            raw=args.no_compress,
            fast=args.fast_forward,
        ) as ctx:
            ui.start(ctx)
            for stage in stages:
                ui.step(stage)
                if stage == "prepare":
                    rootfs.prepare(ctx)
                elif stage == "staged":
                    _run_hooks(profile, stage, ctx)
                elif stage == "layout":
                    measured_kib = rootfs.measure(ctx)
                    disk.layout(ctx, measured_kib)
                elif stage == "mount":
                    filesystems.mount(ctx)
                elif stage == "transfer":
                    rootfs.transfer(ctx)
                elif stage == "mounted":
                    _run_hooks(profile, stage, ctx)
                elif stage == "configure":
                    boot.configure(ctx)
                elif stage == "configured":
                    _run_hooks(profile, stage, ctx)
                elif stage == "release":
                    ctx.release()
                elif stage == "publish":
                    if not ctx.released:
                        raise RuntimeError("refusing to publish before release")
                    output.publish(ctx)
                else:
                    raise ValueError(f"unknown build stage: {stage}")
            ui.step("cleanup")
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)


def _usage_error(parser: argparse.ArgumentParser, message: str) -> int:
    print(parser.format_usage(), file=sys.stderr, end="")
    print(f"{parser.prog}: error: {message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1

    if args.plan and args.check:
        return _usage_error(parser, "--plan and --check are mutually exclusive")
    if args.json and not args.plan:
        return _usage_error(parser, "--json requires --plan")
    executing = not args.plan and not args.check
    if executing and (args.work is None or args.out is None):
        return _usage_error(
            parser, "-w/--work_dir and -o/--out_dir are required to execute"
        )
    if executing and os.geteuid() != 0:
        print("mkimg: image execution requires root", file=sys.stderr)
        return 1

    try:
        profile = plan.load(args.config)
        plan.validate(profile, args.config, host=(args.check or executing))
        version = _version(profile)
        if args.check:
            print(f"Configuration OK: {profile.name}")
            return 0
        if args.plan:
            description = plan.describe(profile, args.config, version)
            if args.json:
                print(json.dumps(description, indent=2, ensure_ascii=False))
            else:
                pprint.pprint(description, sort_dicts=False)
            return 0

        _execute(args, profile, version)
        return 0
    except _SignalInterrupt as exc:
        print(f"mkimg: interrupted by signal {exc.signum}", file=sys.stderr)
        return _signal_exit_status(exc.signum)
    except KeyboardInterrupt:
        print("mkimg: interrupted", file=sys.stderr)
        return _signal_exit_status(signal.SIGINT)
    except RuntimeInterrupted as exc:
        if isinstance(exc.signum, int):
            print(f"mkimg: interrupted by signal {exc.signum}", file=sys.stderr)
            return _signal_exit_status(exc.signum)
        print(f"mkimg: error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"mkimg: error: {exc}", file=sys.stderr)
        return 1
