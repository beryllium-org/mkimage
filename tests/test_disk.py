import json
import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mkimg import disk


class FakeContext:
    def __init__(self, base: Path, disk_plan: SimpleNamespace, table_factory):
        self.config = base / "config"
        self.run_dir = base / "run"
        self.config.mkdir(exist_ok=True)
        self.run_dir.mkdir()
        self.profile = SimpleNamespace(disks=(disk_plan,), fs="btrfs", slack_kib=0)
        self.images = {}
        self.volumes = {}
        self.events = []
        self.calls = []
        self.partitions_created = {}
        self.table_factory = table_factory
        self.seed_identity = None
        self.seed_table = None

    def run(self, argv, *, capture=False, pass_fds=(), **kwargs):
        command = tuple(argv)
        self.calls.append((command, tuple(pass_fds)))
        self.events.append(command[0])
        if command[0] == "parted":
            key = os.fstat(pass_fds[0]).st_ino
            self.partitions_created[key] = self.partitions_created.get(
                key, 0
            ) + command.count("mkpart")
            if "msdos" in command and pass_fds:
                os.pwrite(pass_fds[0], b"M" * 66, 446)
            return None
        if command[0] == "sgdisk":
            return None
        if command[0] == "sfdisk":
            info = os.fstat(pass_fds[0])
            if self.seed_identity == (info.st_dev, info.st_ino):
                return json.dumps(self.seed_table)
            count = self.partitions_created.get(info.st_ino, 0)
            return json.dumps(self.table_factory(count))
        raise AssertionError(f"unexpected command: {command[0]}")


def gpt_table(count: int) -> dict:
    all_parts = [
        {
            "start": 2048,
            "size": 2048,
            "type": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
            "name": "boot",
        },
        {"start": 4096, "size": 12255, "type": "linux", "name": "root"},
    ]
    return {
        "partitiontable": {
            "label": "gpt",
            "unit": "sectors",
            "sectorsize": 512,
            "firstlba": 34,
            "lastlba": 16350,
            "partitions": all_parts[:count],
        }
    }


