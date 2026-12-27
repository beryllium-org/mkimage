"""Pinned, autoclearing loop devices for bounded image partitions."""

import errno
import fcntl
import os
import stat
import struct


# Raw ioctl numbers and flag values from the Linux loop UAPI.
LOOP_CTL_GET_FREE = 0x4C82
LOOP_GET_STATUS64 = 0x4C05
LOOP_CONFIGURE = 0x4C0A
LOOP_CLR_FD = 0x4C01

LO_FLAGS_READ_ONLY = 1
LO_FLAGS_AUTOCLEAR = 4
LO_FLAGS_PARTSCAN = 8

_LOOP_CONTROL = "/dev/loop-control"
_SECTOR_SIZE = 512
_CONFIGURE_ATTEMPTS = 16
_INFO64_FORMAT = "=QQQQQIIII64s64s32sQQ"
_INFO64_SIZE = struct.calcsize(_INFO64_FORMAT)
_SIZE_T_BYTES = struct.calcsize("P")
_SIZE_T_FORMAT = "=Q" if _SIZE_T_BYTES == 8 else "=I"


def _ioc(direction, kind, number, size):
    # asm-generic/ioctl.h: dir/type/number/size shifts are 30/8/0/16.
    return (direction << 30) | (kind << 8) | number | (size << 16)


# BLKGETSIZE64 is _IOR(0x12, 114, size_t) in linux/fs.h.
BLKGETSIZE64 = _ioc(2, 0x12, 114, _SIZE_T_BYTES)


def _huge_encode_dev(device):
    # include/linux/kdev_t.h: huge_encode_dev delegates to new_encode_dev.
    major, minor = os.major(device), os.minor(device)
    return (minor & 0xFF) | (major << 8) | ((minor & ~0xFF) << 12)


def _validate_arguments(image_fd, offset, length):
    if not isinstance(image_fd, int) or isinstance(image_fd, bool) or image_fd < 0:
        raise ValueError("image_fd must be a nonnegative file descriptor")
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or not isinstance(length, int)
        or isinstance(length, bool)
    ):
        raise TypeError("offset and length must be integers")
    if offset < 0 or length <= 0:
        raise ValueError("offset must be nonnegative and length must be positive")
    if offset % _SECTOR_SIZE or length % _SECTOR_SIZE:
        raise ValueError("loop range must be aligned to 512-byte sectors")


def _configure_bytes(image_fd, offset, length):
    info = struct.pack(
        _INFO64_FORMAT,
        0,
        0,
        0,
        offset,
        length,
        0,
        0,
        0,
        LO_FLAGS_AUTOCLEAR,
        b"",
        b"",
        b"",
        0,
        0,
    )
    return struct.pack("=II", image_fd, 0) + info + struct.pack("=8Q", *([0] * 8))


def _status(fd):
    data = bytearray(_INFO64_SIZE)
    fcntl.ioctl(fd, LOOP_GET_STATUS64, data, True)
    return struct.unpack(_INFO64_FORMAT, data)


def _block_size(fd):
    data = bytearray(_SIZE_T_BYTES)
    fcntl.ioctl(fd, BLKGETSIZE64, data, True)
    return struct.unpack(_SIZE_T_FORMAT, data)[0]


def _close_fd(fd):
    if fd >= 0:
        os.close(fd)


