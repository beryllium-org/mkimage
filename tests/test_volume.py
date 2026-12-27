import errno
import os
import stat
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mkimg import volume


_INFO_FIELDS = "QQQQQIIII64s64s32sQQ"
_INFO_FORMAT = "=" + _INFO_FIELDS
_CONFIG_FORMAT = "=II" + _INFO_FIELDS + "8Q"


def _huge_dev(device):
    # Linux include/linux/kdev_t.h: huge_encode_dev uses new_encode_dev.
    major, minor = os.major(device), os.minor(device)
    return (minor & 0xFF) | (major << 8) | ((minor & ~0xFF) << 12)


def _fake_status(
    *,
    number=3,
    backing_dev=None,
    inode=101,
    offset=4096,
    length=8192,
    flags=volume.LO_FLAGS_AUTOCLEAR
):
    if backing_dev is None:
        backing_dev = os.makedev(8, 1)
    return struct.pack(
        _INFO_FORMAT,
        _huge_dev(backing_dev),
        inode,
        0,
        offset,
        length,
        number,
        0,
        0,
        flags,
        b"",
        b"",
        b"",
        0,
        0,
    )


def _fake_stats():
    backing = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o600,
        st_dev=os.makedev(8, 1),
        st_ino=101,
        st_rdev=0,
        st_size=65536,
    )
    loop = SimpleNamespace(
        st_mode=stat.S_IFBLK | 0o600,
        st_dev=os.makedev(0, 1),
        st_ino=202,
        st_rdev=os.makedev(7, 3),
        st_size=0,
    )
    return backing, loop