class DiskLayoutTests(unittest.TestCase):
    def make_context(
        self,
        base: Path,
        *,
        writes=(),
        table_factory=gpt_table,
        table="gpt",
        parts=None,
        first_pass=0,
        early_writes=(),
        seed=None,
        size_kib=8192,
    ):
        disk_plan = SimpleNamespace(
            name="system",
            suffix="",
            parts=tuple(
                parts
                or (
                    SimpleNamespace(
                        name="boot",
                        start="1M",
                        end="2M",
                        hint="fat32",
                        flags=(),
                        label="boot",
                    ),
                    SimpleNamespace(
                        name="root",
                        start="2M",
                        end="7999K",
                        hint="root",
                        flags=(),
                        label="root",
                    ),
                )
            ),
            writes=tuple(writes),
            table=table,
            seed=seed,
            first_pass=first_pass,
            early_writes=tuple(early_writes),
            size_kib=size_kib,
        )
        return FakeContext(base, disk_plan, table_factory)

    def test_attach_volume_closes_if_second_verification_fails(self):
        owned = Mock()
        owned.verify.side_effect = RuntimeError("verification failed")
        with patch("mkimg.volume.Volume.attach", return_value=owned):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                disk._attach_volume(10, 512, 512)
        owned.close.assert_called_once_with()

    def test_second_verification_failure_releases_both_owned_fds(self):
        from mkimg.volume import Volume

        backing = SimpleNamespace(st_dev=1, st_ino=2, st_rdev=0)
        owned = Volume(31, 20, backing, 0, 512, 3, 0)
        with patch("mkimg.volume.Volume.attach", return_value=owned), patch(
            "mkimg.volume.Volume.verify", side_effect=RuntimeError("bad status")
        ), patch("mkimg.volume.os.close") as close:
            with self.assertRaisesRegex(RuntimeError, "bad status"):
                disk._attach_volume(10, 0, 512)
        self.assertEqual(
            close.call_args_list, [unittest.mock.call(31), unittest.mock.call(20)]
        )
        self.assertEqual((owned.fd, owned._backing_fd), (-1, -1))

    def test_registration_failure_closes_unregistered_volume(self):
        class RejectingDict(dict):
            def __setitem__(self, key, value):
                raise RuntimeError("registration failed")

        with tempfile.TemporaryDirectory() as temp:
            ctx = self.make_context(Path(temp))
            ctx.volumes = RejectingDict()
            owned = Mock()
            with patch("mkimg.disk._attach_volume", return_value=owned):
                with self.assertRaisesRegex(RuntimeError, "registration failed"):
                    disk.layout(ctx, 4096)
            owned.close.assert_called_once_with()
            self.assertEqual(ctx.volumes, {})

    def test_signal_is_deferred_until_volume_is_registered(self):
        with tempfile.TemporaryDirectory() as temp:
            ctx = self.make_context(Path(temp))
            owned = Mock()
            original_mask = {signal.SIGUSR1}
            active = set(original_mask)
            watched = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT}

            def mask(how, signals):
                if how == signal.SIG_BLOCK:
                    self.assertTrue(watched.issubset(signals))
                    active.update(signals)
                    return original_mask
                self.assertEqual(how, signal.SIG_SETMASK)
                self.assertEqual(signals, original_mask)
                self.assertIs(ctx.volumes.get("boot"), owned)
                active.clear()
                active.update(signals)
                # Simulate delivery of a pending termination at unmask.
                raise KeyboardInterrupt()

            def attach(*args):
                self.assertTrue(watched.issubset(active))
                return owned

            with patch("mkimg.disk._attach_volume", side_effect=attach), patch(
                "mkimg.disk.signal.pthread_sigmask", side_effect=mask
            ):
                with self.assertRaises(KeyboardInterrupt):
                    disk.layout(ctx, 4096)
            self.assertIs(ctx.volumes["boot"], owned)
            owned.close.assert_not_called()  # Runtime owns it now.
            self.assertEqual(active, original_mask)

    def test_real_interrupt_is_delivered_after_registration(self):
        class Interrupted(Exception):
            pass

        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum=signum), tempfile.TemporaryDirectory() as temp:
                ctx = self.make_context(Path(temp))
                owned = Mock()

                def interrupt(received, frame):
                    raise Interrupted(received)

                def attach(*args):
                    signal.raise_signal(signum)
                    return owned

                previous = signal.signal(signum, interrupt)
                try:
                    with patch("mkimg.disk._attach_volume", side_effect=attach):
                        with self.assertRaises(Interrupted):
                            disk.layout(ctx, 4096)
                finally:
                    signal.signal(signum, previous)
                self.assertIs(ctx.volumes["boot"], owned)
                owned.close.assert_not_called()

    def test_drift_rejected_before_attach(self):
        for field, value in (("size", 2047), ("type", "wrong"), ("bootable", True)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)

                def changed(count):
                    result = gpt_table(count)
                    if (base / "run/system.img").exists():
                        result["partitiontable"]["partitions"][0][field] = value
                    return result

                ctx = self.make_context(base, table_factory=changed)
                with patch("mkimg.disk._attach_volume") as attach:
                    with self.assertRaisesRegex(ValueError, "resolved layout"):
                        disk.layout(ctx, 4096)
                    attach.assert_not_called()

    def test_layout_accepts_first_usable_gpt_sector_34_and_uses_pinned_fd(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            payload = base / "config" / "payload.bin"
            payload.write_bytes(b"x")
            write = SimpleNamespace(
                source="payload.bin",
                target="disk",
                offset=34 * 512,
                source_offset=0,
                length=1,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))
            attached = []

            def attach(fd, offset, length):
                self.assertTrue(os.path.isfile(f"/proc/self/fd/{fd}"))
                attached.append((offset, length))
                return SimpleNamespace(verify=lambda: None)

            with patch("mkimg.disk._attach_volume", side_effect=attach):
                disk.layout(ctx, 4096)

            self.assertEqual(len(attached), 2)
            self.assertEqual(ctx.images["system"], ctx.run_dir / "system.img")
            self.assertTrue(
                any("/proc/self/fd/" in arg for argv, _ in ctx.calls for arg in argv)
            )
            self.assertTrue(
                all(
                    f"/proc/self/fd/{fds[0]}" in argv
                    for argv, fds in ctx.calls
                    if argv[0] in {"parted", "sfdisk"}
                )
            )

    def test_source_overrun_is_rejected_before_creating_an_image_or_running_commands(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"short")
            write = SimpleNamespace(
                source="payload.bin",
                target="disk",
                offset=2048 * 512,
                source_offset=0,
                length=6,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))

            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

            self.assertEqual(ctx.calls, [])
            self.assertEqual(list(ctx.run_dir.iterdir()), [])

    def test_disk_write_into_primary_gpt_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"x")
            write = SimpleNamespace(
                source="payload.bin",
                target="disk",
                offset=512,
                source_offset=0,
                length=1,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))

            with patch("mkimg.disk._attach_volume") as attach:
                with self.assertRaises(ValueError):
                    disk.layout(ctx, 4096)

            attach.assert_not_called()

    def test_disk_write_into_backup_gpt_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"x")
            write = SimpleNamespace(
                source="payload.bin",
                target="disk",
                offset=16351 * 512,
                source_offset=0,
                length=1,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))

            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

    def test_boot_code_cannot_extend_into_mbr_partition_table_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            write = SimpleNamespace(
                source=b"B" * 447,
                target="disk",
                offset=0,
                source_offset=0,
                length=None,
                boot_code=True,
            )
            ctx = self.make_context(base, writes=(write,))

            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

            self.assertEqual(list(ctx.run_dir.iterdir()), [])

    def test_disk_gap_write_cannot_overwrite_a_partition(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"x")
            write = SimpleNamespace(
                source="payload.bin",
                target="disk",
                offset=2048 * 512,
                source_offset=0,
                length=1,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))

            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

    def test_named_raw_partition_write_is_bounded_and_read_back(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            payload = b"firmware"
            raw_part = SimpleNamespace(
                name="fsbl", start="1M", end="2M", hint="", flags=(), label="fsbl"
            )
            write = SimpleNamespace(
                source=payload,
                target="fsbl",
                offset=7,
                source_offset=0,
                length=len(payload),
                boot_code=False,
            )

            def raw_table(count: int) -> dict:
                return {
                    "partitiontable": {
                        "label": "gpt",
                        "unit": "sectors",
                        "sectorsize": 512,
                        "firstlba": 34,
                        "lastlba": 16350,
                        "partitions": [
                            {
                                "start": 2048,
                                "size": 2048,
                                "type": "linux",
                                "name": "fsbl",
                            }
                        ][:count],
                    }
                }

            ctx = self.make_context(
                base, parts=(raw_part,), writes=(write,), table_factory=raw_table
            )
            disk.layout(ctx, 4096)
            image = ctx.images["system"].read_bytes()
            self.assertEqual(
                image[2048 * 512 + 7 : 2048 * 512 + 7 + len(payload)], payload
            )
            self.assertEqual(ctx.volumes, {})

    def test_named_raw_partition_write_cannot_exceed_partition_bounds(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"x")
            raw_part = SimpleNamespace(
                name="fsbl", start="1M", end="2M", hint="", flags=(), label="fsbl"
            )
            write = SimpleNamespace(
                source="payload.bin",
                target="fsbl",
                offset=2048 * 512,
                source_offset=0,
                length=1,
                boot_code=False,
            )

            def raw_table(count: int) -> dict:
                return {
                    "partitiontable": {
                        "label": "gpt",
                        "unit": "sectors",
                        "sectorsize": 512,
                        "firstlba": 34,
                        "lastlba": 16350,
                        "partitions": [
                            {
                                "start": 2048,
                                "size": 2048,
                                "type": "linux",
                                "name": "fsbl",
                            }
                        ][:count],
                    }
                }

            ctx = self.make_context(
                base, parts=(raw_part,), writes=(write,), table_factory=raw_table
            )
            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

    def test_device_path_is_not_an_allowed_write_target(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "payload.bin").write_bytes(b"x")
            write = SimpleNamespace(
                source="payload.bin",
                target="/dev/loop0",
                offset=0,
                source_offset=0,
                length=1,
                boot_code=False,
            )
            ctx = self.make_context(base, writes=(write,))

            with self.assertRaises(ValueError):
                disk.layout(ctx, 4096)

            self.assertEqual(ctx.calls, [])

    def test_k1_early_boot_code_write_precedes_appending_remaining_partitions(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            (base / "config" / "bootinfo.bin").write_bytes(b"K1INFO")
            parts = tuple(
                SimpleNamespace(
                    name=name, start="1M", end="2M", hint="", flags=(), label=name
                )
                for name in ("fsbl", "env", "opensbi", "uboot", "boot", "root")
            )
            early = SimpleNamespace(
                source="bootinfo.bin",
                target="disk",
                offset=0,
                source_offset=0,
                length=6,
                boot_code=True,
            )

            def k1_table(count: int) -> dict:
                entries = [
                    {"start": start, "size": size, "type": "linux", "name": name}
                    for start, size, name in (
                        (256, 256, "fsbl"),
                        (768, 128, "env"),
                        (2048, 2048, "opensbi"),
                        (4096, 4096, "uboot"),
                        (8192, 2048, "boot"),
                        (10240, 6111, "root"),
                    )
                ][:count]
                return {
                    "partitiontable": {
                        "label": "gpt",
                        "unit": "sectors",
                        "sectorsize": 512,
                        "firstlba": 34,
                        "lastlba": 16350,
                        "partitions": entries,
                    }
                }

            ctx = self.make_context(
                base,
                parts=parts,
                first_pass=4,
                early_writes=(early,),
                table_factory=k1_table,
                size_kib=8192,
            )
            ctx.profile.fs = "btrfs"

            write_record = disk._write_record

            def record_early_write(record, fd):
                ctx.events.append("write")
                write_record(record, fd)

            with patch("mkimg.disk._write_record", side_effect=record_early_write):
                with patch(
                    "mkimg.disk._attach_volume",
                    return_value=SimpleNamespace(verify=lambda: None),
                ):
                    disk.layout(ctx, 4096)

            partition_calls = [argv for argv, _ in ctx.calls if argv[0] == "parted"]
            self.assertEqual(len(partition_calls), 4)
            for initial, remaining in (partition_calls[:2], partition_calls[2:]):
                self.assertIn("mklabel", initial)
                self.assertNotIn("mklabel", remaining)
            self.assertEqual(
                ctx.events,
                [
                    "parted",
                    "parted",
                    "sfdisk",  # sparse reference, no writes
                    "parted",
                    "sfdisk",
                    "write",
                    "parted",
                    "sfdisk",
                ],
            )
            self.assertIn(b"K1INFO", ctx.images["system"].read_bytes()[:16])

    def test_seed_p1_is_retained_and_backup_gpt_is_relocated_before_appending(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            config = base / "config"
            config.mkdir()
            seed_bytes = bytes((index % 239 for index in range(2 * 1024 * 1024)))
            seed_path = config / "seed.img"
            seed_path.write_bytes(seed_bytes)
            seed_partition = {
                "start": 2048,
                "size": 1024,
                "type": "linux",
                "uuid": "11111111-2222-3333-4444-555555555555",
                "name": "FIRMWARE",
            }
            source_table = {
                "partitiontable": {
                    "label": "gpt",
                    "unit": "sectors",
                    "sectorsize": 512,
                    "firstlba": 34,
                    "lastlba": 4094,
                    "partitions": [seed_partition],
                }
            }
            final_parts = [
                seed_partition,
                {"start": 4096, "size": 2048, "type": "linux", "name": "boot"},
                {"start": 6144, "size": 10207, "type": "linux", "name": "root"},
            ]

            def seeded_table(count: int) -> dict:
                return {
                    "partitiontable": {
                        "label": "gpt",
                        "unit": "sectors",
                        "sectorsize": 512,
                        "firstlba": 34,
                        "lastlba": 16350,
                        "partitions": final_parts[: count + 1],
                    }
                }

            ctx = self.make_context(
                base, seed="seed.img", table_factory=seeded_table, size_kib=8192
            )
            seed_stat = seed_path.stat()
            ctx.seed_identity = (seed_stat.st_dev, seed_stat.st_ino)
            ctx.seed_table = source_table

            with patch(
                "mkimg.disk._attach_volume",
                return_value=SimpleNamespace(verify=lambda: None),
            ):
                disk.layout(ctx, 4096)

            image = ctx.images["system"].read_bytes()
            p1_start = seed_partition["start"] * 512
            p1_length = seed_partition["size"] * 512
            self.assertEqual(
                image[p1_start : p1_start + p1_length],
                seed_bytes[p1_start : p1_start + p1_length],
            )
            sgdisk = next((argv, fds) for argv, fds in ctx.calls if argv[0] == "sgdisk")
            self.assertIn("-e", sgdisk[0])
            self.assertIn(f"/proc/self/fd/{sgdisk[1][0]}", sgdisk[0])
            parted = next(argv for argv, _ in ctx.calls if argv[0] == "parted")
            self.assertNotIn("mklabel", parted)

    def test_vim4_two_range_write_preserves_bytes_442_through_511(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "config").mkdir()
            blob = bytes((index % 251 for index in range(1024)))
            (base / "config" / "signed.bin").write_bytes(blob)
            writes = (
                SimpleNamespace(
                    source="signed.bin",
                    target="disk",
                    offset=0,
                    source_offset=0,
                    length=442,
                    boot_code=True,
                ),
                SimpleNamespace(
                    source="signed.bin",
                    target="disk",
                    offset=512,
                    source_offset=512,
                    length=None,
                    boot_code=False,
                ),
            )

            def msdos_table(count: int) -> dict:
                entries = [
                    {"start": 2048, "size": 4096, "type": "c", "name": "boot"},
                    {"start": 6144, "size": 10240, "type": "83", "name": "root"},
                ][:count]
                return {
                    "partitiontable": {
                        "label": "dos",
                        "unit": "sectors",
                        "sectorsize": 512,
                        "partitions": entries,
                    }
                }

            ctx = self.make_context(
                base,
                writes=writes,
                table_factory=msdos_table,
                table="msdos",
                size_kib=8192,
            )
            ctx.profile.fs = "ext4"

            with patch(
                "mkimg.disk._attach_volume",
                return_value=SimpleNamespace(verify=lambda: None),
            ):
                disk.layout(ctx, 4096)

            image = ctx.images["system"].read_bytes()
            self.assertEqual(image[:442], blob[:442])
            self.assertEqual(image[442:446], b"\x00" * 4)
            self.assertEqual(image[446:512], b"M" * 66)
            self.assertEqual(image[512:1024], blob[512:1024])


if __name__ == "__main__":
    unittest.main()
