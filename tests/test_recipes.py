import importlib.util
from pathlib import Path
import unittest

from mkimg.recipes import (
    edk2,
    extlinux,
    grub,
    jupiter,
    k1,
    plain,
    rock4,
    rockchip,
    sunxi,
    update,
    vim4,
)


class DiskRecipeTests(unittest.TestCase):
    def test_edk2_preserves_seeded_partition_geometry(self):
        disk = edk2("rock-5b")
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(
            disk.seed,
            "/usr/share/edk2/devel/rock-5b/rock-5b_UEFI_Release_latest.img",
        )
        self.assertEqual(disk.table, "gpt")
        self.assertEqual(parts["boot"].start, "9M")
        self.assertEqual(parts["boot"].end, "32M")
        self.assertEqual(parts["boot"].hint, "fat32")
        self.assertEqual(parts["boot"].flags, ("boot", "esp"))
        self.assertEqual(parts["root"].start, "32M")
        self.assertEqual(parts["root"].end, "100%")
        self.assertEqual(parts["root"].hint, "root")
        self.assertEqual(parts["root"].label, "primary")

    def test_edk2_accepts_a_profile_local_seed(self):
        disk = edk2("orion-o6", seed="blank_bios.img")

        self.assertEqual(disk.seed, "blank_bios.img")

    def test_rockchip_preserves_loader_offsets_and_override_boundary(self):
        disk = rockchip()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "gpt")
        self.assertEqual(parts["boot"].start, "16M")
        self.assertEqual(parts["boot"].end, "528M")
        self.assertEqual(parts["root"].start, "528M")
        self.assertEqual(
            [(write.source, write.offset) for write in disk.writes],
            [("idbloader.img", 64 * 512), ("u-boot.itb", 16384 * 512)],
        )

        nova = rockchip(end="200M")
        nova_parts = {part.name: part for part in nova.parts}
        self.assertEqual(nova_parts["boot"].end, "200M")
        self.assertEqual(nova_parts["root"].start, "200M")

    def test_plain_layout_has_fat_boot_and_root_last(self):
        disk = plain()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "gpt")
        self.assertEqual(parts["boot"].start, "0%")
        self.assertEqual(parts["boot"].end, "512M")
        self.assertEqual(parts["boot"].hint, "fat32")
        self.assertEqual(parts["boot"].flags, ("boot", "esp"))
        self.assertEqual(parts["root"].start, "512M")
        self.assertEqual(parts["root"].end, "100%")
        self.assertEqual(disk.writes, ())

    def test_k1_keeps_two_pass_layout_and_marks_fsbl_bootable(self):
        disk = k1()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "gpt")
        self.assertEqual(disk.first_pass, 4)
        self.assertEqual(
            [(part.name, part.start, part.end) for part in disk.parts[:4]],
            [
                ("fsbl", "128KiB", "384KiB"),
                ("env", "384KiB", "448KiB"),
                ("opensbi", "1MiB", "2MiB"),
                ("uboot", "2MiB", "4MiB"),
            ],
        )
        self.assertEqual(parts["fsbl"].flags, ("boot", "esp"))
        self.assertEqual(parts["boot"].start, "32M")
        self.assertEqual(parts["boot"].end, "544M")
        self.assertEqual(parts["root"].start, "544")
        self.assertEqual(
            [
                (write.source, write.target, write.offset, write.boot_code)
                for write in disk.early_writes
            ],
            [("bootinfo_sd.bin", "disk", 0, True)],
        )
        self.assertEqual(
            [(write.source, write.target) for write in disk.writes],
            [
                ("FSBL.bin", "fsbl"),
                ("env.bin", "env"),
                ("fw_dynamic.itb", "opensbi"),
                ("u-boot.itb", "uboot"),
            ],
        )

    def test_sunxi_uses_msdos_boot_flag_and_8k_seek(self):
        disk = sunxi()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "msdos")
        self.assertEqual(parts["boot"].start, "16M")
        self.assertEqual(parts["boot"].end, "528M")
        self.assertEqual(parts["boot"].flags, ("boot",))
        self.assertEqual(
            [(write.source, write.offset) for write in disk.writes],
            [("u-boot-sunxi-with-spl.bin", 8 * 1024)],
        )

    def test_rock4_keeps_mib_spelling_and_all_three_seek_offsets(self):
        disk = rock4()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "gpt")
        self.assertEqual(parts["boot"].start, "32Mib")
        self.assertEqual(parts["boot"].end, "544M")
        self.assertEqual(parts["root"].start, "544M")
        self.assertEqual(
            [(write.source, write.offset) for write in disk.writes],
            [
                ("idbloader.img", 64 * 512),
                ("uboot.img", 16384 * 512),
                ("trust.img", 24576 * 512),
            ],
        )

    def test_vim4_preserves_msdos_boot_flag_and_signed_blob_gap(self):
        disk = vim4()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "msdos")
        self.assertEqual(parts["boot"].start, "16M")
        self.assertEqual(parts["boot"].end, "528M")
        self.assertEqual(parts["boot"].hint, "ext4")
        self.assertEqual(parts["boot"].flags, ("boot",))
        self.assertEqual(
            [
                (
                    write.source,
                    write.target,
                    write.offset,
                    write.source_offset,
                    write.length,
                    write.boot_code,
                )
                for write in disk.writes
            ],
            [
                ("u-boot.bin.sd.bin.signed", "disk", 0, 0, 442, True),
                ("u-boot.bin.sd.bin.signed", "disk", 512, 512, None, False),
            ],
        )

    def test_jupiter_offsets_are_bytes_and_not_k1_partition_targets(self):
        disk = jupiter()
        parts = {part.name: part for part in disk.parts}

        self.assertEqual(disk.table, "gpt")
        self.assertEqual(parts["boot"].start, "32M")
        self.assertEqual(parts["boot"].end, "544M")
        self.assertEqual(parts["root"].start, "544M")
        self.assertEqual(
            [(write.source, write.target, write.offset) for write in disk.writes],
            [
                ("bootinfo_sd.bin", "disk", 0),
                ("FSBL.bin", "disk", 256 * 512),
                ("u-boot-env-default.bin", "disk", 768 * 512),
                ("u-boot-opensbi.itb", "disk", 1664 * 512),
            ],
        )
        self.assertTrue(disk.writes[0].boot_code)
        self.assertTrue(all(write.target == "disk" for write in disk.writes))


