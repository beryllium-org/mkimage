import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mkimg import boot


class BootTests(unittest.TestCase):
    def make_context(
        self, root, kind, *, text="", cmdline="", suffix="", dtb="", boot_mount="/boot"
    ):
        profile_boot = SimpleNamespace(
            kind=kind,
            text=text,
            cmdline=cmdline,
            suffix=suffix,
            dtb=dtb,
        )
        ctx = SimpleNamespace(
            root=Path(root),
            profile=SimpleNamespace(boot=profile_boot, boot_mount=boot_mount),
            uuids={"root": "verified-root-uuid"},
            chroot=Mock(),
            run=Mock(return_value=""),
        )
        return ctx

    def test_extlinux_preserves_profile_text_suffix_and_uses_root_uuid(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text = "label Beryllium ARM\n    kernel /Image\n"
            suffix = "timeout 5\ndefault Beryllium ARM\n"
            ctx = self.make_context(
                temp_dir,
                "extlinux",
                text=text,
                cmdline="rootflags=subvol=@ rootfstype=btrfs",
                suffix=suffix,
            )
            order = []

            def fstab(_ctx):
                order.append("fstab")
                self.assertTrue(Path(temp_dir, "boot/extlinux/extlinux.conf").is_file())

            with patch.object(boot.filesystems, "fstab", side_effect=fstab):
                boot.configure(ctx)

            output = Path(temp_dir, "boot/extlinux/extlinux.conf").read_text()
            self.assertEqual(
                output,
                text
                + "    append root=UUID=verified-root-uuid rootflags=subvol=@ rootfstype=btrfs"
                + suffix,
            )
            self.assertEqual(order, ["fstab"])

    def test_update_writes_defaults_then_runs_after_fstab(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text = (
                "U_BOOT_IS_SETUP='true'\nU_BOOT_PARAMETERS=\"console=ttyS0 rootwait\"\n"
            )
            ctx = self.make_context(temp_dir, "update", text=text)
            events = []
            ctx.chroot.side_effect = lambda argv: events.append(("chroot", argv))

            def fstab(_ctx):
                events.append(("fstab", None))

            with patch.object(boot.filesystems, "fstab", side_effect=fstab):
                boot.configure(ctx)

            self.assertEqual(Path(temp_dir, "etc/default/u-boot").read_text(), text)
            self.assertEqual(events, [("fstab", None), ("chroot", ["u-boot-update"])])

    def test_update_before_extlinux_preserves_profile_order(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(
                temp_dir, "update", text='U_BOOT_PARAMETERS="rootwait"\n'
            )
            extlinux = SimpleNamespace(
                kind="extlinux",
                text="label Beryllium ARM\n",
                cmdline="rootfstype=btrfs",
                suffix="",
                dtb="",
            )
            ctx.profile.boot = (ctx.profile.boot, extlinux)
            events = []
            extlinux_path = Path(temp_dir, "boot/extlinux/extlinux.conf")

            def update(argv):
                events.append(("update", argv))
                self.assertFalse(extlinux_path.exists())

            ctx.chroot.side_effect = update

            def fstab(_ctx):
                events.append(("fstab", None))

            with patch.object(boot.filesystems, "fstab", side_effect=fstab):
                boot.configure(ctx)

            self.assertEqual(events, [("fstab", None), ("update", ["u-boot-update"])])
            self.assertEqual(
                extlinux_path.read_text(),
                "label Beryllium ARM\n"
                "    append root=UUID=verified-root-uuid rootfstype=btrfs",
            )

    def test_combined_extlinux_and_update_preserves_both_stages(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(
                temp_dir, "update", text='U_BOOT_PARAMETERS="rootwait"\n'
            )
            ctx.profile.boot = (
                SimpleNamespace(
                    kind="extlinux",
                    text="label Beryllium ARM\n",
                    cmdline="rootfstype=btrfs",
                    suffix="\ntimeout 5\n",
                    dtb="",
                ),
                ctx.profile.boot,
            )
            events = []
            ctx.chroot.side_effect = lambda argv: events.append(argv)

            def fstab(_ctx):
                self.assertEqual(
                    Path(temp_dir, "boot/extlinux/extlinux.conf").read_text(),
                    "label Beryllium ARM\n"
                    "    append root=UUID=verified-root-uuid rootfstype=btrfs"
                    "\ntimeout 5\n",
                )
                events.append("fstab")

            with patch.object(boot.filesystems, "fstab", side_effect=fstab):
                boot.configure(ctx)

            self.assertEqual(
                Path(temp_dir, "etc/default/u-boot").read_text(),
                'U_BOOT_PARAMETERS="rootwait"\n',
            )
            self.assertEqual(events, ["fstab", ["u-boot-update"]])

    def test_grub_updates_defaults_and_installs_removable_without_nvram(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            defaults = Path(temp_dir, "etc/default")
            defaults.mkdir(parents=True)
            (defaults / "grub").write_text(
                'GRUB_CMDLINE_LINUX_DEFAULT="loglevel=3 quiet"\n'
                '# GRUB_DTB="path_to_dtb_file"\n'
            )
            ctx = self.make_context(
                temp_dir,
                "grub",
                cmdline="console=tty1 rootflags=subvol=@",
                dtb="dtbs/board.dtb",
                boot_mount="/boot/efi",
            )
            ctx.profile.boot = (
                SimpleNamespace(
                    kind="extlinux",
                    text="label Beryllium ARM\n",
                    cmdline="rootwait",
                    suffix="",
                    dtb="",
                ),
                ctx.profile.boot,
            )
            events = []
            ctx.chroot.side_effect = lambda argv: events.append(argv)

            def fstab(_ctx):
                self.assertTrue(Path(temp_dir, "boot/extlinux/extlinux.conf").is_file())
                events.append("fstab")

            with patch.object(boot.filesystems, "fstab", side_effect=fstab):
                boot.configure(ctx)

            configured = (defaults / "grub").read_text()
            self.assertIn(
                'GRUB_CMDLINE_LINUX_DEFAULT="console=tty1 rootflags=subvol=@"',
                configured,
            )
            self.assertIn('GRUB_DTB="dtbs/board.dtb"', configured)
            self.assertEqual(events[0], "fstab")
            self.assertEqual(
                events[1],
                [
                    "grub-install",
                    "--target=arm64-efi",
                    "--efi-directory=/boot/efi",
                    "--removable",
                    "--no-nvram",
                    "--bootloader-id=Beryllium",
                ],
            )
            self.assertEqual(events[2], ["grub-mkconfig", "-o", "/boot/grub/grub.cfg"])

    def test_extlinux_rejects_symlinked_boot_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir, "root")
            outside = Path(temp_dir, "outside")
            root.mkdir()
            outside.mkdir()
            (root / "boot").mkdir()
            (root / "boot/extlinux").symlink_to(outside, target_is_directory=True)
            ctx = self.make_context(root, "extlinux", text="label Beryllium\n")

            with patch.object(boot.filesystems, "fstab"):
                with self.assertRaises((OSError, ValueError)):
                    boot.configure(ctx)

            self.assertEqual(list(outside.iterdir()), [])

    def test_grub_rejects_symlinked_defaults_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir, "root")
            outside = Path(temp_dir, "outside")
            root.mkdir()
            outside.mkdir()
            (root / "etc").mkdir()
            (root / "etc/default").symlink_to(outside, target_is_directory=True)
            ctx = self.make_context(root, "grub", cmdline="quiet")

            with patch.object(boot.filesystems, "fstab"):
                with self.assertRaises((OSError, ValueError)):
                    boot.configure(ctx)

            self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
