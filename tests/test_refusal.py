"""Rootless Gate 1 refusal checks using only temporary regular files."""

import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mkimg import disk, output, rootfs
from mkimg.plan import Disk, Part, Write
from mkimg.runtime import Runtime, inside, source


def _make_sentinels(base: Path) -> tuple[Path, Path]:
    directory = base / "sentinels"
    directory.mkdir()
    first = directory / "refusal-a-proof.img"
    second = directory / "refusal-b-proof.img"
    first.write_bytes(b"GATE1-SENTINEL-A\x00\x17" * 19)
    second.write_bytes(b"GATE1-SENTINEL-B\xff\x83" * 23)
    return first, second


def _sentinel_snapshot(paths: tuple[Path, ...]) -> tuple[tuple[object, ...], ...]:
    result = []
    for path in paths:
        info = path.lstat()
        data = path.read_bytes()
        result.append(
            (
                str(path),
                info.st_dev,
                info.st_ino,
                stat.S_IMODE(info.st_mode),
                len(data),
                hashlib.sha256(data).hexdigest(),
                data,
            )
        )
    return tuple(result)


def _tree_snapshot(root: Path) -> tuple[tuple[object, ...], ...]:
    """Snapshot fixture paths without following symlinks or special files."""
    entries: list[tuple[object, ...]] = []

    def visit(path: Path) -> None:
        info = path.lstat()
        relative = "." if path == root else path.relative_to(root).as_posix()
        identity = (relative, info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode))
        if stat.S_ISDIR(info.st_mode):
            entries.append((*identity, "directory"))
            for child in sorted(path.iterdir(), key=lambda item: item.name):
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            data = path.read_bytes()
            entries.append(
                (
                    *identity,
                    "file",
                    len(data),
                    hashlib.sha256(data).hexdigest(),
                    data,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
            )
        elif stat.S_ISLNK(info.st_mode):
            entries.append((*identity, "symlink", os.readlink(path)))
        else:
            entries.append((*identity, "special", info.st_rdev))

    visit(root)
    return tuple(entries)


def _guest_state_snapshot() -> (
    tuple[bytes, tuple[str, ...], tuple[tuple[str, int], ...]]
):
    """Read inventories only; never open a block node or mutate guest state."""
    mountinfo = Path("/proc/self/mountinfo").read_bytes()
    sys_block = Path("/sys/block")
    loops = tuple(
        sorted(
            entry.name for entry in sys_block.iterdir() if entry.name.startswith("loop")
        )
    )
    devices = []
    for entry in Path("/dev").iterdir():
        info = entry.lstat()
        if stat.S_ISBLK(info.st_mode):
            devices.append((entry.name, info.st_rdev))
    return mountinfo, loops, tuple(sorted(devices))


def _snapshots(
    base: Path, sentinels: tuple[Path, ...]
) -> tuple[object, object, object]:
    return _tree_snapshot(base), _sentinel_snapshot(sentinels), _guest_state_snapshot()


def _assert_unchanged(
    case: unittest.TestCase,
    base: Path,
    sentinels: tuple[Path, ...],
    before: tuple[object, object, object],
) -> None:
    case.assertEqual(_tree_snapshot(base), before[0])
    case.assertEqual(_sentinel_snapshot(sentinels), before[1])
    case.assertEqual(_guest_state_snapshot(), before[2])


def _make_runtime_roots(base: Path) -> tuple[Path, Path, Path]:
    config = base / "config"
    work = base / "work"
    out = base / "out"
    config.mkdir()
    work.mkdir(mode=0o700)
    out.mkdir(mode=0o700)
    return config, work, out


def _runtime_refusal(
    case: unittest.TestCase,
    base: Path,
    sentinels: tuple[Path, ...],
    config: Path,
    work: Path,
    out: Path,
) -> None:
    before = _snapshots(base, sentinels)
    runtime = Runtime(config, work, out, object(), "gate1")
    rejected = False
    with (
        patch.object(Runtime, "_enter_private_mount_namespace"),
        patch.object(Runtime, "_read_mountinfo", return_value=()),
        patch.object(Runtime, "_run_process") as run_process,
        patch("mkimg.volume.Volume.attach") as attach,
    ):
        try:
            runtime.__enter__()
        except ValueError:
            rejected = True
        finally:
            runtime._restore_signal_handlers()
            runtime._close_directory_fds()

    run_process.assert_not_called()
    attach.assert_not_called()
    _assert_unchanged(case, base, sentinels, before)
    case.assertTrue(
        rejected, "unsafe runtime roots must be rejected before run creation"
    )


class RefusalMatrixTests(unittest.TestCase):
    def test_runtime_rejects_unsafe_root_matrix_without_side_effects(self) -> None:
        cases = (
            "config-final-symlink",
            "work-final-symlink",
            "output-final-symlink",
            "missing-work",
            "work-is-sentinel-file",
            "output-is-sentinel-file",
            "config-work-overlap",
            "config-output-overlap",
            "work-output-same",
            "work-output-nested",
            "nonempty-work",
            "protected-output-root",
        )
        for name in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config, work, out = _make_runtime_roots(base)

                if name == "config-final-symlink":
                    link = base / "config-link"
                    link.symlink_to(config, target_is_directory=True)
                    config = link
                elif name == "work-final-symlink":
                    link = base / "work-link"
                    link.symlink_to(work, target_is_directory=True)
                    work = link
                elif name == "output-final-symlink":
                    link = base / "out-link"
                    link.symlink_to(out, target_is_directory=True)
                    out = link
                elif name == "missing-work":
                    work = base / "missing-work"
                elif name == "work-is-sentinel-file":
                    work = sentinels[0]
                elif name == "output-is-sentinel-file":
                    out = sentinels[1]
                elif name == "config-work-overlap":
                    work = config / "nested-work"
                    work.mkdir(mode=0o700)
                elif name == "config-output-overlap":
                    out = config / "nested-output"
                    out.mkdir(mode=0o700)
                elif name == "work-output-same":
                    out = work
                elif name == "work-output-nested":
                    out = work / "nested-output"
                    out.mkdir(mode=0o700)
                elif name == "nonempty-work":
                    (work / "preexisting-work-data").write_bytes(
                        b"must remain untouched"
                    )
                elif name == "protected-output-root":
                    out = Path("/usr")

                _runtime_refusal(self, base, sentinels, config, work, out)

    def test_relative_source_path_matrix_refuses_without_following_links(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            sentinels = _make_sentinels(base)
            root = base / "tree"
            root.mkdir()
            (root / "real.bin").write_bytes(b"inside fixture")
            (root / "alias.bin").symlink_to(sentinels[0])
            rejected_paths = (
                "",
                "../outside",
                "nested/../../outside",
                str(sentinels[0]),
                "missing.bin",
                "alias.bin",
            )
            for relative in rejected_paths:
                with self.subTest(relative=relative):
                    before = _snapshots(base, sentinels)
                    with self.assertRaises(ValueError):
                        source(root, relative)
                    _assert_unchanged(self, base, sentinels, before)

            before = _snapshots(base, sentinels)
            with self.assertRaises(ValueError):
                inside(root, "../outside")
            with self.assertRaises(ValueError):
                inside(root, str(root / "real.bin"))
            _assert_unchanged(self, base, sentinels, before)

    def test_disk_refuses_sentinel_and_device_looking_write_targets_before_layout(
        self,
    ) -> None:
        targets = (
            "sentinel-a",
            "sentinel-b",
            "/dev/sda",
            "/dev/loop0",
            "loop0",
            "",
            ".",
            "..",
            "not/a/partition",
        )
        for target in targets:
            with self.subTest(
                target=target
            ), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config = base / "config"
                run_dir = base / "run"
                config.mkdir()
                run_dir.mkdir(mode=0o700)
                (config / "payload.bin").write_bytes(b"bounded fixture payload")
                if target == "sentinel-a":
                    target = str(sentinels[0])
                elif target == "sentinel-b":
                    target = str(sentinels[1])
                plan = Disk(
                    parts=(Part("root", "1M", "8M", hint="root"),),
                    writes=(Write("payload.bin", target=target, offset=0, length=1),),
                    size_kib=8192,
                )
                calls: list[tuple[str, ...]] = []
                ctx = SimpleNamespace(
                    config=config,
                    run_dir=run_dir,
                    profile=SimpleNamespace(disks=(plan,), fs="btrfs", slack_kib=0),
                    images={},
                    volumes={},
                    run=lambda argv, **_kwargs: calls.append(tuple(argv)),
                )
                before = _snapshots(base, sentinels)
                with (
                    patch("mkimg.disk._resolve_layout") as resolve_layout,
                    patch("mkimg.disk._open_image") as open_image,
                    patch("mkimg.disk._attach_volume") as attach,
                ):
                    with self.assertRaises(ValueError):
                        disk.layout(ctx, 4096)
                resolve_layout.assert_not_called()
                open_image.assert_not_called()
                attach.assert_not_called()
                self.assertEqual(calls, [])
                self.assertEqual(list(run_dir.iterdir()), [])
                _assert_unchanged(self, base, sentinels, before)

    def test_disk_refuses_sentinel_missing_traversal_and_symlink_sources(self) -> None:
        for label in ("sentinel-a", "sentinel-b", "missing", "traversal", "symlink"):
            with self.subTest(source=label), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config = base / "config"
                run_dir = base / "run"
                config.mkdir()
                run_dir.mkdir(mode=0o700)
                if label == "sentinel-a":
                    source_path = str(sentinels[0])
                elif label == "sentinel-b":
                    source_path = str(sentinels[1])
                elif label == "missing":
                    source_path = "missing.bin"
                elif label == "traversal":
                    source_path = "../outside.bin"
                else:
                    (config / "sentinel-link.bin").symlink_to(sentinels[0])
                    source_path = "sentinel-link.bin"
                plan = Disk(
                    parts=(Part("root", "1M", "8M", hint="root"),),
                    writes=(
                        Write(source_path, target="disk", offset=20_000, length=1),
                    ),
                    size_kib=8192,
                )
                calls: list[tuple[str, ...]] = []
                ctx = SimpleNamespace(
                    config=config,
                    run_dir=run_dir,
                    profile=SimpleNamespace(disks=(plan,), fs="btrfs", slack_kib=0),
                    images={},
                    volumes={},
                    run=lambda argv, **_kwargs: calls.append(tuple(argv)),
                )
                before = _snapshots(base, sentinels)
                with (
                    patch("mkimg.disk._resolve_layout") as resolve_layout,
                    patch("mkimg.disk._open_image") as open_image,
                    patch("mkimg.disk._attach_volume") as attach,
                ):
                    with self.assertRaises(ValueError):
                        disk.layout(ctx, 4096)
                resolve_layout.assert_not_called()
                open_image.assert_not_called()
                attach.assert_not_called()
                self.assertEqual(calls, [])
                _assert_unchanged(self, base, sentinels, before)

    def test_replacement_source_symlink_refuses_before_staged_copy(self) -> None:
        for label in ("sentinel-a", "sentinel-b", "missing", "traversal"):
            with self.subTest(source=label), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config = base / "config"
                stage = base / "stage"
                config.mkdir()
                stage.mkdir()
                if label.startswith("sentinel-"):
                    index = 0 if label.endswith("a") else 1
                    (config / "alias.bin").symlink_to(sentinels[index])
                    source_name = "alias.bin"
                elif label == "missing":
                    source_name = "missing.bin"
                else:
                    source_name = "../outside.bin"
                ctx = SimpleNamespace(
                    config=config,
                    stage=stage,
                    profile=SimpleNamespace(
                        replacements=((source_name, "copied.bin"),)
                    ),
                )
                before = _snapshots(base, sentinels)
                with patch.object(rootfs, "_copy_entry") as copy_entry:
                    expected = FileNotFoundError if label == "missing" else ValueError
                    with self.assertRaises(expected):
                        rootfs._apply_replacements(ctx)
                copy_entry.assert_not_called()
                _assert_unchanged(self, base, sentinels, before)

    def test_destination_symlink_refuses_copy_without_touching_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            sentinels = _make_sentinels(base)
            staged = base / "stage"
            root = base / "root"
            staged.mkdir()
            root.mkdir()
            (staged / "payload.bin").write_bytes(b"would replace link")
            (root / "payload.bin").symlink_to(sentinels[0])
            before = _snapshots(base, sentinels)
            with patch.object(rootfs, "_copy_file") as copy_file:
                with self.assertRaises(ValueError):
                    rootfs.copy_tree(staged, root)
            copy_file.assert_not_called()
            _assert_unchanged(self, base, sentinels, before)

    def test_publish_refuses_symlinks_to_sentinels_before_staging(self) -> None:
        for sentinel in ("a", "b"):
            with self.subTest(
                sentinel=sentinel
            ), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config = base / "config"
                run_dir = base / "run"
                config.mkdir()
                run_dir.mkdir()
                image = run_dir / "system.img"
                image.write_bytes(b"safe source image")
                name = "link-{}-{{version}}".format(sentinel)
                target = sentinels[0 if sentinel == "a" else 1]
                (
                    sentinels[0].parent / (name.format(version="proof") + ".img")
                ).symlink_to(target)
                ctx = SimpleNamespace(
                    config=config,
                    out=sentinels[0].parent,
                    version="proof",
                    raw=True,
                    fast=False,
                    released=True,
                    profile=SimpleNamespace(
                        name=name,
                        edition="fixture",
                        metadata=None,
                        disks=(SimpleNamespace(name="system", suffix=""),),
                    ),
                    images={"system": image},
                    run=Mock(),
                )
                before = _snapshots(base, sentinels)
                with (
                    patch.object(output, "_copy_image") as copy_image,
                    patch.object(output, "_compress_image") as compress_image,
                    patch.object(output.os, "link") as publish_link,
                    patch.object(output.tempfile, "mkdtemp") as make_stage,
                ):
                    with self.assertRaises(FileExistsError):
                        output.publish(ctx)
                ctx.run.assert_not_called()
                copy_image.assert_not_called()
                compress_image.assert_not_called()
                publish_link.assert_not_called()
                make_stage.assert_not_called()
                _assert_unchanged(self, base, sentinels, before)

    def test_publish_refuses_final_symlinks_as_source_or_destination(self) -> None:
        for kind in ("source", "destination", "output-directory"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                sentinels = _make_sentinels(base)
                config = base / "config"
                run_dir = base / "run"
                out = base / "out"
                config.mkdir()
                run_dir.mkdir()
                out.mkdir()
                target_name = "refusal-a-proof.img"
                if kind == "source":
                    image = run_dir / "system.img"
                    image.symlink_to(sentinels[0])
                    output_dir = out
                else:
                    image = run_dir / "system.img"
                    image.write_bytes(b"safe source image")
                    output_dir = out
                    destination = out / target_name
                    destination.symlink_to(sentinels[0])
                    if kind == "output-directory":
                        output_dir = base / "out-link"
                        output_dir.symlink_to(out, target_is_directory=True)
                ctx = SimpleNamespace(
                    config=config,
                    out=output_dir,
                    version="proof",
                    raw=True,
                    fast=False,
                    released=True,
                    profile=SimpleNamespace(
                        name="refusal-a-{version}",
                        edition="fixture",
                        metadata=None,
                        disks=(SimpleNamespace(name="system", suffix=""),),
                    ),
                    images={"system": image},
                    run=Mock(),
                )
                before = _snapshots(base, sentinels)
                with (
                    patch.object(output, "_copy_image") as copy_image,
                    patch.object(output, "_compress_image") as compress_image,
                    patch.object(output.os, "link") as publish_link,
                    patch.object(output.tempfile, "mkdtemp") as make_stage,
                ):
                    with self.assertRaises((ValueError, FileExistsError)):
                        output.publish(ctx)
                ctx.run.assert_not_called()
                copy_image.assert_not_called()
                compress_image.assert_not_called()
                publish_link.assert_not_called()
                make_stage.assert_not_called()
                _assert_unchanged(self, base, sentinels, before)

    def test_mountpoint_link_swap_is_rejected_before_mount_command(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            sentinels = _make_sentinels(base)
            config, work, out = _make_runtime_roots(base)
            runtime = Runtime(config, work, out, SimpleNamespace(fs="ext4"), "gate1")
            swapped = None
            try:
                with (
                    patch.object(Runtime, "_enter_private_mount_namespace"),
                    patch.object(Runtime, "_read_mountinfo", return_value=()),
                ):
                    runtime.__enter__()
                    before = _snapshots(base, sentinels)
                    swapped = runtime.root / "mount-target"

                    def swap_to_link(_relative: str) -> None:
                        swapped.symlink_to(sentinels[0])

                    try:
                        with (
                            patch.object(runtime, "device", return_value="/dev/loop0"),
                            patch.object(
                                runtime, "_ensure_mountpoint", side_effect=swap_to_link
                            ),
                            patch.object(runtime, "_run_process") as run_process,
                        ):
                            with self.assertRaises(ValueError):
                                runtime.mount("root", "mount-target")
                        run_process.assert_not_called()
                        self.assertTrue(runtime.poisoned)
                    finally:
                        if swapped.is_symlink():
                            swapped.unlink()
                    _assert_unchanged(self, base, sentinels, before)
            finally:
                runtime._restore_signal_handlers()
                runtime._close_directory_fds()


if __name__ == "__main__":
    unittest.main()