class VolumeTests(unittest.TestCase):
    def test_linux_huge_device_encoding_vectors(self):
        # Fixed values from the kernel's new_encode_dev, not libc dev_t.
        for major, minor, encoded in (
            (0, 1, 0x00000001),
            (8, 1, 0x00000801),
            (8, 256, 0x00100800),
            (0xFFF, 0xFFFFF, 0xFFFFFFFF),
        ):
            with self.subTest(major=major, minor=minor):
                self.assertEqual(
                    volume._huge_encode_dev(os.makedev(major, minor)), encoded
                )
                self.assertEqual(_huge_dev(os.makedev(major, minor)), encoded)

    def test_attach_configures_atomic_autoclear_partition_range(self):
        backing, loop = _fake_stats()
        ioctl_calls = []

        def ioctl(fd, request, argument=0, mutate_flag=False):
            ioctl_calls.append((fd, request, argument, mutate_flag))
            if (fd, request) == (30, volume.LOOP_CTL_GET_FREE):
                return 3
            if (fd, request) == (31, volume.LOOP_GET_STATUS64):
                argument[:] = _fake_status()
                return 0
            if (fd, request) == (31, volume.BLKGETSIZE64):
                argument[:] = struct.pack("=Q", 8192)
                return 0
            return 0

        with patch.object(volume.os, "dup", return_value=20), patch.object(
            volume.os, "set_inheritable"
        ), patch.object(
            volume.os, "fstat", side_effect={20: backing, 31: loop}.get
        ), patch.object(
            volume.os, "open", side_effect=[30, 31]
        ) as open_mock, patch.object(
            volume.os, "close"
        ) as close_mock, patch.object(
            volume.fcntl, "ioctl", side_effect=ioctl
        ):
            attached = volume.Volume.attach(10, 4096, 8192)

            self.assertEqual(volume.LOOP_CTL_GET_FREE, 0x4C82)
            self.assertEqual(volume.LOOP_CONFIGURE, 0x4C0A)
            config_calls = [
                call for call in ioctl_calls if call[1] == volume.LOOP_CONFIGURE
            ]
            self.assertEqual(len(config_calls), 1)
            self.assertEqual(config_calls[0][0], 31)
            config = struct.unpack(_CONFIG_FORMAT, config_calls[0][2])
            self.assertEqual(config[0:2], (20, 0))
            self.assertEqual(config[5:7], (4096, 8192))
            self.assertEqual(config[7:11], (0, 0, 0, volume.LO_FLAGS_AUTOCLEAR))
            self.assertEqual(len(config_calls[0][2]), 304)
            self.assertEqual(attached.fd, 31)
            self.assertEqual(open_mock.call_count, 2)
            close_mock.assert_called_once_with(30)

            attached.close()
            self.assertEqual(
                close_mock.call_args_list[-2:],
                [
                    unittest.mock.call(31),
                    unittest.mock.call(20),
                ],
            )
            closed_call_count = close_mock.call_count
            attached.close()
            self.assertEqual(close_mock.call_count, closed_call_count)
            with self.assertRaises(RuntimeError):
                attached.verify()
            self.assertFalse(any(call[1] == volume.LOOP_CLR_FD for call in ioctl_calls))

    def test_busy_candidate_is_closed_and_retried_without_detach(self):
        backing, loop = _fake_stats()
        free_indices = iter((3, 4))
        configured = []

        def ioctl(fd, request, argument=0, mutate_flag=False):
            if request == volume.LOOP_CTL_GET_FREE:
                return next(free_indices)
            if request == volume.LOOP_CONFIGURE:
                configured.append(fd)
                if fd == 31:
                    raise OSError(errno.EBUSY, "candidate became busy")
                return 0
            if (fd, request) == (32, volume.LOOP_GET_STATUS64):
                argument[:] = _fake_status(number=4)
                return 0
            if (fd, request) == (32, volume.BLKGETSIZE64):
                argument[:] = struct.pack("=Q", 8192)
                return 0
            return 0

        with patch.object(volume.os, "dup", return_value=20), patch.object(
            volume.os, "set_inheritable"
        ), patch.object(
            volume.os, "fstat", side_effect={20: backing, 32: loop}.get
        ), patch.object(
            volume.os, "open", side_effect=[30, 31, 32]
        ), patch.object(
            volume.os, "close"
        ) as close_mock, patch.object(
            volume.fcntl, "ioctl", side_effect=ioctl
        ):
            attached = volume.Volume.attach(10, 4096, 8192)
            self.assertEqual(configured, [31, 32])
            close_mock.assert_any_call(31)
            self.assertEqual(attached.fd, 32)
            attached.close()

    def test_invalid_range_fails_before_opening_loop_control(self):
        with patch.object(volume.os, "dup") as dup_mock, patch.object(
            volume.os, "open"
        ) as open_mock:
            with self.assertRaises(ValueError):
                volume.Volume.attach(10, 4097, 8192)
        dup_mock.assert_not_called()
        open_mock.assert_not_called()

    def test_device_size_mismatch_fails_closed(self):
        backing, loop = _fake_stats()

        def ioctl(fd, request, argument=0, mutate_flag=False):
            if request == volume.LOOP_CTL_GET_FREE:
                return 3
            if (fd, request) == (31, volume.LOOP_GET_STATUS64):
                argument[:] = _fake_status()
                return 0
            if (fd, request) == (31, volume.BLKGETSIZE64):
                argument[:] = struct.pack("=Q", 4096)
                return 0
            return 0

        with patch.object(volume.os, "dup", return_value=20), patch.object(
            volume.os, "set_inheritable"
        ), patch.object(
            volume.os, "fstat", side_effect={20: backing, 31: loop}.get
        ), patch.object(
            volume.os, "open", side_effect=[30, 31]
        ), patch.object(
            volume.os, "close"
        ) as close_mock, patch.object(
            volume.fcntl, "ioctl", side_effect=ioctl
        ):
            with self.assertRaises(RuntimeError):
                volume.Volume.attach(10, 4096, 8192)

        self.assertIn(unittest.mock.call(31), close_mock.call_args_list)
        self.assertIn(unittest.mock.call(20), close_mock.call_args_list)

    def test_identity_mismatch_fails_closed(self):
        backing, loop = _fake_stats()

        def ioctl(fd, request, argument=0, mutate_flag=False):
            if request == volume.LOOP_CTL_GET_FREE:
                return 3
            if (fd, request) == (31, volume.LOOP_GET_STATUS64):
                argument[:] = _fake_status(inode=999)
                return 0
            return 0

        with patch.object(volume.os, "dup", return_value=20), patch.object(
            volume.os, "set_inheritable"
        ), patch.object(
            volume.os, "fstat", side_effect={20: backing, 31: loop}.get
        ), patch.object(
            volume.os, "open", side_effect=[30, 31]
        ), patch.object(
            volume.os, "close"
        ) as close_mock, patch.object(
            volume.fcntl, "ioctl", side_effect=ioctl
        ) as ioctl_mock:
            with self.assertRaises(RuntimeError):
                volume.Volume.attach(10, 4096, 8192)

        self.assertIn(unittest.mock.call(31), close_mock.call_args_list)
        self.assertIn(unittest.mock.call(20), close_mock.call_args_list)
        self.assertFalse(
            any(call.args[1] == volume.LOOP_CLR_FD for call in ioctl_mock.mock_calls)
        )


if __name__ == "__main__":
    unittest.main()
