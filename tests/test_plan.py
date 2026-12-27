from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

from mkimg.plan import Boot, Disk, Hook, Part, Profile, Write
from mkimg.plan import describe, load, stages, validate
from mkimg.rootfs import permission_map


def make_profile(
    *, disk: Disk | tuple[Disk, ...] | None = None, hooks: tuple[Hook, ...] = ()
) -> Profile:
    selected_disk = disk or Disk(
        parts=(
            Part("boot", "0%", "32M", hint="fat32"),
            Part("root", "32M", "100%", hint="btrfs"),
        )
    )
    return Profile(
        "aarch64",
        "desktop",
        "Beryllium-Test-{version}",
        selected_disk,
        Boot("grub", cmdline="root=UUID={root_uuid}"),
        hooks=hooks,
    )


def prepare_config(path: Path) -> Path:
    (path / "packages.aarch64").write_text("base\n", encoding="utf-8")
    (path / "pacman.conf.aarch64").write_text("[options]\n", encoding="utf-8")
    return path


class RecordTests(unittest.TestCase):
    def test_records_normalize_sequences_and_are_frozen(self) -> None:
        part = Part("boot", "0%", "32M", flags=["boot", "esp"])
        disk = Disk(parts=[part], writes=[])
        profile = make_profile(disk=disk)

        self.assertEqual(part.flags, ("boot", "esp"))
        self.assertEqual(disk.parts, (part,))
        self.assertEqual(disk.writes, ())
        self.assertEqual(profile.disks, (disk,))
        with self.assertRaises(FrozenInstanceError):
            part.name = "changed"  # type: ignore[misc]

    def test_profile_disks_preserves_disk_order(self) -> None:
        first = Disk(parts=(Part("boot", "0%", "32M"),), name="bootdisk")
        second = Disk(parts=(Part("root", "32M", "100%"),), name="rootdisk")

        self.assertEqual(make_profile(disk=(first, second)).disks, (first, second))


