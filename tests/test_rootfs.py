import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mkimg import rootfs


class RootfsTests(unittest.TestCase):
    def test_overlay_account_modes(self):
        from mkimg.rootfs import _protect_accounts
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temporary, patch("os.chown"):
            stage = Path(temporary)
            (stage / "etc").mkdir()
            shadow = stage / "etc/shadow"
            shadow.write_text("fixture")
            shadow.chmod(0o644)
            _protect_accounts(stage)
            self.assertEqual(shadow.stat().st_mode & 0o777, 0o600)

    def test_permission_presets_keep_profile_specific_paths(self):
        desktop = rootfs.permission_map("desktop")
        headless = rootfs.permission_map("headless")
        k1 = rootfs.permission_map("k1")
        jupiter = rootfs.permission_map("jupiter")
        plasma = rootfs.permission_map("plasma")

        self.assertIn("/home/beryl/", desktop)
        self.assertIn("/home/beryl/", headless)
        self.assertNotIn(
            "/home/beryl/.config/autostart/org.beryllium.bakery.desktop", headless
        )
        self.assertNotIn("/home/beryl/Desktop/org.beryllium.bakery.desktop", headless)
        self.assertIn("/usr/bin/pacman-init", headless)
        self.assertNotIn("/usr/bin/pacman-init", k1)
        self.assertIn("/usr/share", jupiter)
        self.assertNotIn("/usr/share", k1)
        self.assertIn("/usr/share/libalpm/hooks/50-gdm-no-gnome.hook", plasma)

    def test_permission_preset_rejects_unknown_name(self):
        with self.assertRaises(ValueError):
            rootfs.permission_map("unknown")

    def test_missing_pre_pacstrap_permission_is_skipped(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            stage.mkdir()
            rootfs.fix_permissions(
                stage, {"/usr/bin/installed-later": (0, 0, "755")}, strict=False
            )

    def test_permission_directories_do_not_change_package_descendants(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            (stage / "etc").mkdir()
            shadow = stage / "etc/shadow"
            shadow.write_text("secret")
            shadow.chmod(0o600)
            with mock.patch.object(rootfs.os, "chown", wraps=os.chown) as chown:
                rootfs.fix_permissions(
                    stage, {"/etc/": (os.getuid(), os.getgid(), "755")}
                )
            self.assertEqual(shadow.stat().st_mode & 0o777, 0o600)
            self.assertFalse(
                any(call.args[0] == shadow for call in chown.call_args_list)
            )

    def test_overlay_recursive_ownership_does_not_change_child_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            (stage / "home/beryl").mkdir(parents=True)
            child = stage / "home/beryl/private"
            child.write_text("private")
            child.chmod(0o600)
            with mock.patch.object(rootfs.os, "chown") as chown:
                rootfs.fix_permissions(
                    stage,
                    {"/home/beryl/": (12345, 12345, "750")},
                    overlay_ownership=True,
                )
            self.assertTrue(any(call.args[0] == child for call in chown.call_args_list))
            self.assertEqual(child.stat().st_mode & 0o777, 0o600)

    def test_permission_path_does_not_follow_symlink_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            outside = base / "outside"
            stage.mkdir()
            outside.mkdir()
            victim = outside / "victim"
            victim.write_text("untouched")
            victim.chmod(0o644)
            (stage / "usr").symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ValueError):
                rootfs.fix_permissions(
                    stage, {"/usr/victim": (0, 0, "600")}, strict=False
                )
            self.assertEqual(victim.stat().st_mode & 0o777, 0o644)

    def test_overlay_copy_preserves_absolute_service_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "source"
            destination = base / "destination"
            target = source / "usr/lib/systemd/system/example.service"
            target.parent.mkdir(parents=True)
            target.write_text("service")
            link = source / "etc/systemd/system/example.service"
            link.parent.mkdir(parents=True)
            link.symlink_to("/usr/lib/systemd/system/example.service")
            destination.mkdir()

            rootfs.copy_tree(source, destination)

            copied = destination / "etc/systemd/system/example.service"
            self.assertTrue(copied.is_symlink())
            self.assertEqual(
                os.readlink(copied), "/usr/lib/systemd/system/example.service"
            )
            self.assertEqual(
                (destination / "usr/lib/systemd/system/example.service").read_text(),
                "service",
            )

    def test_transfer_refuses_to_write_through_destination_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            target = base / "outside"
            destination = base / "root"
            (stage / "usr/bin").mkdir(parents=True)
            (stage / "usr/bin/tool").write_text("staged")
            target.mkdir()
            destination.mkdir()
            (destination / "usr").symlink_to(target, target_is_directory=True)
            ctx = SimpleNamespace(stage=stage, root=destination)

            with self.assertRaises(ValueError):
                rootfs.transfer(ctx)
            self.assertEqual(list(target.iterdir()), [])

    def test_transfer_copies_hidden_files_and_ownership_without_following_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            destination = base / "root"
            (stage / "etc").mkdir(parents=True)
            destination.mkdir()
            hidden = stage / "etc/.hidden"
            hidden.write_text("visible to copier")
            hidden.chmod(0o640)
            (stage / "etc/service").symlink_to("/usr/lib/example.service")
            ctx = SimpleNamespace(stage=stage, root=destination)

            rootfs.transfer(ctx)

            copied = destination / "etc/.hidden"
            self.assertEqual(copied.read_text(), "visible to copier")
            self.assertEqual(copied.stat().st_mode & 0o777, 0o640)
            self.assertEqual(copied.stat().st_uid, hidden.stat().st_uid)
            self.assertTrue((destination / "etc/service").is_symlink())
            self.assertEqual(
                os.readlink(destination / "etc/service"), "/usr/lib/example.service"
            )

    def test_transfer_preserves_file_and_directory_xattrs(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage, destination = base / "stage", base / "root"
            (stage / "usr").mkdir(parents=True)
            (destination / "usr").mkdir(parents=True)
            source = stage / "usr/tool"
            source.write_text("tool")
            try:
                os.setxattr(source, "user.example", b"file-value")
                os.setxattr(stage / "usr", "user.example", b"dir-value")
                os.setxattr(destination / "usr", "user.stale", b"stale")
            except OSError as exc:
                self.skipTest("user xattrs unavailable: {}".format(exc))
            rootfs.transfer(SimpleNamespace(stage=stage, root=destination))
            self.assertEqual(
                os.getxattr(destination / "usr/tool", "user.example"), b"file-value"
            )
            self.assertEqual(
                os.getxattr(destination / "usr", "user.example"), b"dir-value"
            )
            self.assertNotIn("user.stale", os.listxattr(destination / "usr"))

    def test_file_capability_is_restored_after_chmod(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, destination = base / "source", base / "destination"
            source.write_text("executable")
            events = []
            real_fchmod = os.fchmod

            def fchmod(fd, mode):
                events.append("chmod")
                real_fchmod(fd, mode)

            def listxattr(fd):
                return ["security.capability"] if fd == source_fd[0] else []

            def getxattr(fd, name):
                self.assertEqual(name, "security.capability")
                return b"capability"

            def setxattr(fd, name, value):
                events.append((name, value))

            # Capture the source fd without needing privileged capability writes.
            source_fd = []
            real_open = os.open

            def open_file(path, flags, *args):
                fd = real_open(path, flags, *args)
                if path == source:
                    source_fd.append(fd)
                return fd

            with mock.patch.object(
                rootfs.os, "open", side_effect=open_file
            ), mock.patch.object(
                rootfs.os, "fchmod", side_effect=fchmod
            ), mock.patch.object(
                rootfs.os, "listxattr", side_effect=listxattr
            ), mock.patch.object(
                rootfs.os, "getxattr", side_effect=getxattr
            ), mock.patch.object(
                rootfs.os, "setxattr", side_effect=setxattr
            ):
                rootfs._copy_file(source, destination, source.lstat())
            self.assertEqual(events, ["chmod", ("security.capability", b"capability")])

    def test_xattr_copy_failure_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, destination = base / "source", base / "destination"
            source.write_text("data")
            with mock.patch.object(
                rootfs.os, "listxattr", side_effect=OSError("xattr failed")
            ):
                with self.assertRaisesRegex(OSError, "xattr failed"):
                    rootfs._copy_file(source, destination, source.lstat())

    def test_machine_id_cleanup_unlinks_links_without_touching_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            outside = base / "machine-id"
            outside.write_text("host identity")
            (stage / "etc").mkdir(parents=True)
            (stage / "var/lib/dbus").mkdir(parents=True)
            (stage / "etc/machine-id").symlink_to(outside)
            (stage / "var/lib/dbus/machine-id").symlink_to(outside)

            rootfs._clear_machine_ids(stage)

            self.assertEqual(outside.read_text(), "host identity")
            self.assertFalse((stage / "etc/machine-id").is_symlink())
            self.assertFalse((stage / "var/lib/dbus/machine-id").is_symlink())

    def test_skel_merge_preserves_config_and_uses_account_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            skel = stage / "etc/skel/.config"
            skel.mkdir(parents=True)
            (skel / "app").mkdir()
            (skel / "app/settings").write_text("defaults")
            (skel / "current").symlink_to("app/settings")
            (stage / "etc/passwd").write_text(
                "beryl:x:1001:1050::/home/beryl:/bin/sh\n"
            )
            config = stage / "home/beryl/.config"
            config.mkdir(parents=True, mode=0o700)
            with mock.patch("os.chown") as chown, mock.patch("os.fchown") as fchown:
                rootfs._copy_skel_to_users(stage)
            self.assertEqual(config.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(config, [call.args[0] for call in chown.call_args_list])
            for name in ("app", "current"):
                chown.assert_any_call(config / name, 1001, 1050, follow_symlinks=False)
            fchown.assert_called_once_with(mock.ANY, 1001, 1050)
            self.assertEqual((config / "current").read_text(), "defaults")

    def test_skel_copy_refuses_symlink_home(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage = base / "stage"
            outside = base / "outside"
            (stage / "etc/skel").mkdir(parents=True)
            (stage / "etc/passwd").write_text(
                "beryl:x:1001:1001:User:/home/beryl:/bin/sh\n"
            )
            (stage / "etc/skel/.profile").write_text("skel")
            outside.mkdir()
            (stage / "home").symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ValueError):
                rootfs._copy_skel_to_users(stage)
            self.assertEqual(list(outside.iterdir()), [])

    def test_replacement_copy_refuses_symlink_destination_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "config"
            stage = base / "stage"
            outside = base / "outside"
            config.mkdir()
            stage.mkdir()
            outside.mkdir()
            (config / "replacement.conf").write_text("replacement")
            (stage / "etc").symlink_to(outside, target_is_directory=True)
            ctx = SimpleNamespace(
                config=config,
                stage=stage,
                profile=SimpleNamespace(
                    replacements=(("replacement.conf", "etc/example.conf"),)
                ),
            )

            with self.assertRaises(ValueError):
                rootfs._apply_replacements(ctx)
            self.assertEqual(list(outside.iterdir()), [])

    def test_symlink_validation_resolves_absolute_targets_inside_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            (stage / "usr/lib/systemd/system").mkdir(parents=True)
            (stage / "usr/lib/systemd/system/example.service").write_text("service")
            (stage / "etc/systemd/system").mkdir(parents=True)
            (stage / "etc/systemd/system/example.service").symlink_to(
                "/usr/lib/systemd/system/example.service"
            )

            rootfs.validate_symlinks(stage)

    def test_symlink_validation_allows_virtual_filesystem_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            (stage / "etc").mkdir(parents=True)
            (stage / "etc/mtab").symlink_to("/proc/self/mounts")

            rootfs.validate_symlinks(stage)

    def test_symlink_validation_allows_dangling_guest_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            (stage / "etc").mkdir()
            (stage / "etc/absolute").symlink_to("/opt/not-installed/service")
            (stage / "etc/relative").symlink_to("../var/missing/service")
            rootfs.validate_symlinks(stage)

    def test_dangling_symlink_cannot_escape_after_missing_component(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            (stage / "escape").symlink_to("missing/../../outside")
            with self.assertRaises(ValueError):
                rootfs.validate_symlinks(stage)

    def test_symlink_validation_rejects_escape_from_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            stage.mkdir()
            (stage / "escape").symlink_to("../../outside")

            with self.assertRaises(ValueError):
                rootfs.validate_symlinks(stage)

    def test_prepare_skips_missing_early_permissions_then_applies_post_permissions(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "config"
            stage = base / "stage"
            root = base / "root"
            config.mkdir()
            stage.mkdir()
            root.mkdir()
            (config / "packages.aarch64").write_text("base\n")
            (config / "pacman.conf.aarch64").write_text("[options]\n")
            (config / "replacement.conf").write_text("replacement")
            (config / "alarmimg/etc").mkdir(parents=True)
            (config / "alarmimg/etc/machine-id").write_text("stale")
            (config / "alarmimg/var/lib/dbus").mkdir(parents=True)
            (config / "alarmimg/var/lib/dbus/machine-id").write_text("stale")
            profile = SimpleNamespace(
                arch="aarch64",
                permissions={
                    "/usr/bin/installed-later": (os.getuid(), os.getgid(), "750")
                },
                replacements=(("replacement.conf", "etc/example.conf"),),
            )

            def run(argv, *, capture=False, stdout=None, pass_fds=(), cwd=None):
                self.assertEqual(argv[0], "pacstrap")
                (stage / "usr/bin").mkdir(parents=True, exist_ok=True)
                installed = stage / "usr/bin/installed-later"
                installed.write_text("installed")
                (stage / "etc/skel").mkdir(parents=True, exist_ok=True)
                (stage / "etc/skel/.profile").write_text("skel")
                (stage / "etc/passwd").write_text(
                    "root:x:0:0:root:/root:/bin/sh\n"
                    "beryl:x:1001:1001:User:/home/beryl:/bin/sh\n"
                )
                return None

            ctx = SimpleNamespace(
                config=config,
                stage=stage,
                root=root,
                profile=profile,
                version="2026-01-02",
                run=run,
                _assert_no_mounts_below=lambda path: self.assertEqual(path, stage),
            )

            with mock.patch("os.fchown"), mock.patch("os.chown"):
                rootfs.prepare(ctx)

            self.assertFalse((stage / "etc/machine-id").exists())
            self.assertFalse((stage / "var/lib/dbus/machine-id").exists())
            self.assertEqual((stage / "home/beryl/.profile").read_text(), "skel")
            self.assertEqual(
                (stage / "version").read_text(), "Beryllium OS 2026-01-02\n"
            )
            self.assertEqual((stage / "etc/example.conf").read_text(), "replacement")
            self.assertEqual(
                (stage / "usr/bin/installed-later").stat().st_mode & 0o777, 0o750
            )

    def test_prepare_rejects_residual_mount_before_post_pacstrap_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config, stage = base / "config", base / "stage"
            config.mkdir()
            (stage / "etc").mkdir(parents=True)
            machine_id = stage / "etc/machine-id"
            machine_id.write_text("must remain")
            (config / "packages.aarch64").write_text("base\n")
            (config / "pacman.conf.aarch64").write_text("[options]\n")
            profile = SimpleNamespace(arch="aarch64", permissions={}, replacements=())
            check = mock.Mock(side_effect=RuntimeError("mount boundary exists"))
            ctx = SimpleNamespace(
                config=config,
                stage=stage,
                profile=profile,
                run=mock.Mock(),
                _assert_no_mounts_below=check,
            )
            with self.assertRaisesRegex(RuntimeError, "mount boundary"):
                rootfs.prepare(ctx)
            check.assert_called_once_with(stage)
            self.assertEqual(machine_id.read_text(), "must remain")
            self.assertFalse((stage / "version").exists())

    def test_measure_parses_du_kib_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            stage.mkdir()
            ctx = SimpleNamespace(stage=stage)
            ctx.run = lambda argv, **kwargs: "123\t" + str(stage) + "\n"

            self.assertEqual(rootfs.measure(ctx), 123)


if __name__ == "__main__":
    unittest.main()
