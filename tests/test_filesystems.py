import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from mkimg import filesystems


class FakeVolume:
    def __init__(self, fd):
        self.fd = fd
        self.verify = Mock()


class FilesystemTests(unittest.TestCase):
    def make_context(
        self, root, *, fs="btrfs", boot_fs="fat32", simple_vfat=False, net=False
    ):
        root_volume = FakeVolume(41)
        boot_volume = FakeVolume(42)
        profile = SimpleNamespace(
            fs=fs,
            boot_fs=boot_fs,
            boot_mount="/boot",
            simple_vfat=simple_vfat,
            net=net,
        )
        uuids = {"root": "root-uuid", "boot": "boot-uuid"}
        devices = {"root": "/proc/self/fd/41", "boot": "/proc/self/fd/42"}
        ctx = SimpleNamespace(
            profile=profile,
            root=Path(root),
            volumes={"root": root_volume, "boot": boot_volume},
            uuids=uuids,
            device=lambda role: devices[role],
            mount=Mock(),
            unmount=Mock(),
        )

        def run(argv, *, capture=False, pass_fds=(), **kwargs):
            if argv[0] == "blkid" and capture:
                device = argv[-1]
                if "-s" in argv and argv[argv.index("-s") + 1] == "UUID":
                    return uuids["root" if device == devices["root"] else "boot"]
                if "-s" in argv and argv[argv.index("-s") + 1] == "TYPE":
                    return "vfat" if device == devices["boot"] else fs
            return ""

        ctx.run = Mock(side_effect=run)
        return ctx

    def test_formats_only_verified_file_descriptors_and_passes_them_to_mkfs_and_blkid(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir)

            filesystems.mount(ctx)

            mkfs_and_blkid = [
                call
                for call in ctx.run.call_args_list
                if call.args[0][0].startswith("mkfs.") or call.args[0][0] == "blkid"
            ]
            self.assertTrue(mkfs_and_blkid)
            self.assertTrue(all(call.kwargs["pass_fds"] for call in mkfs_and_blkid))
            fd_by_device = {
                "/proc/self/fd/41": 41,
                "/proc/self/fd/42": 42,
            }
            for call in mkfs_and_blkid:
                self.assertEqual(
                    call.kwargs["pass_fds"], (fd_by_device[call.args[0][-1]],)
                )
            self.assertGreaterEqual(ctx.volumes["root"].verify.call_count, 3)
            self.assertGreaterEqual(ctx.volumes["boot"].verify.call_count, 3)
            self.assertEqual(ctx.uuids, {"root": "root-uuid", "boot": "boot-uuid"})

    def test_btrfs_mounts_expected_subvolumes_and_ext4_boot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir, boot_fs="ext4")

            filesystems.mount(ctx)

            commands = [call.args[0] for call in ctx.run.call_args_list]
            created_subvolumes = [
                command[-1]
                for command in commands
                if command[:3] == ["btrfs", "subvolume", "create"]
            ]
            self.assertEqual(
                [Path(path).name for path in created_subvolumes],
                ["@", "@home", "@log", "@pkg", "@.snapshots"],
            )
            self.assertIn(
                ["mkfs.ext4", "-F", "-L", "BOOT", "/proc/self/fd/42"], commands
            )
            self.assertIn(
                ("root", "", "subvolid=5"),
                [
                    (call.args[0], call.args[1], call.kwargs.get("options", ""))
                    for call in ctx.mount.call_args_list
                ],
            )
            self.assertIn(
                ("root", "", "compress=zstd,subvol=@"),
                [
                    (call.args[0], call.args[1], call.kwargs.get("options", ""))
                    for call in ctx.mount.call_args_list
                ],
            )
            self.assertIn(
                ("boot", "boot"), [call.args for call in ctx.mount.call_args_list]
            )

    def test_fstab_uses_root_uuid_and_simple_vfat_options(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir, simple_vfat=True)
            etc = Path(temp_dir, "etc")
            etc.mkdir()

            filesystems.fstab(ctx)

            content = (etc / "fstab").read_text()
            self.assertIn("UUID=root-uuid / btrfs", content)
            self.assertIn("UUID=root-uuid /home btrfs", content)
            self.assertIn("UUID=boot-uuid /boot vfat", content)
            self.assertNotIn("iocharset=ascii", content)
            self.assertNotIn("UUID=boot-uuid /boot ext4", content)

    def test_ext4_fstab_uses_root_uuid_and_preserves_ext4_boot_entry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir, fs="ext4", boot_fs="ext4")
            etc = Path(temp_dir, "etc")
            etc.mkdir()

            filesystems.fstab(ctx)

            lines = (etc / "fstab").read_text().splitlines()
            self.assertTrue(
                any(line.startswith("UUID=root-uuid / ext4 ") for line in lines)
            )
            self.assertTrue(
                any(line.startswith("UUID=boot-uuid /boot ext4 ") for line in lines)
            )
            self.assertFalse(any("UUID=boot-uuid / ext4" in line for line in lines))

    def test_btrfs_root_fstab_uses_its_uuid_with_ext4_vim4_boot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir, fs="btrfs", boot_fs="ext4")
            etc = Path(temp_dir, "etc")
            etc.mkdir()

            filesystems.fstab(ctx)

            lines = (etc / "fstab").read_text().splitlines()
            self.assertTrue(
                any(line.startswith("UUID=root-uuid / btrfs ") for line in lines)
            )
            self.assertTrue(
                any(line.startswith("UUID=boot-uuid /boot ext4 ") for line in lines)
            )
            self.assertFalse(any("UUID=boot-uuid / btrfs" in line for line in lines))

    def test_net_fstab_marks_entries_and_omits_local_boot_mount(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ctx = self.make_context(temp_dir, net=True)
            etc = Path(temp_dir, "etc")
            etc.mkdir()

            filesystems.fstab(ctx)

            lines = (etc / "fstab").read_text().splitlines()
            self.assertTrue(lines)
            self.assertTrue(all("_netdev" in line for line in lines))
            self.assertFalse(any("/boot" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