class ValidationTests(unittest.TestCase):
    def test_describe_preserves_multiline_extlinux_boot_suffix_verbatim(self) -> None:
        suffix = "overlay_prefix=/overlays/\noverlays=board.dtbo\n"
        profile = replace(make_profile(), boot=Boot("extlinux", suffix=suffix))
        with tempfile.TemporaryDirectory() as temporary:
            plan = describe(profile, prepare_config(Path(temporary)), "test")

        self.assertEqual(plan["boot"][0]["suffix"], suffix)

    def test_validate_rejects_nul_in_boot_suffix(self) -> None:
        profile = replace(
            make_profile(), boot=Boot("extlinux", suffix="overlay=board\x00.dtbo")
        )
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "boot suffix contains a NUL byte"):
                validate(profile, prepare_config(Path(temporary)))

    def test_validate_rejects_newline_in_disk_output_suffix(self) -> None:
        profile = make_profile()
        disk = replace(profile.disks[0], suffix="image\nbackup")
        profile = replace(profile, disk=disk)
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "unsafe disk suffix"):
                validate(profile, prepare_config(Path(temporary)))

    def test_validate_rejects_missing_package_input(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "packages list.*packages.aarch64"):
                validate(make_profile(), Path(temporary))

    def test_validate_accepts_safe_local_write_and_hook(self) -> None:
        hook = Hook("staged", "sample-hook", lambda _ctx: None, requires=("profile",))
        with tempfile.TemporaryDirectory() as temporary:
            config = prepare_config(Path(temporary))
            (config / "firmware.bin").write_bytes(b"abc")
            disk = Disk(
                parts=(
                    Part("fsbl", "0%", "16M"),
                    Part("boot", "16M", "32M", hint="fat32"),
                    Part("root", "32M", "100%", hint="btrfs"),
                ),
                writes=(Write("firmware.bin", target="fsbl", length=3),),
            )

            validate(make_profile(disk=disk, hooks=(hook,)), config)

    def test_validate_rejects_missing_local_write_source(self) -> None:
        disk = Disk(
            parts=(
                Part("fsbl", "16M", "32M"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write("missing.bin", target="fsbl"),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "missing.*missing.bin"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_source_path_escape(self) -> None:
        disk = Disk(
            parts=(
                Part("fsbl", "16M", "32M"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write("../outside.bin", target="fsbl"),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "unsafe.*path"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_write_past_source_end(self) -> None:
        disk = Disk(
            parts=(
                Part("fsbl", "16M", "32M"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write("firmware.bin", target="fsbl", source_offset=2, length=2),),
        )
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / "firmware.bin").write_bytes(b"abc")

            with self.assertRaisesRegex(ValueError, "source bounds"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_duplicate_roles_across_disks(self) -> None:
        first = Disk(parts=(Part("root", "32M", "100%", hint="btrfs"),), name="one")
        second = Disk(parts=(Part("root", "32M", "100%", hint="btrfs"),), name="two")

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "duplicate.*root"):
                validate(
                    make_profile(disk=(first, second)), prepare_config(Path(temporary))
                )

    def test_validate_rejects_write_to_filesystem_partition(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M", hint="fat32"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write(b"x", target="boot"),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "raw partition"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_bounds_boot_code_write(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M", hint="fat32"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write(b"x" * 447, offset=0, boot_code=True),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "boot.code"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_early_write_to_partition_not_yet_created(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M", hint="fat32"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            first_pass=1,
            early_writes=(Write(b"x", target="root"),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "early.*root"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_checks_seed_only_in_host_mode(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M", hint="fat32"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            seed="seed.img",
        )

        with tempfile.TemporaryDirectory() as temporary:
            validate(
                make_profile(disk=disk), prepare_config(Path(temporary)), host=False
            )
            with self.assertRaisesRegex(ValueError, "seed.*seed.img"):
                validate(
                    make_profile(disk=disk), prepare_config(Path(temporary)), host=True
                )

    def test_validate_rejects_bad_table_field(self) -> None:
        disk = Disk(parts=(Part("boot", "16M", "32M"),), table="mbr")

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "table"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_duplicate_output_suffixes(self) -> None:
        boot_disk = Disk(
            parts=(Part("boot", "16M", "32M", hint="fat32"),),
            name="bootdisk",
            size_kib=100_000,
        )
        root_disk = Disk(
            parts=(Part("root", "32M", "100%", hint="btrfs"),),
            name="rootdisk",
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "colliding output"):
                validate(
                    make_profile(disk=(boot_disk, root_disk)),
                    prepare_config(Path(temporary)),
                )

    def test_validate_rejects_overlapping_partition_bounds(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M", hint="fat32"),
                Part("root", "31M", "100%", hint="btrfs"),
            )
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "partition bounds overlap"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_write_past_partition_end(self) -> None:
        disk = Disk(
            parts=(
                Part("fsbl", "16M", "16.001M"),
                Part("root", "32M", "100%", hint="btrfs"),
            ),
            writes=(Write(b"x" * 1001, target="fsbl"),),
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "raw partition bounds"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_rejects_raw_boot_partition(self) -> None:
        disk = Disk(
            parts=(
                Part("boot", "16M", "32M"),
                Part("root", "32M", "100%", hint="btrfs"),
            )
        )

        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "boot.*filesystem hint"):
                validate(make_profile(disk=disk), prepare_config(Path(temporary)))

    def test_validate_accepts_boot_filesystem_hints(self) -> None:
        for hint in ("fat12", "fat32", "ext4"):
            with self.subTest(hint=hint):
                disk = Disk(
                    parts=(
                        Part("boot", "16M", "32M", hint=hint),
                        Part("root", "32M", "100%", hint="root"),
                    )
                )
                with tempfile.TemporaryDirectory() as temporary:
                    validate(make_profile(disk=disk), prepare_config(Path(temporary)))


class PlanningTests(unittest.TestCase):
    def test_describe_exposes_expanded_permissions_at_top_level(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            description = describe(
                make_profile(), prepare_config(Path(temporary)), "fixed"
            )

        self.assertEqual(description["permissions"], permission_map("desktop"))
        self.assertEqual(description["profile"]["permissions"], "desktop")

    def test_stages_are_the_contract_order(self) -> None:
        self.assertEqual(
            stages(make_profile()),
            (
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
            ),
        )

    def test_describe_is_json_ready_ordered_and_does_not_run_hooks(self) -> None:
        invoked: list[bool] = []
        hook = Hook(
            "staged",
            "inspect-only",
            lambda _ctx: invoked.append(True),
            requires=("root",),
        )
        profile = make_profile(
            disk=Disk(
                parts=(
                    Part("boot", "16M", "32M", hint="fat32"),
                    Part("root", "32M", "100%", hint="btrfs"),
                ),
                writes=(Write(b"abc", target="disk", offset=32768),),
            ),
            hooks=(hook,),
        )
        with tempfile.TemporaryDirectory() as temporary:
            first = describe(profile, prepare_config(Path(temporary)), "2026-01-02")
            second = describe(profile, prepare_config(Path(temporary)), "2026-01-02")

        self.assertEqual(first, second)
        json.dumps(first, sort_keys=True)
        self.assertEqual(invoked, [])
        self.assertEqual(first["unresolved_uuids"], ["boot", "root"])
        self.assertIn("inspect-only", str(first["actions"]))
        self.assertEqual(first["profile"]["name"], "Beryllium-Test-2026-01-02")

    def test_describe_places_replacements_before_rootfs_measurement(self) -> None:
        base_profile = make_profile()
        profile = Profile(
            base_profile.arch,
            base_profile.edition,
            base_profile.name,
            base_profile.disk,
            base_profile.boot,
            replacements=(("nvram.txt", "usr/lib/firmware/board.txt"),),
        )
        with tempfile.TemporaryDirectory() as temporary:
            config = prepare_config(Path(temporary))
            (config / "nvram.txt").write_text("replacement", encoding="utf-8")
            plan = describe(profile, config, "fixed")

        action_names = [action["action"] for action in plan["actions"]]
        self.assertLess(
            action_names.index("replace_staged_file"),
            action_names.index("measure_rootfs"),
        )
        self.assertEqual(
            plan["required_inputs"],
            [
                {"kind": "packages", "path": "packages.aarch64"},
                {"kind": "pacman_config", "path": "pacman.conf.aarch64"},
                {
                    "kind": "replacement",
                    "path": "nvram.txt",
                    "target": "usr/lib/firmware/board.txt",
                },
            ],
        )

    def test_describe_orders_replacements_hooks_and_measurement(self) -> None:
        hook = Hook("staged", "after-replacement", lambda _ctx: None)
        profile = replace(
            make_profile(hooks=(hook,)),
            replacements=(("nvram.txt", "usr/lib/firmware/board.txt"),),
        )
        with tempfile.TemporaryDirectory() as temporary:
            config = prepare_config(Path(temporary))
            (config / "nvram.txt").write_text("replacement", encoding="utf-8")
            plan = describe(profile, config, "fixed")

        actions = plan["actions"]
        names = [action["action"] for action in actions]
        replacement_index = names.index("replace_staged_file")
        hook_index = names.index("hook")
        measure_index = names.index("measure_rootfs")

        self.assertLess(names.index("prepare_rootfs"), replacement_index)
        self.assertLess(replacement_index, hook_index)
        self.assertLess(hook_index, measure_index)
        self.assertLess(measure_index, names.index("create_image"))
        self.assertEqual(actions[replacement_index]["stage"], "prepare")
        self.assertEqual(actions[hook_index]["stage"], "staged")
        self.assertEqual(actions[measure_index]["stage"], "layout")

    def test_load_requires_profile_export(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = prepare_config(Path(temporary))
            (config / "profile.py").write_text("value = 1\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "profile"):
                load(config)


if __name__ == "__main__":
    unittest.main()