class Volume:
    """Own one verified loop fd and its pinned backing-file descriptor."""

    __slots__ = (
        "fd",
        "_backing_fd",
        "_backing_dev",
        "_backing_inode",
        "_backing_rdev",
        "_offset",
        "_length",
        "_loop_index",
        "_loop_rdev",
    )

    def __init__(
        self, fd, backing_fd, backing_stat, offset, length, loop_index, loop_rdev
    ):
        self.fd = fd
        self._backing_fd = backing_fd
        self._backing_dev = backing_stat.st_dev
        self._backing_inode = backing_stat.st_ino
        self._backing_rdev = backing_stat.st_rdev
        self._offset = offset
        self._length = length
        self._loop_index = loop_index
        self._loop_rdev = loop_rdev

    @classmethod
    def attach(cls, image_fd, offset, length):
        """Atomically attach a sector-aligned image range to a free loop."""
        _validate_arguments(image_fd, offset, length)

        backing_fd = os.dup(image_fd)
        loop_fd = -1
        control_fd = -1
        try:
            os.set_inheritable(backing_fd, False)
            backing_stat = os.fstat(backing_fd)
            if not stat.S_ISREG(backing_stat.st_mode):
                raise ValueError("loop backing fd must refer to a regular file")
            if offset + length > backing_stat.st_size:
                raise ValueError("loop range extends beyond the backing file")

            control_fd = os.open(_LOOP_CONTROL, os.O_RDWR | os.O_CLOEXEC)
            for _ in range(_CONFIGURE_ATTEMPTS):
                loop_index = fcntl.ioctl(control_fd, LOOP_CTL_GET_FREE)
                if not isinstance(loop_index, int) or loop_index < 0:
                    raise RuntimeError("LOOP_CTL_GET_FREE returned an invalid index")

                candidate_fd = -1
                try:
                    candidate_fd = os.open(
                        "/dev/loop" + str(loop_index), os.O_RDWR | os.O_CLOEXEC
                    )
                    fcntl.ioctl(
                        candidate_fd,
                        LOOP_CONFIGURE,
                        _configure_bytes(backing_fd, offset, length),
                    )
                except BaseException as error:
                    if candidate_fd >= 0:
                        _close_fd(candidate_fd)
                    if isinstance(error, OSError) and error.errno == errno.EBUSY:
                        continue
                    raise

                loop_fd = candidate_fd
                loop_stat = os.fstat(loop_fd)
                if not stat.S_ISBLK(loop_stat.st_mode):
                    raise RuntimeError("selected loop fd is not a block device")

                # The candidate is configured. No further control-device access
                # is needed, and closing it avoids retaining an unrelated fd.
                closing_control_fd = control_fd
                control_fd = -1
                _close_fd(closing_control_fd)

                volume = cls(
                    loop_fd,
                    backing_fd,
                    backing_stat,
                    offset,
                    length,
                    loop_index,
                    loop_stat.st_rdev,
                )
                loop_fd = -1
                backing_fd = -1
                try:
                    volume.verify()
                except BaseException:
                    volume.close()
                    raise
                return volume

            raise OSError(errno.EBUSY, "no free loop device accepted LOOP_CONFIGURE")
        except BaseException:
            _close_fd(loop_fd)
            _close_fd(backing_fd)
            raise
        finally:
            _close_fd(control_fd)

    def verify(self):
        """Confirm this fd still names the configured backing range."""
        if self.fd < 0 or self._backing_fd < 0:
            raise RuntimeError("volume is closed")

        backing_stat = os.fstat(self._backing_fd)
        loop_stat = os.fstat(self.fd)
        if not stat.S_ISREG(backing_stat.st_mode):
            raise RuntimeError("pinned loop backing fd is no longer regular")
        if not stat.S_ISBLK(loop_stat.st_mode):
            raise RuntimeError("pinned loop fd is no longer a block device")
        if (
            backing_stat.st_dev != self._backing_dev
            or backing_stat.st_ino != self._backing_inode
            or backing_stat.st_rdev != self._backing_rdev
        ):
            raise RuntimeError("pinned loop backing identity changed")
        if self._offset + self._length > backing_stat.st_size:
            raise RuntimeError("pinned loop range exceeds the current backing file")
        if loop_stat.st_rdev != self._loop_rdev:
            raise RuntimeError("loop device identity changed")

        info = _status(self.fd)
        (
            device,
            inode,
            rdevice,
            offset,
            size_limit,
            number,
            _encrypt_type,
            _key_size,
            flags,
            _name,
            _crypt_name,
            _key,
            _init0,
            _init1,
        ) = info
        if (
            device != _huge_encode_dev(self._backing_dev)
            or inode != self._backing_inode
            or rdevice != _huge_encode_dev(self._backing_rdev)
            or number != self._loop_index
            or offset != self._offset
            or size_limit != self._length
            or flags != LO_FLAGS_AUTOCLEAR
        ):
            raise RuntimeError("loop status does not match the pinned image range")
        if _block_size(self.fd) != self._length:
            raise RuntimeError("loop block-device size does not match the image range")

    def close(self):
        """Release owned descriptors; autoclear handles loop teardown."""
        loop_fd = self.fd
        backing_fd = self._backing_fd
        if loop_fd < 0 and backing_fd < 0:
            return
        self.fd = -1
        self._backing_fd = -1
        try:
            _close_fd(loop_fd)
        finally:
            _close_fd(backing_fd)
