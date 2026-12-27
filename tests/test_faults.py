"""Rootless Gate 2 fault injection at destructive-operation boundaries."""

import errno
import os
import signal
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from mkimg import boot, disk, filesystems, output, rootfs, volume
from mkimg.runtime import Runtime, RuntimeInterrupted


class DiskFaultTests(unittest.TestCase):
    def make_layout_context(self, run_dir):
        return SimpleNamespace(run_dir=Path(run_dir), images={}, volumes={})

    def test_image_allocation_failure_leaves_no_attached_volume(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "run"
            run_dir.mkdir()
            ctx = self.make_layout_context(run_dir)
            plan = {"filename": "system.img", "size": 4096, "name": "system"}

            with patch.object(
                disk.os, "posix_fallocate", side_effect=OSError(errno.ENOSPC, "full")
            ):
                with self.assertRaises(OSError):
                    disk._layout_one(ctx, plan)

            image = run_dir / "system.img"
            self.assertTrue(image.is_file())
            self.assertEqual(image.stat().st_size, 0)
            self.assertEqual(ctx.images, {})
            self.assertEqual(ctx.volumes, {})

    def test_seed_write_short_read_failure_stops_before_relocation(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            run_dir = base / "run"
            run_dir.mkdir()
            seed_path = base / "seed.img"
            seed_path.write_bytes(b"S" * 512)
            seed_fd = os.open(seed_path, os.O_RDONLY)
            ctx = self.make_layout_context(run_dir)
            ctx.run = Mock()
            plan = {
                "filename": "system.img",
                "size": 4096,
                "name": "system",
                "table": "gpt",
                "seed": {"fd": seed_fd, "size": 512, "path": seed_path},
            }
            try:
                with patch.object(
                    disk, "_copy_range", side_effect=OSError("short seed read")
                ):
                    with self.assertRaisesRegex(OSError, "short seed read"):
                        disk._layout_one(ctx, plan)
            finally:
                os.close(seed_fd)

            ctx.run.assert_not_called()
            self.assertEqual(ctx.volumes, {})

    def test_seed_relocation_command_failure_stops_before_partition_attachment(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            run_dir = base / "run"
            run_dir.mkdir()
            seed_path = base / "seed.img"
            seed_path.write_bytes(b"S" * 512)
            seed_fd = os.open(seed_path, os.O_RDONLY)
            ctx = self.make_layout_context(run_dir)
            ctx.run = Mock(side_effect=OSError("sgdisk failed"))
            plan = {
                "filename": "system.img",
                "size": 4096,
                "name": "system",
                "table": "gpt",
                "seed": {"fd": seed_fd, "size": 512, "path": seed_path},
            }
            try:
                with patch.object(disk, "_attach_volume") as attach:
                    with self.assertRaisesRegex(OSError, "sgdisk failed"):
                        disk._layout_one(ctx, plan)
                    attach.assert_not_called()
            finally:
                os.close(seed_fd)

            command = ctx.run.call_args.args[0]
            self.assertEqual(command[:2], ["sgdisk", "-e"])
            self.assertTrue(ctx.run.call_args.kwargs["pass_fds"])
            self.assertEqual(ctx.volumes, {})

    def test_table_application_failure_stops_before_geometry_read_or_attach(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "run"
            run_dir.mkdir()
            ctx = self.make_layout_context(run_dir)
            plan = {
                "filename": "system.img",
                "size": 4096,
                "name": "system",
                "seed": None,
                "table": "gpt",
                "first_pass": 0,
                "early_writes": (),
                "parts": ({"name": "boot"},),
                "writes": (),
            }

            with patch.object(
                disk, "_apply_table", side_effect=OSError("parted failed")
            ) as apply_table, patch.object(
                disk, "_read_table"
            ) as read_table, patch.object(
                disk, "_attach_volume"
            ) as attach:
                with self.assertRaisesRegex(OSError, "parted failed"):
                    disk._layout_one(ctx, plan)

            apply_table.assert_called_once()
            read_table.assert_not_called()
            attach.assert_not_called()
            self.assertEqual(ctx.volumes, {})

    def test_malformed_partition_report_is_rejected_before_attach(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "run"
            run_dir.mkdir()
            ctx = self.make_layout_context(run_dir)
            plan = {
                "filename": "system.img",
                "size": 4096,
                "name": "system",
                "seed": None,
                "table": "gpt",
                "first_pass": 0,
                "early_writes": (),
                "parts": ({"name": "boot"},),
                "writes": (),
            }

            with patch.object(disk, "_apply_table"), patch.object(
                disk, "_read_table", side_effect=ValueError("malformed sfdisk JSON")
            ), patch.object(disk, "_attach_volume") as attach:
                with self.assertRaisesRegex(ValueError, "malformed sfdisk JSON"):
                    disk._layout_one(ctx, plan)

            attach.assert_not_called()
            self.assertEqual(ctx.volumes, {})

    def test_loop_attach_failure_does_not_register_an_unverified_volume(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "run"
            run_dir.mkdir()
            ctx = self.make_layout_context(run_dir)
            plan = {
                "filename": "system.img",
                "size": 4096,
                "name": "system",
                "seed": None,
                "table": "gpt",
                "first_pass": 0,
                "early_writes": (),
                "parts": ({"name": "boot"},),
                "writes": (),
                "reference": {},
            }
            table = {"parts": [{"start": 1, "size": 2}], "sector_size": 512}

            with patch.object(disk, "_apply_table"), patch.object(
                disk, "_read_table", return_value=table
            ), patch.object(disk, "_verify_table"), patch.object(
                disk, "_check_resolved"
            ), patch.object(
                disk, "_resolve_writes", return_value=[]
            ), patch.object(
                disk, "_attach_volume", side_effect=OSError("loop attach failed")
            ) as attach:
                with self.assertRaisesRegex(OSError, "loop attach failed"):
                    disk._layout_one(ctx, plan)

            attach.assert_called_once()
            self.assertEqual(ctx.volumes, {})

    def test_short_firmware_read_and_write_fail_closed(self):
        with tempfile.TemporaryFile() as backing:
            fd = backing.fileno()
            with patch.object(disk.os, "pread", side_effect=[b"x", b""]):
                with self.assertRaisesRegex(OSError, "short read"):
                    disk._pread_exact(fd, 2, 0)
            with patch.object(disk.os, "pwrite", side_effect=[1, 0]):
                with self.assertRaisesRegex(OSError, "short write"):
                    disk._pwrite_all(fd, b"xy", 0)

    def test_missing_loop_control_is_reported_without_any_ioctl(self):
        backing = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_dev=os.makedev(8, 1),
            st_ino=101,
            st_rdev=0,
            st_size=4096,
        )
        with patch.object(volume.os, "dup", return_value=20), patch.object(
            volume.os, "set_inheritable"
        ), patch.object(volume.os, "fstat", return_value=backing), patch.object(
            volume.os, "open", side_effect=FileNotFoundError("no loop support")
        ) as open_mock, patch.object(
            volume.os, "close"
        ) as close_mock, patch.object(
            volume.fcntl, "ioctl"
        ) as ioctl_mock:
            with self.assertRaisesRegex(FileNotFoundError, "no loop support"):
                volume.Volume.attach(10, 0, 512)

        open_mock.assert_called_once_with(
            volume._LOOP_CONTROL, os.O_RDWR | os.O_CLOEXEC
        )
        close_mock.assert_called_once_with(20)
        ioctl_mock.assert_not_called()


class FilesystemFaultTests(unittest.TestCase):
    def make_context(self, root, *, fs="ext4", boot_fs="ext4"):
        root_path = Path(root) / "root"
        root_path.mkdir()
        root_volume = SimpleNamespace(fd=41, verify=Mock())
        boot_volume = SimpleNamespace(fd=42, verify=Mock())
        ctx = SimpleNamespace(
            root=root_path,
            profile=SimpleNamespace(
                fs=fs,
                boot_fs=boot_fs,
                boot_mount="/boot",
                simple_vfat=False,
                net=False,
            ),
            volumes={"root": root_volume, "boot": boot_volume},
            uuids={},
            device=lambda role: f"/proc/self/fd/{41 if role == 'root' else 42}",
            mount=Mock(),
            unmount=Mock(),
        )

        def run(argv, *, capture=False, **_kwargs):
            if argv[0].startswith("mkfs."):
                return None
            if argv[0] == "blkid":
                return "root-uuid" if argv[-1].endswith("41") else "boot-uuid"
            raise AssertionError(f"unexpected command: {argv[0]}")

        ctx.run = Mock(side_effect=run)
        return ctx

    def test_format_failure_never_resolves_uuid_or_mounts(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary)
            ctx.run.side_effect = OSError(errno.EIO, "mkfs failed")

            with self.assertRaisesRegex(OSError, "mkfs failed"):
                filesystems.mount(ctx)

            self.assertEqual(ctx.run.call_args.args[0][0], "mkfs.ext4")
            ctx.mount.assert_not_called()
            ctx.volumes["boot"].verify.assert_not_called()

    def test_blkid_failure_never_mounts_formatted_filesystems(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary)

            def fail_uuid(argv, *, capture=False, **_kwargs):
                if argv[0] == "blkid":
                    raise OSError("blkid failed")
                return None

            ctx.run.side_effect = fail_uuid
            with self.assertRaisesRegex(OSError, "blkid failed"):
                filesystems.mount(ctx)

            self.assertEqual(
                [call.args[0][0] for call in ctx.run.call_args_list],
                ["mkfs.ext4", "blkid"],
            )
            ctx.mount.assert_not_called()
            self.assertEqual(ctx.uuids, {})

    def test_mount_failure_propagates_after_format_without_mounting_boot(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary)
            ctx.mount.side_effect = OSError("mount failed")

            with self.assertRaisesRegex(OSError, "mount failed"):
                filesystems.mount(ctx)

            commands = [call.args[0][0] for call in ctx.run.call_args_list]
            self.assertEqual(commands, ["mkfs.ext4", "blkid", "mkfs.ext4", "blkid"])
            ctx.mount.assert_called_once_with("root", "")
            self.assertEqual(ctx.uuids, {"root": "root-uuid", "boot": "boot-uuid"})

    def test_btrfs_subvolume_failure_stops_later_subvolume_and_mount_actions(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary, fs="btrfs", boot_fs="fat32")

            def fail_subvolume(argv, *, capture=False, **_kwargs):
                if argv[:3] == ["btrfs", "subvolume", "create"]:
                    raise OSError("subvolume create failed")
                if argv[0] == "blkid":
                    return "root-uuid" if argv[-1].endswith("41") else "boot-uuid"
                return None

            ctx.run.side_effect = fail_subvolume
            with self.assertRaisesRegex(OSError, "subvolume create failed"):
                filesystems.mount(ctx)

            self.assertEqual(
                ctx.mount.call_args_list, [call("root", "", options="subvolid=5")]
            )
            subvolume_commands = [
                call.args[0]
                for call in ctx.run.call_args_list
                if call.args[0][:3] == ["btrfs", "subvolume", "create"]
            ]
            self.assertEqual(len(subvolume_commands), 1)
            self.assertEqual(
                subvolume_commands[0][0:3], ["btrfs", "subvolume", "create"]
            )

    def test_transfer_short_copy_failure_propagates_inside_temporary_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            root = base / "root"
            (stage / "etc").mkdir(parents=True)
            root.mkdir()
            (stage / "etc/config").write_bytes(b"complete source")
            ctx = SimpleNamespace(stage=stage, root=root)

            def partial_copy(_source, destination, _info, *, owner=None):
                self.assertIsNone(owner)
                Path(destination).write_bytes(b"partial")
                raise OSError("transfer short write")

            with patch.object(rootfs, "_copy_file", side_effect=partial_copy):
                with self.assertRaisesRegex(OSError, "transfer short write"):
                    rootfs.transfer(ctx)

            self.assertEqual((root / "etc/config").read_bytes(), b"partial")
            self.assertEqual((stage / "etc/config").read_bytes(), b"complete source")


class BootAndChrootFaultTests(unittest.TestCase):
    def make_context(self, root, kind, *, boot_mount="/boot/efi"):
        profile_boot = SimpleNamespace(
            kind=kind,
            text='U_BOOT_PARAMETERS="rootwait"\n'
            if kind == "update"
            else "label Beryllium\n",
            cmdline="rootwait",
            suffix="",
            dtb="",
        )
        return SimpleNamespace(
            root=Path(root),
            profile=SimpleNamespace(boot=profile_boot, boot_mount=boot_mount),
            uuids={"root": "root-uuid"},
            chroot=Mock(),
        )

    def test_each_boot_writer_file_failure_propagates_before_chroot(self):
        for kind in ("extlinux", "update", "grub"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                ctx = self.make_context(temporary, kind)
                with patch.object(boot.filesystems, "fstab"), patch.object(
                    Path, "write_text", side_effect=OSError("root is full")
                ):
                    with self.assertRaisesRegex(OSError, "root is full"):
                        boot.configure(ctx)
                ctx.chroot.assert_not_called()

    def test_update_and_grub_chroot_failures_stop_the_boot_sequence(self):
        for kind, expected_first_command in (
            ("update", ["u-boot-update"]),
            ("grub", ["grub-install"]),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                ctx = self.make_context(temporary, kind)
                ctx.chroot.side_effect = subprocess.CalledProcessError(
                    17, expected_first_command
                )
                with patch.object(boot.filesystems, "fstab"):
                    with self.assertRaises(subprocess.CalledProcessError):
                        boot.configure(ctx)

                ctx.chroot.assert_called_once()
                self.assertEqual(
                    ctx.chroot.call_args.args[0][0], expected_first_command[0]
                )

    def test_chroot_nonzero_exit_poisoning_is_propagated_without_running_a_shell(self):
        runtime = Runtime("config", "work", "out", object(), "fixture")
        runtime.root = Path("/private/run/root")
        runtime._entered = True
        child = Mock()
        child.pid = 7812
        child.returncode = 23
        child.poll.return_value = 23
        child.wait.return_value = 23

        with patch(
            "mkimg.runtime.subprocess.Popen", return_value=child
        ) as popen, patch("mkimg.runtime.os.killpg") as killpg:
            with self.assertRaises(subprocess.CalledProcessError):
                runtime.chroot(["u-boot-update"])

        self.assertEqual(
            popen.call_args.args[0],
            ["arch-chroot", str(runtime.root), "u-boot-update"],
        )
        self.assertFalse(popen.call_args.kwargs["shell"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertTrue(runtime.poisoned)
        self.assertEqual(
            [c.args for c in killpg.call_args_list],
            [
                (child.pid, signal.SIGTERM),
                (child.pid, signal.SIGKILL),
            ],
        )

    def test_sigint_and_sigterm_while_chroot_child_runs_stop_its_process_group(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum=signum):
                runtime = Runtime("config", "work", "out", object(), "fixture")
                runtime.root = Path("/private/run/root")
                runtime._entered = True
                child = Mock()
                child.pid = 7813
                child.poll.return_value = None
                child.wait.side_effect = [RuntimeInterrupted(signum), 0, 0]

                with patch("mkimg.runtime.subprocess.Popen", return_value=child), patch(
                    "mkimg.runtime.os.killpg"
                ) as killpg:
                    with self.assertRaises(RuntimeInterrupted) as caught:
                        runtime.chroot(["grub-install"])

                self.assertEqual(caught.exception.signum, signum)
                self.assertEqual(
                    [c.args for c in killpg.call_args_list],
                    [
                        (child.pid, signal.SIGTERM),
                        (child.pid, signal.SIGKILL),
                    ],
                )
                self.assertTrue(runtime.poisoned)


class OutputFaultTests(unittest.TestCase):
    def make_context(self, root, *, names=("system", "data")):
        base = Path(root)
        config = base / "config"
        out = base / "out"
        config.mkdir()
        out.mkdir()
        disks = tuple(
            SimpleNamespace(name=name, suffix="" if name == "system" else "-" + name)
            for name in names
        )
        images = {}
        for name in names:
            image = base / (name + ".img")
            image.write_bytes((name + " image").encode())
            images[name] = image
        return SimpleNamespace(
            root=base,
            config=config,
            out=out,
            version="fixture",
            raw=True,
            fast=False,
            released=True,
            profile=SimpleNamespace(
                name="fault-{version}", edition="Test", disks=disks, metadata=None
            ),
            images=images,
        )

    def test_copy_failure_removes_private_stage_and_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary, names=("system",))
            with patch(
                "mkimg.output.shutil.copyfileobj", side_effect=OSError("copy failed")
            ):
                with self.assertRaisesRegex(OSError, "copy failed"):
                    output.publish(ctx)

            self.assertEqual(list(ctx.out.iterdir()), [])
            self.assertTrue(ctx.images["system"].is_file())

    def test_second_publication_link_failure_rolls_back_only_this_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = self.make_context(temporary)
            original_link = os.link
            attempts = 0

            def fail_second_link(source, destination, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 2:
                    raise OSError(errno.EIO, "publication link failed")
                return original_link(source, destination, **kwargs)

            with patch("mkimg.output.os.link", side_effect=fail_second_link):
                with self.assertRaisesRegex(OSError, "publication link failed"):
                    output.publish(ctx)

            self.assertEqual(attempts, 2)
            self.assertEqual(list(ctx.out.iterdir()), [])


class RuntimeTeardownFaultTests(unittest.TestCase):
    def test_mount_command_failure_poisons_run_without_registering_a_mount(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "root"
            root.mkdir()
            runtime = Runtime("config", "work", "out", object(), "fixture")
            runtime.root = root
            runtime.run_dir = base
            runtime.profile = SimpleNamespace(fs="ext4", boot_fs="fat32")
            runtime.volumes = {"root": SimpleNamespace(fd=50, verify=Mock())}
            runtime._entered = True

            with patch.object(
                runtime, "device", return_value="/proc/self/fd/50"
            ), patch.object(runtime, "_assert_mount_layout"), patch.object(
                runtime, "_read_mountinfo", return_value=()
            ), patch.object(
                runtime, "_run_process", side_effect=OSError("mount command failed")
            ) as run_process, patch.object(
                runtime, "_capture_mount_result"
            ) as capture:
                with self.assertRaisesRegex(OSError, "mount command failed"):
                    runtime.mount("root", "")

            self.assertTrue(runtime.poisoned)
            self.assertEqual(runtime._mount_records, [])
            self.assertIn("mount", run_process.call_args.args[0])
            self.assertEqual(run_process.call_args.kwargs["pass_fds"], (50,))
            capture.assert_called_once()

    def test_successful_release_is_idempotent_and_closes_in_reverse_order(self):
        events = []

        class TrackedVolume:
            def __init__(self, name):
                self.name = name

            def close(self):
                events.append(("close", self.name))

        runtime = Runtime("config", "work", "out", object(), "fixture")
        runtime._entered = True
        runtime._mount_records = [
            SimpleNamespace(name="root-mount"),
            SimpleNamespace(name="boot-mount"),
        ]
        runtime.volumes = {"root": TrackedVolume("root"), "boot": TrackedVolume("boot")}
        runtime._assert_mount_layout = Mock()
        runtime._unmount_record = Mock(
            side_effect=lambda record, *, allow_poisoned: events.append(
                ("unmount", record.name)
            )
        )

        runtime.release()
        runtime.release()

        self.assertEqual(
            events,
            [
                ("unmount", "boot-mount"),
                ("unmount", "root-mount"),
                ("close", "boot"),
                ("close", "root"),
            ],
        )
        self.assertTrue(runtime.released)
        runtime._unmount_record.assert_has_calls(
            [
                call(runtime._mount_records[1], allow_poisoned=False),
                call(runtime._mount_records[0], allow_poisoned=False),
            ]
        )

    def test_unmount_failure_poisons_release_and_keeps_volumes_open(self):
        root_volume = SimpleNamespace(close=Mock())
        runtime = Runtime("config", "work", "out", object(), "fixture")
        runtime._entered = True
        runtime._mount_records = [SimpleNamespace(name="owned-mount")]
        runtime.volumes = {"root": root_volume}
        runtime._assert_mount_layout = Mock()
        runtime._unmount_record = Mock(side_effect=OSError("busy mount"))

        with self.assertRaisesRegex(OSError, "busy mount"):
            runtime.release()

        self.assertTrue(runtime.poisoned)
        self.assertFalse(runtime.released)
        root_volume.close.assert_not_called()
        runtime._unmount_record.assert_called_once()

    def test_volume_close_failure_still_attempts_to_close_pinned_backing_fd(self):
        backing_stat = SimpleNamespace(st_dev=1, st_ino=2, st_rdev=0)
        attached = volume.Volume(31, 20, backing_stat, 0, 512, 3, os.makedev(7, 3))

        with patch.object(
            volume.os, "close", side_effect=[OSError("loop close failed"), None]
        ) as close_mock:
            with self.assertRaisesRegex(OSError, "loop close failed"):
                attached.close()

        self.assertEqual(close_mock.call_args_list, [call(31), call(20)])
        self.assertEqual(attached.fd, -1)
        self.assertEqual(attached._backing_fd, -1)
        attached.close()
        self.assertEqual(close_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
