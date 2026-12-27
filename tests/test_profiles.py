"""Check every Beryllium board against its expected disk and boot recipes."""

import json
import os
from pathlib import Path
import unittest

from mkimg import edk2, jupiter, k1, plain, rock4, rockchip, sunxi, vim4
from mkimg import plan


# Keep the expected inventory independent of profile discovery. Each row gives
# the disk recipe, ordered boot writers and boards sharing that combination.
BOARD_GROUPS = (
    (plain(), "update", "cpi4-image edge2-cinnamon-image"),
    (plain(), "extlinux update", "rpi3-image rpi4-image rpi5-image"),
    (jupiter(), "update", "milkv-jupiter-image"),
    (k1(), "update", "muse-pi-pro-image opi-r2s opi-rv2"),
    (sunxi(), "update", "opi-zero2w-image opi-zero3-image"),
    (rock4(), "extlinux", "rock4c-plus-image rock4c-plus-image-headless"),
    (rockchip(end="200M"), "extlinux", "nova-image-uboot"),
    (rockchip(), "extlinux", "rock5d-image"),
    (
        rockchip(),
        "update",
        """
        dtv-cm5-image nx5-image opi-cm5-image opi-cm5-image-headless
        opi-cm5-tablet-image opi5-pro-image opi5b-image r58x-4g-image
        r58x-pro-image radxa-cm5-image radxa-zero3e-image
        radxa-zero3e-image-headless rock5c-image rock5c-image-headless rock5t-image
    """,
    ),
    (edk2("fydetab-duo"), "grub", "fydetabduo-image"),
    (edk2("itx-3588j"), "grub", "itx-3588j-image itx-3588j-image-headless"),
    (edk2("indiedroid-nova"), "grub", "nova-image nova-image-headless"),
    (edk2("orangepi-5"), "grub", "opi5-image"),
    (edk2("orangepi-5-max"), "grub", "opi5-max-image"),
    (edk2("orangepi-5-ultra"), "grub", "opi5-ultra-image opi5-ultra-image-headless"),
    (edk2("orangepi-5plus"), "extlinux grub", "opi5plus-image"),
    (edk2("orion-o6", seed="blank_bios.img"), "grub", "orion-o6-image"),
    (edk2("r58-mini"), "extlinux grub", "r58s-image"),
    (edk2("r58x"), "grub", "r58x-image"),
    (edk2("rock-5a"), "extlinux grub", "rock5a-image"),
    (edk2("rock-5b"), "grub", "rock5b-image"),
    (edk2("rock-5bplus"), "grub", "rock5bp-image rock5bp-image-headless"),
    (edk2("rock-5-itx"), "extlinux grub", "rock5itx-image"),
    (vim4(), "extlinux", "vim4-image"),
)


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        explicit = os.environ.get("MKIMAGE_IMAGES_REPO")
        cls.images_repo = (
            Path(explicit).expanduser()
            if explicit
            else Path(__file__).resolve().parents[2] / "images"
        )
        if not cls.images_repo.is_dir():
            raise AssertionError("images repository not found; set MKIMAGE_IMAGES_REPO")

    def test_inventory(self):
        expected = [name for _, _, names in BOARD_GROUPS for name in names.split()]
        actual = [
            p.parent.name for p in self.images_repo.glob("*/profile.py") if p.is_file()
        ]
        self.assertCountEqual(actual, expected)

    def test_board_profiles(self):
        for disk, writers, names in BOARD_GROUPS:
            for board in names.split():
                with self.subTest(board=board):
                    config = self.images_repo / board
                    profile = plan.load(config)
                    description = plan.describe(profile, config, "2031-02-03")
                    json.dumps(description, allow_nan=False)
                    self.assertEqual(profile.disk, disk)
                    boots = (
                        profile.boot
                        if isinstance(profile.boot, tuple)
                        else (profile.boot,)
                    )
                    self.assertEqual([boot.kind for boot in boots], writers.split())
                    self.assertEqual(profile.fs, "btrfs")
                    self.assertEqual(profile.name.count("{version}"), 1)
                    if disk in (k1(), jupiter()):
                        arch = "riscv64"
                        preset = "k1" if disk == k1() else "jupiter"
                    else:
                        arch = "aarch64"
                        preset = (
                            "headless" if board.endswith("-headless") else "desktop"
                        )
                    self.assertEqual(profile.arch, arch)
                    self.assertEqual(profile.permissions, preset)
                    self.assertIsInstance(description["permissions"], dict)
                    self.assertTrue(description["permissions"])
                    self.assertTrue((config / f"packages.{arch}").is_file())
                    self.assertTrue((config / f"pacman.conf.{arch}").is_file())

    def test_mainline_vim4(self):
        config = self.images_repo / "vim4-image"
        profile = plan.load(config)
        self.assertEqual(profile.disk.parts[0].end, "528M")
        self.assertEqual(profile.disk.parts[1].start, "528M")
        self.assertGreaterEqual(profile.slack_kib, 524288)
        self.assertEqual((profile.boot_fs, profile.boot_mount), ("ext4", "/boot"))
        self.assertEqual(profile.metadata.match, "BOARD=VIM4")
        lines = {line.strip() for line in profile.boot.text.splitlines()}
        self.assertTrue(
            {
                "kernel /vmlinuz-linux",
                "initrd /initramfs-linux.img",
                "fdt /dtbs/amlogic/amlogic-t7-a311d2-khadas-vim4.dtb",
                "menu background /beryllium.bmp",
            }
            <= lines
        )
        packages = set((config / "packages.aarch64").read_text().splitlines())
        self.assertTrue({"linux", "linux-headers", "beryllium-logo"} <= packages)
        self.assertFalse(
            {"linux-vim", "linux-vim-headers", "vim4-post-install"} & packages
        )
        for logo in ("boot/beryllium.bmp", "usr/share/fenix/logo.bmp"):
            self.assertEqual((config / "alarmimg" / logo).read_bytes()[:2], b"BM")


if __name__ == "__main__":
    unittest.main()
