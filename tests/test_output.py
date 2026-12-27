import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mkimg.output import publish


class FakeContext:
    def __init__(self, root, *, raw=False, fast=False, released=True, disks=None):
        self.root = Path(root)
        self.config = self.root / "config"
        self.out = self.root / "out"
        self.config.mkdir()
        self.out.mkdir()
        (self.config / "xze").write_text("trusted fixture", encoding="utf-8")
        self.version = "2026-12-26"
        self.raw = raw
        self.fast = fast
        self.released = released
        self.profile = SimpleNamespace(
            name="edge-v{version}",
            edition="Cinnamon",
            disks=tuple(disks or (SimpleNamespace(name="system", suffix=""),)),
            metadata=SimpleNamespace(
                match="BOARD=Edge2",
                description="Edge2 Beryllium {edition} edition v{version}",
                duration=250,
            ),
        )
        self.images = {}
        self.calls = []
        self.fail_compress_after = None
        self.fail_metadata = False

    def add_image(self, name="system", data=b"image bytes"):
        image = self.root / (name + ".img")
        image.write_bytes(data)
        self.images[name] = image
        return image

    def run(self, argv, *, capture=False, stdout=None, pass_fds=(), cwd=None):
        self.calls.append(list(argv))
        if argv[0] == "xz":
            if self.fail_compress_after is not None:
                count = sum(call[0] == "xz" for call in self.calls)
                if count > self.fail_compress_after:
                    raise RuntimeError("compression failed")
            if stdout is None:
                raise AssertionError("compression output must be staged on stdout")
            source = Path(argv[-1])
            stdout.write(b"compressed:")
            stdout.write(source.read_bytes())
            return None
        if argv[:2] == ["/bin/sh", str(self.config / "xze")]:
            if self.fail_metadata:
                raise RuntimeError("metadata failed")
            Path(argv[2]).write_bytes(Path(argv[2]).read_bytes() + b"metadata")
            return None
        raise AssertionError("unexpected command")


