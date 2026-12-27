import os
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mkimg.runtime import Runtime, RuntimeInterrupted, _parse_mountinfo, inside, source


class RuntimePathTests(unittest.TestCase):
    def test_cleanup_mount_change_stops_before_unlink(self):
        ctx = Runtime("config", "work", "out", object(), "fixture")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            marker = path / "keep"
            marker.touch()
            fd = os.open(path, os.O_DIRECTORY)
            try:
                with mock.patch("select.poll") as poll:
                    poll.return_value.poll.side_effect = [[], [(7, 8)]]
                    with self.assertRaisesRegex(RuntimeError, "mount table changed"):
                        ctx._remove_directory_contents(fd, path)
                self.assertTrue(marker.exists())
            finally:
                os.close(fd)

    def test_capture_keeps_diagnostics_out_of_machine_output(self):
        ctx = Runtime("config", "work", "out", object(), "fixture")
        ctx._entered = True
        result = ctx.run(["/bin/sh", "-c", "echo warning >&2; echo 42"], capture=True)
        self.assertEqual(result.strip(), "42")

    def test_listing_refreshes_pinned_directory_after_creation(self):
        from mkimg.runtime import _entries

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            fd = os.open(path, os.O_DIRECTORY)
            try:
                (path / "stage").mkdir()
                original = os.listdir
                with mock.patch(
                    "os.listdir", side_effect=lambda f: [] if f == fd else original(f)
                ):
                    self.assertEqual(_entries(fd), ["stage"])
            finally:
                os.close(fd)

    def test_inside_allows_missing_descendants_but_not_escape(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            self.assertEqual(inside(base, "new/nested/file"), base / "new/nested/file")
            self.assertEqual(inside(base, ""), base)
            with self.assertRaises(ValueError):
                inside(base, "../outside")
            with self.assertRaises(ValueError):
                inside(base, str(base / "absolute"))

    def test_inside_rejects_a_symlink_including_the_final_component(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            target = base / "target"
            target.write_text("safe", encoding="utf-8")
            link = base / "link"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                inside(base, "link")
            child = base / "linked-directory"
            child.symlink_to(base, target_is_directory=True)
            with self.assertRaises(ValueError):
                inside(base, "linked-directory/target")

    def test_source_requires_an_existing_regular_file_without_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            regular = base / "input.bin"
            regular.write_bytes(b"data")
            self.assertEqual(source(base, "input.bin"), regular)
            (base / "directory").mkdir()
            with self.assertRaises(ValueError):
                source(base, "directory")
            (base / "alias").symlink_to(regular)
            with self.assertRaises(ValueError):
                source(base, "alias")
            with self.assertRaises(ValueError):
                source(base, "missing")

    def test_mountinfo_parser_preserves_mount_ids_and_unescapes_mountpoints(self):
        data = (
            "31 22 7:0 / /tmp/run/root rw,relatime - btrfs /dev/loop7 rw,subvolid=5\n"
            "32 31 7:0 /@home /tmp/run/root/home\\040data rw,relatime - btrfs /dev/loop7 rw,subvolid=256\n"
        )
        mounts = _parse_mountinfo(data)
        self.assertEqual([mount.mount_id for mount in mounts], [31, 32])
        self.assertEqual(mounts[1].mountpoint, Path("/tmp/run/root/home data"))
        self.assertEqual(mounts[1].filesystem, "btrfs")
        self.assertEqual(mounts[1].parent_id, 31)


class RuntimeLifecycleTests(unittest.TestCase):
    def make_roots(self, base):
        config = base / "config"
        work = base / "work"
        out = base / "out"
        config.mkdir()
        work.mkdir(mode=0o700)
        out.mkdir(mode=0o700)
        return config, work, out

    def test_context_creates_private_owned_empty_stage_and_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                with Runtime(config, work, out, object(), "2026-01-01") as ctx:
                    mode = stat.S_IMODE(ctx.run_dir.stat().st_mode)
                    self.assertEqual(mode, 0o700)
                    self.assertEqual(list(ctx.stage.iterdir()), [])
                    self.assertEqual(list(ctx.root.iterdir()), [])
                    self.assertEqual(ctx.images, {})
                    self.assertEqual(ctx.volumes, {})
                    self.assertEqual(ctx.uuids, {})
                self.assertFalse(ctx.run_dir.exists())

    def test_only_work_must_be_empty(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            existing = out / "older.img"
            existing.write_bytes(b"keep")
            with mock.patch.object(
                Runtime, "_enter_private_mount_namespace"
            ) as namespace:
                with Runtime(config, work, out, object(), "v"):
                    pass
                namespace.reset_mock()
                (work / "existing").touch()
                with self.assertRaises(ValueError):
                    Runtime(config, work, out, object(), "v").__enter__()
                namespace.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"keep")

    def test_namespace_failure_aborts_before_creating_a_run_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            with mock.patch.object(
                Runtime,
                "_enter_private_mount_namespace",
                side_effect=OSError("unshare failed"),
            ):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                with self.assertRaises(OSError):
                    ctx.__enter__()
            self.assertEqual(list(work.iterdir()), [])

    def test_context_refuses_overlapping_roots_before_creating_a_run_dir(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "config"
            work = base / "work"
            config.mkdir()
            work.mkdir(mode=0o700)
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                ctx = Runtime(config, work, work, object(), "2026-01-01")
                with self.assertRaises(ValueError):
                    ctx.__enter__()
            self.assertEqual(list(work.iterdir()), [])

    def test_release_refuses_an_untracked_mount_beneath_the_run_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                ctx.__enter__()
            mount_type = type(
                _parse_mountinfo("41 1 0:42 / /tmp/foreign rw - ext4 /dev/loop0 rw\n")[
                    0
                ]
            )
            foreign = mount_type(
                mount_id=41,
                parent_id=1,
                device="0:42",
                root=Path("/"),
                mountpoint=ctx.stage,
                options="rw",
                filesystem="ext4",
                source="/dev/loop0",
                super_options="rw",
            )
            with mock.patch.object(ctx, "_read_mountinfo", return_value=(foreign,)):
                with self.assertRaises(RuntimeError):
                    ctx.release()
                self.assertTrue(ctx.poisoned)
                self.assertTrue(ctx.run_dir.exists())
            ctx._restore_signal_handlers()
            ctx._close_directory_fds()

    def test_fat_profiles_use_kernel_vfat_filesystem(self):
        ctx = Runtime(
            "/config", "/work", "/out", mock.Mock(fs="ext4", boot_fs="fat12"), "v"
        )
        self.assertEqual(ctx._filesystem_for_role("boot"), "vfat")
        ctx.profile.boot_fs = "fat32"
        self.assertEqual(ctx._filesystem_for_role("boot"), "vfat")
        self.assertEqual(ctx._filesystem_for_role("root"), "ext4")

    def test_mount_capture_binds_filesystem_device_and_subvolume(self):
        ctx = Runtime("/config", "/work", "/out", object(), "v")
        ctx.run_dir = Path("/work/run")
        target = ctx.run_dir / "root"
        ctx.volumes["root"] = mock.Mock(fd=7)
        block = mock.Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 3))
        good = _parse_mountinfo(
            f"41 1 0:42 /@home {target} rw - btrfs /dev/loop3 rw,subvolid=256,subvol=/@home\n"
        )[0]
        variants = (
            (good, "btrfs", "subvol=@home", block, True),
            (good, "btrfs", "subvol=@other", block, False),
            (good, "ext4", "", block, False),
            (
                good,
                "btrfs",
                "subvol=@home",
                mock.Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 4)),
                False,
            ),
            (
                good,
                "btrfs",
                "subvol=@home",
                mock.Mock(st_mode=stat.S_IFREG, st_rdev=block.st_rdev),
                False,
            ),
        )
        for record, fs, options, source_info, accepted in variants:
            with self.subTest(fs=fs, options=options, source=source_info):
                ctx._mount_records.clear()
                with (
                    mock.patch.object(ctx, "_read_mountinfo", return_value=(record,)),
                    mock.patch.object(ctx, "_assert_mount_layout"),
                    mock.patch("mkimg.runtime.os.fstat", return_value=block),
                    mock.patch("mkimg.runtime.os.stat", return_value=source_info),
                ):
                    if accepted:
                        ctx._capture_mount_result((), target, "root", fs, options)
                        self.assertEqual(ctx._mount_records, [record])
                    else:
                        with self.assertRaises(RuntimeError):
                            ctx._capture_mount_result((), target, "root", fs, options)
                        self.assertEqual(ctx._mount_records, [])

    def test_ext4_and_vfat_capture_accept_the_pinned_device(self):
        ctx = Runtime("/config", "/work", "/out", object(), "v")
        ctx.run_dir = Path("/work/run")
        ctx.volumes["boot"] = mock.Mock(fd=7)
        target = ctx.run_dir / "root/boot"
        block = mock.Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 3))
        for filesystem in ("ext4", "vfat"):
            record = _parse_mountinfo(
                f"41 1 7:3 / {target} rw - {filesystem} /dev/loop3 rw\n"
            )[0]
            ctx._mount_records.clear()
            with (
                mock.patch.object(ctx, "_read_mountinfo", return_value=(record,)),
                mock.patch.object(ctx, "_assert_mount_layout"),
                mock.patch("mkimg.runtime.os.fstat", return_value=block),
            ):
                ctx._capture_mount_result((), target, "boot", filesystem, "")
            self.assertEqual(ctx._mount_records, [record])

    def test_btrfs_top_level_capture_requires_the_top_level_root(self):
        ctx = Runtime("/config", "/work", "/out", object(), "v")
        ctx.run_dir = Path("/work/run")
        ctx.volumes["root"] = mock.Mock(fd=7)
        target = ctx.run_dir / "root"
        block = mock.Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 3))
        for root, accepted in (("/", True), ("/@", False)):
            record = _parse_mountinfo(
                f"41 1 0:42 {root} {target} rw - btrfs /dev/loop3 rw,subvolid=5\n"
            )[0]
            ctx._mount_records.clear()
            with (
                mock.patch.object(ctx, "_read_mountinfo", return_value=(record,)),
                mock.patch.object(ctx, "_assert_mount_layout"),
                mock.patch("mkimg.runtime.os.fstat", return_value=block),
                mock.patch("mkimg.runtime.os.stat", return_value=block),
            ):
                if accepted:
                    ctx._capture_mount_result((), target, "root", "btrfs", "subvolid=5")
                    self.assertEqual(ctx._mount_records, [record])
                else:
                    with self.assertRaises(RuntimeError):
                        ctx._capture_mount_result(
                            (), target, "root", "btrfs", "subvolid=5"
                        )
                    self.assertEqual(ctx._mount_records, [])

    def test_ext4_capture_rejects_foreign_device_and_does_not_unmount_it(self):
        ctx = Runtime("/config", "/work", "/out", object(), "v")
        ctx.run_dir = Path("/work/run")
        ctx._entered = True
        ctx._run_fd = 1
        ctx.volumes["root"] = mock.Mock(fd=7)
        target = ctx.run_dir / "root"
        foreign = _parse_mountinfo(f"41 1 7:4 / {target} rw - ext4 /dev/loop4 rw\n")[0]
        block = mock.Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 3))
        with (
            mock.patch.object(ctx, "_read_mountinfo", return_value=(foreign,)),
            mock.patch.object(ctx, "_assert_run_identity"),
            mock.patch.object(ctx, "_unmount_record") as unmount,
            mock.patch("mkimg.runtime.os.fstat", return_value=block),
        ):
            with self.assertRaises(RuntimeError):
                ctx._capture_mount_result((), target, "root", "ext4", "")
            ctx._failure_cleanup()
            unmount.assert_not_called()
            self.assertEqual(ctx._mount_records, [])
            ctx.volumes["root"].close.assert_not_called()

    def test_signal_during_spawn_is_deferred_until_process_is_registered(self):
        ctx = Runtime("/config", "/work", "/out", object(), "v")
        ctx._entered = True
        process = mock.Mock(pid=1234)
        ctx._install_signal_handlers()

        def spawn(*args, **kwargs):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return process

        try:
            with (
                mock.patch("mkimg.runtime.subprocess.Popen", side_effect=spawn),
                mock.patch.object(ctx, "_stop_process_group") as stop,
            ):
                with self.assertRaises(RuntimeInterrupted):
                    ctx.run(["true"])
                stop.assert_called_once_with(process)
                self.assertTrue(ctx.poisoned)
        finally:
            ctx._restore_signal_handlers()

    def test_process_group_is_killed_even_if_leader_already_exited(self):
        process = mock.Mock(pid=1234)
        process.poll.return_value = 0
        with mock.patch("mkimg.runtime.os.killpg") as killpg:
            Runtime._stop_process_group(process)
        self.assertIn(mock.call(1234, signal.SIGTERM), killpg.call_args_list)
        self.assertIn(mock.call(1234, signal.SIGKILL), killpg.call_args_list)

    def test_runner_uses_sanitized_environment_and_a_new_process_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                ctx.__enter__()
            process = mock.Mock()
            process.communicate.return_value = ("captured", None)
            process.returncode = 0
            with mock.patch(
                "mkimg.runtime.subprocess.Popen", return_value=process
            ) as popen:
                self.assertEqual(ctx.run(["printf", "ok"], capture=True), "captured")
            kwargs = popen.call_args.kwargs
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(kwargs["close_fds"])
            self.assertFalse(kwargs["shell"])
            self.assertEqual(kwargs["env"]["PATH"], Runtime.FIXED_PATH)
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertNotIn("HOME", kwargs["env"])
            ctx._restore_signal_handlers()
            ctx._close_directory_fds()

    def test_sudo_caller_can_own_both_roots_through_pinned_checks(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            owner = work.stat().st_uid
            with (
                mock.patch.dict(os.environ, {"SUDO_UID": str(owner)}),
                mock.patch("mkimg.runtime.os.geteuid", return_value=0),
                mock.patch.object(Runtime, "_enter_private_mount_namespace"),
                mock.patch.object(Runtime, "_create_run_directory") as create,
            ):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                try:
                    ctx.__enter__()
                    create.assert_called_once()
                finally:
                    ctx._restore_signal_handlers()
                    ctx._close_directory_fds()

    def test_sudo_owner_policy(self):
        with mock.patch("mkimg.runtime.os.geteuid", return_value=0):
            for value in ("", "-1", "1000x", " 1000", "1000"):
                with self.subTest(value=value), mock.patch.dict(
                    os.environ, {"SUDO_UID": value}
                ):
                    ctx = Runtime("config", "work", "out", object(), "v")
                    self.assertTrue(ctx._allowed_owner(0))
                    self.assertEqual(ctx._allowed_owner(1000), value == "1000")
                    self.assertFalse(ctx._allowed_owner(1001))

    def test_roots_owned_by_another_user_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            owner = work.stat().st_uid
            with (
                mock.patch.object(Runtime, "_enter_private_mount_namespace"),
                mock.patch("mkimg.runtime.os.geteuid", return_value=owner + 1),
            ):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                with self.assertRaises(ValueError) as caught:
                    ctx.__enter__()
            self.assertIn("owned by the current user", str(caught.exception))
            self.assertEqual(list(work.iterdir()), [])

    def test_euid_owned_roots_may_use_default_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "config"
            work = base / "work"
            out = base / "out"
            config.mkdir()
            work.mkdir()
            out.mkdir()
            work.chmod(0o755)
            out.chmod(0o755)
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                with Runtime(config, work, out, object(), "2026-01-01") as ctx:
                    self.assertTrue(ctx.run_dir.exists())
                    self.assertTrue(ctx.stage.exists())
                    self.assertTrue(ctx.root.exists())
            self.assertFalse(ctx.run_dir.exists())

    def test_installed_signal_handlers_retain_their_signal_numbers(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, work, out = self.make_roots(Path(temporary))
            with mock.patch.object(Runtime, "_enter_private_mount_namespace"):
                ctx = Runtime(config, work, out, object(), "2026-01-01")
                ctx.__enter__()
            try:
                for signum in (
                    signal.SIGINT,
                    signal.SIGQUIT,
                    signal.SIGTERM,
                    signal.SIGHUP,
                ):
                    handler = signal.getsignal(signum)
                    self.assertTrue(callable(handler))
                    with self.assertRaises(RuntimeInterrupted) as caught:
                        handler(signum, None)
                    self.assertEqual(caught.exception.signum, signum)
                self.assertTrue(ctx.poisoned)
            finally:
                ctx._restore_signal_handlers()
                ctx._close_directory_fds()


if __name__ == "__main__":
    unittest.main()