class BootRecipeTests(unittest.TestCase):
    def test_grub_preserves_cmdline_and_optional_dtb(self):
        boot = grub("quiet", dtb="dtbs/board.dtb")

        self.assertEqual(boot.kind, "grub")
        self.assertEqual(boot.cmdline, "quiet")
        self.assertEqual(boot.dtb, "dtbs/board.dtb")

    def test_extlinux_preserves_text_cmdline_and_suffix(self):
        boot = extlinux("label Board\n", "rootwait", suffix="timeout 5\n")

        self.assertEqual(boot.kind, "extlinux")
        self.assertEqual(boot.text, "label Board\n")
        self.assertEqual(boot.cmdline, "rootwait")
        self.assertEqual(boot.suffix, "timeout 5\n")

    def test_update_preserves_payload(self):
        boot = update("U_BOOT_IS_SETUP='true'\n")

        self.assertEqual(boot.kind, "update")
        self.assertEqual(boot.text, "U_BOOT_IS_SETUP='true'\n")


class HistoricalSplitFixtureTests(unittest.TestCase):
    def test_historical_split_fixture_models_two_images(self):
        fixture = Path(__file__).parent / "fixtures" / "r58x-split" / "profile.py"
        spec = importlib.util.spec_from_file_location("r58x_split_profile", fixture)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        profile = module.profile

        self.assertEqual(profile.name, "BredOS-ARM-r58x-{version}")
        self.assertEqual(
            (profile.fs, profile.boot_fs, profile.boot_mount),
            ("btrfs", "fat32", "/boot"),
        )
        self.assertEqual(len(profile.disks), 2)
        boot_disk, root_disk = profile.disks
        self.assertEqual(
            (boot_disk.name, boot_disk.suffix, boot_disk.size_kib),
            ("boot", "_BOOT", 150000),
        )
        self.assertEqual((root_disk.name, root_disk.suffix), ("rootfs", "_ROOTFS"))
        self.assertEqual(boot_disk.parts[0].start, "16M")
        self.assertEqual(boot_disk.parts[0].end, "150M")
        self.assertEqual(boot_disk.parts[0].flags, ("boot", "esp"))
        self.assertEqual(boot_disk.writes[0].offset, 64 * 512)
        self.assertEqual(boot_disk.writes[1].offset, 16384 * 512)
        self.assertEqual(root_disk.parts[0].name, "root")
        self.assertEqual(root_disk.parts[0].start, "0%")
        self.assertEqual(profile.boot.kind, "extlinux")
        self.assertEqual(
            profile.boot.text,
            "label BredOS ARM\n"
            "    kernel /vmlinuz-linux-rockchip\n"
            "    initrd /initramfs-linux-rockchip.img\n"
            "    fdt /dtbs/rockchip/rk3588-blueberry-edge-v10-linux.dtb\n"
            "\n",
        )
        self.assertEqual(
            profile.boot.cmdline,
            "earlycon=uart8250,mmio32,0xfeb50000 console=ttyFIQ0 console=tty1 "
            "consoleblank=0 loglevel=0 panic=10 rootwait rw init=/sbin/init "
            "rootflags=subvol=@ rootfstype=btrfs cgroup_enable=cpuset "
            "cgroup_memory=1 cgroup_enable=memory swapaccount=1 "
            "irqchip.gicv3_pseudo_nmi=0 switolb=1 coherent_pool=2M",
        )


if __name__ == "__main__":
    unittest.main()