class OutputTests(unittest.TestCase):
    def test_sudo_ownership_only_applies_to_new_images(self):
        for raw in (True, False):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temporary:
                ctx = FakeContext(temporary, raw=raw)
                ctx.add_image()
                old = ctx.out / "older.img"
                old.write_bytes(b"keep")
                seen = []

                def record(fd, uid, gid):
                    seen.append((os.fstat(fd).st_ino, uid, gid))

                with (
                    patch.dict(os.environ, SUDO_UID="1234", SUDO_GID="5678"),
                    patch("os.geteuid", return_value=0),
                    patch("os.fchown", side_effect=record),
                ):
                    publish(ctx)
                (new,) = set(ctx.out.iterdir()) - {old}
                self.assertEqual(seen, [(new.stat().st_ino, 1234, 5678)])
                self.assertEqual(old.read_bytes(), b"keep")

    def test_chown_failure_does_not_publish(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = FakeContext(temporary, raw=True)
            ctx.add_image()
            with (
                patch.dict(os.environ, SUDO_UID="1234", SUDO_GID="5678"),
                patch("os.geteuid", return_value=0),
                patch("os.fchown", side_effect=PermissionError),
                self.assertRaises(PermissionError),
            ):
                publish(ctx)
            self.assertEqual(list(ctx.out.iterdir()), [])

    def test_publish_requires_release_before_touching_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, released=False)
            source = context.add_image()

            with self.assertRaises(RuntimeError):
                publish(context)

            self.assertEqual(list(context.out.iterdir()), [])
            self.assertEqual(source.read_bytes(), b"image bytes")

    def test_raw_publish_copies_image_without_metadata_or_source_mode_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True)
            source = context.add_image()
            source_mode = os.stat(source).st_mode

            publish(context)

            published = context.out / "edge-v2026-12-26.img"
            self.assertEqual(published.read_bytes(), b"image bytes")
            self.assertEqual(os.stat(source).st_mode, source_mode)
            self.assertEqual(context.calls, [])

    def test_compressed_publish_stages_xz_and_adds_profile_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, fast=True)
            source = context.add_image()
            source_mode = os.stat(source).st_mode
            xze_mode = os.stat(context.config / "xze").st_mode

            publish(context)

            published = context.out / "edge-v2026-12-26.img.xz"
            self.assertEqual(published.read_bytes(), b"compressed:image bytesmetadata")
            self.assertEqual(os.stat(source).st_mode, source_mode)
            self.assertEqual(os.stat(context.config / "xze").st_mode, xze_mode)
            compression = next(call for call in context.calls if call[0] == "xz")
            metadata = next(call for call in context.calls if call[0] == "/bin/sh")
            self.assertIn("-1", compression)
            self.assertIn("match=BOARD=Edge2", metadata)
            self.assertIn("desc=Edge2 Beryllium Cinnamon edition v2026-12-26", metadata)
            self.assertIn("duration=250", metadata)

    def test_existing_output_is_replaced_with_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True)
            source = context.add_image()
            existing = context.out / "edge-v2026-12-26.img"
            existing.write_bytes(b"unrelated artifact")

            with patch("sys.stderr") as stderr:
                publish(context)
            self.assertIn("warning", str(stderr.write.call_args_list))
            self.assertEqual(existing.read_bytes(), b"image bytes")
            self.assertEqual(source.read_bytes(), b"image bytes")

    def test_failed_second_image_restores_first_replacement(self):
        disks = (
            SimpleNamespace(name="system", suffix=""),
            SimpleNamespace(name="data", suffix="-data"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            ctx = FakeContext(temporary, raw=True, disks=disks)
            ctx.add_image("system")
            ctx.add_image("data")
            old = ctx.out / "edge-v2026-12-26.img"
            old.write_bytes(b"old")
            link = os.link

            def fail_second(src, dst, **kwargs):
                if str(dst).endswith("-data.img"):
                    raise OSError("second failed")
                return link(src, dst, **kwargs)

            with patch("os.link", side_effect=fail_second), self.assertRaisesRegex(
                OSError, "second failed"
            ):
                publish(ctx)
            self.assertEqual(list(ctx.out.iterdir()), [old])
            self.assertEqual(old.read_bytes(), b"old")

    def test_failure_while_staging_multiple_images_publishes_none(self):
        disks = (
            SimpleNamespace(name="system", suffix=""),
            SimpleNamespace(name="data", suffix="-data"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, disks=disks)
            context.add_image("system", b"system image")
            context.add_image("data", b"data image")
            context.fail_compress_after = 1

            with self.assertRaisesRegex(RuntimeError, "compression failed"):
                publish(context)

            self.assertEqual(list(context.out.iterdir()), [])

    def test_metadata_failure_publishes_no_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary)
            context.add_image()
            context.fail_metadata = True

            with self.assertRaisesRegex(RuntimeError, "metadata failed"):
                publish(context)

            self.assertEqual(list(context.out.iterdir()), [])

    def test_rollback_removes_only_published_links_after_later_collision(self):
        disks = (
            SimpleNamespace(name="system", suffix=""),
            SimpleNamespace(name="data", suffix="-data"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True, disks=disks)
            context.add_image("system", b"system image")
            context.add_image("data", b"data image")
            original_link = os.link
            calls = 0

            def collide_on_second_link(source, destination, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    collision_fd = os.open(
                        destination,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o644,
                        dir_fd=kwargs["dst_dir_fd"],
                    )
                    with os.fdopen(collision_fd, "wb") as collision:
                        collision.write(b"unrelated race winner")
                return original_link(source, destination, **kwargs)

            with patch("mkimg.output.os.link", side_effect=collide_on_second_link):
                with self.assertRaises(FileExistsError):
                    publish(context)

            self.assertFalse((context.out / "edge-v2026-12-26.img").exists())
            self.assertEqual(
                (context.out / "edge-v2026-12-26-data.img").read_bytes(),
                b"unrelated race winner",
            )

    def test_interrupt_between_link_and_record_rolls_back_owned_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True)
            context.add_image()
            original_link = os.link

            def link_then_interrupt(source, destination, **kwargs):
                original_link(source, destination, **kwargs)
                raise KeyboardInterrupt("interrupted after hard link")

            with patch("mkimg.output.os.link", side_effect=link_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    publish(context)

            self.assertEqual(list(context.out.iterdir()), [])

    def test_interrupt_spares_unrelated_collision_for_pending_output(self):
        disks = (
            SimpleNamespace(name="system", suffix=""),
            SimpleNamespace(name="data", suffix="-data"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True, disks=disks)
            context.add_image("system", b"system image")
            context.add_image("data", b"data image")
            original_link = os.link
            calls = 0

            def link_then_interrupt(source, destination, **kwargs):
                nonlocal calls
                calls += 1
                if calls > 1:
                    collision_fd = os.open(
                        destination,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o644,
                        dir_fd=kwargs["dst_dir_fd"],
                    )
                    with os.fdopen(collision_fd, "wb") as collision:
                        collision.write(b"unrelated race winner")
                    raise KeyboardInterrupt("interrupted after unrelated winner")
                return original_link(source, destination, **kwargs)

            with patch("mkimg.output.os.link", side_effect=link_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    publish(context)

            self.assertFalse((context.out / "edge-v2026-12-26.img").exists())
            self.assertEqual(
                (context.out / "edge-v2026-12-26-data.img").read_bytes(),
                b"unrelated race winner",
            )

    def test_rejects_metadata_with_line_breaks_before_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary)
            context.add_image()
            context.profile.metadata.description = "bad\ndescription"

            with self.assertRaises(ValueError):
                publish(context)

            self.assertEqual(list(context.out.iterdir()), [])

    def test_rejects_output_names_that_escape_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            context = FakeContext(temporary, raw=True)
            context.profile.name = "../escape-{version}"
            context.add_image()

            with self.assertRaises(ValueError):
                publish(context)

            self.assertEqual(list(context.out.iterdir()), [])
