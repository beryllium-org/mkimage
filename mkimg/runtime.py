"""Checked runtime primitives for disposable mkimage builds."""

from __future__ import annotations

import ctypes
import os
import re
import select
import signal
import stat
import subprocess
import threading
import secrets
from dataclasses import dataclass
from pathlib import Path, PurePath


_FIXED_PATH = "/usr/bin:/usr/sbin:/bin:/sbin"
_MOUNTINFO_PATH = Path("/proc/self/mountinfo")
_CLONE_NEWNS = 0x00020000
_MS_REC = 0x00004000
_MS_PRIVATE = 0x00040000
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW


class RuntimeInterrupted(RuntimeError):
    """Raised when a build receives a termination signal."""

    def __init__(self, signum, message=None):
        if message is None:
            message = f"received signal {signum}; build is poisoned"
        super().__init__(message)
        self.signum = signum


@dataclass(frozen=True, slots=True)
class MountInfo:
    mount_id: int
    parent_id: int
    device: str
    root: Path
    mountpoint: Path
    options: str
    filesystem: str
    source: str
    super_options: str


def _absolute_path(value):
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise ValueError("path must be path-like") from exc
    if not isinstance(raw, str) or "\0" in raw:
        raise ValueError("path must be a NUL-free text path")
    return Path(os.path.abspath(raw))


def _check_no_symlink_components(path, *, allow_missing=False):
    """Check every path component without resolving or following links."""
    path = _absolute_path(path)
    current = Path(path.anchor)
    missing = False
    for component in path.parts[1:]:
        current = current / component
        if missing:
            continue
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if not allow_missing:
                raise ValueError(f"path does not exist: {current}")
            missing = True
            continue
        except (NotADirectoryError, OSError) as exc:
            raise ValueError(f"cannot safely inspect path: {current}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"symlink component is not allowed: {current}")
    return path, missing


def inside(base, relative):
    """Return a confined path, rejecting traversal and all symlink components."""
    base_path, missing = _check_no_symlink_components(base)
    if missing:
        raise ValueError("base path does not exist")
    try:
        base_info = os.lstat(base_path)
    except OSError as exc:
        raise ValueError("base path cannot be inspected") from exc
    if not stat.S_ISDIR(base_info.st_mode):
        raise ValueError("base path must be a real directory")

    try:
        raw = os.fspath(relative)
    except TypeError as exc:
        raise ValueError("relative path must be path-like") from exc
    if not isinstance(raw, str) or "\0" in raw:
        raise ValueError("relative path must be NUL-free text")
    rel_path = Path(raw)
    if rel_path.is_absolute():
        raise ValueError("absolute paths are not confined paths")
    if any(part == ".." for part in PurePath(raw).parts):
        raise ValueError("path traversal is not allowed")

    candidate = base_path.joinpath(rel_path)
    try:
        common = Path(os.path.commonpath((str(base_path), str(candidate))))
    except ValueError as exc:
        raise ValueError("path is outside its base") from exc
    if common != base_path:
        raise ValueError("path is outside its base")
    _check_no_symlink_components(candidate, allow_missing=True)
    return candidate


def source(base, relative):
    """Return an existing regular file confined beneath *base*."""
    candidate = inside(base, relative)
    try:
        info = os.lstat(candidate)
    except OSError as exc:
        raise ValueError(f"source is not an existing file: {candidate}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("source must be a regular file")
    return candidate


def _unescape_mountinfo(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _parse_mountinfo(text):
    """Parse Linux mountinfo, retaining IDs needed for safe unmount decisions."""
    records = []
    seen_ids = set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        try:
            left, right = line.split(" - ", 1)
            before = left.split()
            after = right.split()
            if len(before) < 6 or len(after) < 3:
                raise ValueError("too few mountinfo fields")
            mount_id = int(before[0])
            parent_id = int(before[1])
            root = Path(_unescape_mountinfo(before[3]))
            mountpoint = Path(_unescape_mountinfo(before[4]))
            if not root.is_absolute() or not mountpoint.is_absolute():
                raise ValueError("mount paths must be absolute")
            if mount_id in seen_ids:
                raise ValueError("duplicate mount ID")
            seen_ids.add(mount_id)
            records.append(
                MountInfo(
                    mount_id=mount_id,
                    parent_id=parent_id,
                    device=before[2],
                    root=root,
                    mountpoint=mountpoint,
                    options=before[5],
                    filesystem=after[0],
                    source=_unescape_mountinfo(after[1]),
                    super_options=" ".join(after[2:]),
                )
            )
        except (IndexError, TypeError, ValueError) as exc:
            raise ValueError(f"malformed mountinfo line {number}") from exc
    return tuple(records)


def _is_within(path, parent):
    try:
        return os.path.commonpath((str(path), str(parent))) == str(parent)
    except ValueError:
        return False


def _open_directory_chain(path):
    """Open an existing directory by walking it with O_NOFOLLOW."""
    path = _absolute_path(path)
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _same_inode(left, right):
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


def _entries(directory_fd):
    # Btrfs may hide entries added after the original directory was opened.
    fresh = os.open(".", _DIRECTORY_FLAGS, dir_fd=directory_fd)
    try:
        return os.listdir(fresh)
    finally:
        os.close(fresh)


class Runtime:
    """Own one isolated build run and its tracked mount/volume resources."""

    FIXED_PATH = _FIXED_PATH

    def __init__(
        self, config, work, out, profile, version, *, ci=False, raw=False, fast=False
    ):
        self.config = _absolute_path(config)
        self.work = _absolute_path(work)
        self.out = _absolute_path(out)
        self.profile = profile
        self.version = version
        self.ci = bool(ci)
        self.raw = bool(raw)
        self.fast = bool(fast)
        self._sudo_uid = os.environ.get("SUDO_UID") if os.geteuid() == 0 else None

        self.run_dir = None
        self.stage = None
        self.root = None
        self.images = {}
        self.volumes = {}
        self.uuids = {}
        self.released = False
        self.poisoned = False

        self._entered = False
        self._mount_records = []
        self._work_fd = None
        self._out_fd = None
        self._run_fd = None
        self._stage_fd = None
        self._root_fd = None
        self._run_name = None
        self._signal_handlers = {}
        self._spawning = False
        self._pending_signal = None

    def __enter__(self):
        if self._entered:
            raise RuntimeError("runtime context cannot be entered twice")
        try:
            self._validate_roots()
            self._work_fd = _open_directory_chain(self.work)
            self._out_fd = _open_directory_chain(self.out)
            self._check_pinned_roots()
            self._enter_private_mount_namespace()
            self._install_signal_handlers()
            self._check_pinned_roots()
            self._create_run_directory()
            self._entered = True
            return self
        except BaseException:
            self.poisoned = True
            try:
                self._restore_signal_handlers()
            finally:
                self._close_directory_fds()
            raise

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is not None:
                self.poisoned = True
                self._failure_cleanup()
                return False
            if self.poisoned:
                raise RuntimeError("poisoned runtime cannot complete successfully")
            if not self.released:
                self.release()
            self._remove_run_directory()
            return False
        finally:
            try:
                self._restore_signal_handlers()
            finally:
                self._close_directory_fds()

    def _allowed_owner(self, uid):
        # Only the outer directories may belong to the caller, never run data.
        return uid == os.geteuid() or str(uid) == self._sudo_uid

    def _validate_roots(self):
        roots = (self.config, self.work, self.out)
        for root in roots:
            _, missing = _check_no_symlink_components(root)
            if missing:
                raise ValueError(f"runtime root does not exist: {root}")

        config_info = os.lstat(self.config)
        if not (stat.S_ISDIR(config_info.st_mode) or stat.S_ISREG(config_info.st_mode)):
            raise ValueError("config must be a regular file or directory")
        for root in (self.work, self.out):
            info = os.lstat(root)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"work and output roots must be directories: {root}")
            if not self._allowed_owner(info.st_uid):
                raise ValueError(
                    f"work and output roots must be owned by the current user or sudo caller: {root}"
                )
            if info.st_mode & 0o022:
                raise ValueError(
                    f"work and output roots cannot be group/world writable: {root}"
                )

        protected = (
            Path("/bin"),
            Path("/boot"),
            Path("/dev"),
            Path("/efi"),
            Path("/etc"),
            Path("/lib"),
            Path("/lib64"),
            Path("/opt"),
            Path("/proc"),
            Path("/run"),
            Path("/sbin"),
            Path("/sys"),
            Path("/usr"),
        )
        if any(
            _is_within(root, protected_root)
            and not _is_within(root, Path("/run/media"))
            for root in (self.work, self.out)
            for protected_root in protected
        ):
            raise ValueError("work/output root is beneath a protected system directory")
        reserved = {
            Path(p)
            for p in (
                "/",
                "/home",
                "/media",
                "/mnt",
                "/run/media",
                "/root",
                "/srv",
                "/tmp",
                "/var",
            )
        }
        if self.work in reserved or self.out in reserved:
            raise ValueError("work/output root is a protected system directory")

        for index, left in enumerate(roots):
            for right in roots[index + 1 :]:
                if _is_within(left, right) or _is_within(right, left):
                    raise ValueError(
                        f"config, work and output roots overlap: {left} / {right}"
                    )

        mountpoints = {record.mountpoint for record in self._read_mountinfo()}
        if self.work in mountpoints or self.out in mountpoints:
            raise ValueError("work/output root cannot itself be a mountpoint")

    def _check_pinned_roots(self):
        for path, fd in ((self.work, self._work_fd), (self.out, self._out_fd)):
            _check_no_symlink_components(path)
            pinned = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            if (
                not stat.S_ISDIR(current.st_mode)
                or not _same_inode(pinned, current)
                or not self._allowed_owner(pinned.st_uid)
                or pinned.st_mode & 0o022
            ):
                raise RuntimeError(
                    f"work/output directory identity or permissions changed: {path}"
                )
            if path == self.work and _entries(fd):
                raise ValueError(f"work root must be empty: {path}")

    def _create_run_directory(self):
        for _attempt in range(32):
            name = f"mkimg-{os.getpid()}-{secrets.token_hex(12)}"
            try:
                os.mkdir(name, 0o700, dir_fd=self._work_fd)
            except FileExistsError:
                continue
            self._run_name = name
            self.run_dir = self.work / name
            self._run_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=self._work_fd)
            os.fchmod(self._run_fd, 0o700)
            run_info = os.fstat(self._run_fd)
            if (
                run_info.st_uid != os.geteuid()
                or stat.S_IMODE(run_info.st_mode) != 0o700
            ):
                raise RuntimeError("new run directory ownership or mode is unsafe")
            path_info = os.stat(name, dir_fd=self._work_fd, follow_symlinks=False)
            if not _same_inode(run_info, path_info):
                raise RuntimeError("run directory identity changed during creation")
            self._stage_fd, self.stage = self._create_child_directory("stage")
            self._root_fd, self.root = self._create_child_directory("root")
            if _entries(self._stage_fd) or _entries(self._root_fd):
                raise RuntimeError("new stage/root directories are not empty")
            return
        raise RuntimeError("could not allocate a unique private run directory")

    def _create_child_directory(self, name):
        os.mkdir(name, 0o700, dir_fd=self._run_fd)
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=self._run_fd)
        try:
            os.fchmod(fd, 0o700)
            info = os.fstat(fd)
            path_info = os.stat(name, dir_fd=self._run_fd, follow_symlinks=False)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise RuntimeError(f"new {name} directory ownership or mode is unsafe")
            if not _same_inode(info, path_info):
                raise RuntimeError(
                    f"new {name} directory identity changed during creation"
                )
            return fd, self.run_dir / name
        except BaseException:
            os.close(fd)
            raise

    def _assert_run_identity(self):
        if self._work_fd is None or self._run_fd is None or self._run_name is None:
            raise RuntimeError("runtime directory is not available")
        work_fd_info = os.fstat(self._work_fd)
        try:
            _check_no_symlink_components(self.work)
            _check_no_symlink_components(self.run_dir)
            work_path_info = os.stat(self.work, follow_symlinks=False)
            run_path_info = os.stat(
                self._run_name, dir_fd=self._work_fd, follow_symlinks=False
            )
        except OSError as exc:
            raise RuntimeError("work/run path changed or disappeared") from exc
        run_fd_info = os.fstat(self._run_fd)
        if not stat.S_ISDIR(work_path_info.st_mode) or not _same_inode(
            work_fd_info, work_path_info
        ):
            raise RuntimeError("work directory identity changed")
        if not stat.S_ISDIR(run_path_info.st_mode) or not _same_inode(
            run_fd_info, run_path_info
        ):
            raise RuntimeError("private run directory identity changed")
        if (
            run_fd_info.st_uid != os.geteuid()
            or stat.S_IMODE(run_fd_info.st_mode) != 0o700
        ):
            raise RuntimeError("private run directory ownership or mode changed")

    def _install_signal_handlers(self):
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("runtime must be entered from the main thread")

        def interrupt(signum, _frame):
            self.poisoned = True
            if self._spawning:
                if self._pending_signal is None:
                    self._pending_signal = signum
                return
            try:
                name = signal.Signals(signum).name
            except ValueError:
                name = str(signum)
            raise RuntimeInterrupted(signum, f"received {name}; build is poisoned")

        for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
            self._signal_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, interrupt)

    def _restore_signal_handlers(self):
        if not self._signal_handlers:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        for signum, previous in self._signal_handlers.items():
            signal.signal(signum, previous)
        self._signal_handlers.clear()

    def _close_directory_fds(self):
        for name in ("_root_fd", "_stage_fd", "_run_fd", "_out_fd", "_work_fd"):
            fd = getattr(self, name)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, name, None)

    def _read_mountinfo(self):
        return _parse_mountinfo(_MOUNTINFO_PATH.read_text(encoding="utf-8"))

    def _mounts_below(self, path):
        path = _absolute_path(path)
        return tuple(
            record
            for record in self._read_mountinfo()
            if _is_within(record.mountpoint, path)
        )

    def _assert_no_mounts_below(self, path):
        mounts = self._mounts_below(path)
        if mounts:
            ids = ", ".join(str(record.mount_id) for record in mounts)
            raise RuntimeError(f"mount boundary exists below {path} (mount IDs: {ids})")

    def _assert_mount_layout(self):
        self._assert_run_identity()
        actual = self._mounts_below(self.run_dir)
        expected = {record.mount_id: record for record in self._mount_records}
        actual_by_id = {record.mount_id: record for record in actual}
        if len(actual_by_id) != len(actual):
            raise RuntimeError("duplicate active mount IDs beneath the run directory")
        for mount_id, record in actual_by_id.items():
            if mount_id not in expected:
                raise RuntimeError(
                    f"untracked mount ID {mount_id} beneath the run directory"
                )
            if record != expected[mount_id]:
                raise RuntimeError(f"tracked mount ID {mount_id} changed identity")
        missing = set(expected) - set(actual_by_id)
        if missing:
            raise RuntimeError(f"tracked mount IDs disappeared: {sorted(missing)}")
        return actual

    def device(self, role):
        self._require_active()
        if self.poisoned or self.released:
            raise RuntimeError(
                "device access is unavailable for a poisoned or released run"
            )
        try:
            volume = self.volumes[role]
        except (KeyError, TypeError) as exc:
            raise RuntimeError(f"no verified volume for role {role!r}") from exc
        try:
            volume.verify()
            fd = volume.fd
            info = os.fstat(fd)
        except RuntimeInterrupted:
            self.poisoned = True
            raise
        except Exception:
            self.poisoned = True
            raise RuntimeError(f"volume for role {role!r} is not available") from None
        if not stat.S_ISBLK(info.st_mode):
            self.poisoned = True
            raise RuntimeError("volume descriptor is not a block device")
        return f"/proc/self/fd/{fd}"

    def run(self, argv, *, capture=False, stdout=None, pass_fds=(), cwd=None):
        self._require_active()
        if self.poisoned:
            raise RuntimeError("poisoned runtime cannot start commands")
        return self._run_process(
            argv,
            capture=capture,
            stdout=stdout,
            pass_fds=pass_fds,
            cwd=cwd,
            allow_poisoned=False,
        )

    def _run_process(
        self,
        argv,
        *,
        capture=False,
        stdout=None,
        pass_fds=(),
        cwd=None,
        allow_poisoned=False,
    ):
        self._require_active()
        if self.poisoned and not allow_poisoned:
            raise RuntimeError("poisoned runtime cannot start commands")
        if isinstance(argv, (str, bytes)):
            raise ValueError("argv must be a non-empty sequence, not a command string")
        try:
            command = [os.fspath(item) for item in argv]
        except (TypeError, ValueError) as exc:
            raise ValueError("argv entries must be path-like text") from exc
        if not command or any(
            not isinstance(item, str) or not item or "\0" in item for item in command
        ):
            raise ValueError("argv must contain non-empty NUL-free text arguments")
        if capture and stdout is not None:
            raise ValueError(
                "capture and an explicit stdout stream are mutually exclusive"
            )

        try:
            pass_fds = tuple(pass_fds)
        except TypeError as exc:
            raise ValueError(
                "pass_fds must be an iterable of open descriptors"
            ) from exc
        for fd in pass_fds:
            if not isinstance(fd, int) or fd < 0:
                raise ValueError("pass_fds must contain non-negative descriptors")
            try:
                os.fstat(fd)
            except OSError as exc:
                raise ValueError("pass_fds contains a closed descriptor") from exc

        working_directory = None
        if cwd is not None:
            working_directory, missing = _check_no_symlink_components(cwd)
            if missing or not stat.S_ISDIR(
                os.stat(working_directory, follow_symlinks=False).st_mode
            ):
                raise ValueError("cwd must be an existing real directory")

        process = None
        output = None
        progress = getattr(self, "progress", None)
        log = None
        if progress is not None:
            progress.command = os.path.basename(command[0])
            log = progress.log
        try:
            # Defer Python signal exceptions until Popen's child is registered.
            # Unlike blocking signals, this does not leak a blocked mask to exec.
            self._spawning = True
            try:
                process = subprocess.Popen(
                    command,
                    cwd=working_directory,
                    env={"PATH": self.FIXED_PATH, "LANG": "C", "LC_ALL": "C"},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE
                    if capture
                    else (stdout if stdout is not None else log),
                    stderr=log,
                    close_fds=True,
                    pass_fds=pass_fds,
                    start_new_session=True,
                    shell=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            finally:
                self._spawning = False
            if self._pending_signal is not None:
                signum = self._pending_signal
                self._pending_signal = None
                raise RuntimeInterrupted(signum)
            if capture:
                output, _ = process.communicate()
            else:
                process.wait()
            if process.returncode != 0:
                raise subprocess.CalledProcessError(
                    process.returncode, command, output=output
                )
            return output if capture else None
        except BaseException:
            self.poisoned = True
            if process is not None:
                self._stop_process_group(process)
            raise
        finally:
            if progress is not None:
                progress.command = ""

    @staticmethod
    def _stop_process_group(process):
        # Descendants may remain after the session leader has exited.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def chroot(self, argv):
        if isinstance(argv, (str, bytes)):
            raise ValueError("chroot argv must be a non-empty sequence")
        command = list(argv)
        if not command:
            raise ValueError("chroot argv must be a non-empty sequence")
        return self.run(["arch-chroot", str(self.root), *command])

    def mount(self, role, relative, options=""):
        self._require_mutable()
        try:
            self._assert_mount_layout()
            fs_type = self._filesystem_for_role(role)
            if (
                not isinstance(options, str)
                or "\0" in options
                or "\n" in options
                or "\r" in options
            ):
                raise ValueError("mount options must be a single-line text value")
            self._expected_mount_root(fs_type, options)
            device = self.device(role)
            target = inside(self.root, relative)
            self._ensure_mountpoint(relative)
            target = inside(self.root, relative)
            try:
                target_info = os.stat(target, follow_symlinks=False)
            except OSError as exc:
                raise RuntimeError("mount target cannot be inspected") from exc
            if not stat.S_ISDIR(target_info.st_mode):
                raise RuntimeError("mount target must be an existing directory")
            if any(record.mountpoint == target for record in self._mount_records):
                raise RuntimeError("target is already an owned mountpoint")
            if any(
                _is_within(record.mountpoint, target) for record in self._mount_records
            ):
                raise RuntimeError(
                    "cannot cover a mountpoint that contains owned mounts"
                )
            before = self._read_mountinfo()
            if any(record.mountpoint == target for record in before):
                raise RuntimeError("target is already a mountpoint")

            command = ["mount", "-t", fs_type]
            if options:
                command.extend(("-o", options))
            command.extend(("--", device, str(target)))
            try:
                self._run_process(command, pass_fds=(self.volumes[role].fd,))
            except BaseException:
                try:
                    self._capture_mount_result(before, target, role, fs_type, options)
                except BaseException:
                    # Do not mask the command error; the poisoned run is retained.
                    pass
                raise
            self._capture_mount_result(before, target, role, fs_type, options)
            return target
        except BaseException:
            self.poisoned = True
            raise

    def _filesystem_for_role(self, role):
        if role == "root":
            value = getattr(self.profile, "fs", None)
        elif role == "boot":
            value = getattr(self.profile, "boot_fs", None)
        else:
            raise ValueError("only root and boot roles may be mounted")
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._+-]+", value):
            raise ValueError(f"invalid filesystem type for role {role!r}")
        return "vfat" if value in ("fat12", "fat32") else value

    @staticmethod
    def _expected_mount_root(filesystem, options):
        selectors = [
            item
            for item in options.split(",")
            if item.startswith("subvol=") or item.startswith("subvolid=")
        ]
        if filesystem != "btrfs":
            if selectors:
                raise ValueError("subvolume options require btrfs")
            return Path("/")
        if len(selectors) > 1:
            raise ValueError("ambiguous btrfs subvolume selection")
        if not selectors:
            # Refuse a non-top-level default subvolume after mounting.
            return Path("/")
        key, value = selectors[0].split("=", 1)
        if key == "subvolid":
            if value != "5":
                raise ValueError("only the btrfs top-level subvolid is supported")
            return Path("/")
        parts = value.lstrip("/").split("/")
        if not value or any(part in ("", ".", "..") for part in parts):
            raise ValueError("invalid btrfs subvolume path")
        return Path("/").joinpath(*parts)

    def _ensure_mountpoint(self, relative):
        target = inside(self.root, relative)
        parts = target.relative_to(self.root).parts
        fd = os.open(self.root, _DIRECTORY_FLAGS)
        try:
            current_path = self.root
            for part in parts:
                if part in (".", ".."):
                    raise ValueError("invalid mountpoint component")
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise RuntimeError(
                        f"mountpoint component is not a directory: {current_path / part}"
                    )
                next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                if not _same_inode(info, os.fstat(next_fd)):
                    os.close(next_fd)
                    raise RuntimeError("mountpoint identity changed during traversal")
                os.close(fd)
                fd = next_fd
                current_path = current_path / part
        finally:
            os.close(fd)

    def _capture_mount_result(self, before, target, role, filesystem, options):
        after = self._read_mountinfo()
        before_by_id = {record.mount_id: record for record in before}
        after_by_id = {record.mount_id: record for record in after}
        removed = set(before_by_id) - set(after_by_id)
        added = set(after_by_id) - set(before_by_id)
        if removed:
            raise RuntimeError(
                f"mount command changed unrelated mount IDs: {sorted(removed)}"
            )
        if any(before_by_id[mid] != after_by_id[mid] for mid in before_by_id):
            raise RuntimeError("mount command changed an existing mount identity")
        created = [after_by_id[mount_id] for mount_id in added]
        at_target = [record for record in created if record.mountpoint == target]
        if len(created) != 1 or len(at_target) != 1:
            raise RuntimeError(
                "mount command did not create exactly one mount at its target"
            )
        record = at_target[0]
        if not _is_within(record.mountpoint, self.run_dir):
            raise RuntimeError("new mount escaped the private run directory")
        volume = self.volumes[role]
        volume.verify()
        device_info = os.fstat(volume.fd)
        if not stat.S_ISBLK(device_info.st_mode):
            raise RuntimeError("pinned mount volume is not a block device")
        if record.filesystem != filesystem or record.root != self._expected_mount_root(
            filesystem, options
        ):
            raise RuntimeError(
                "mount filesystem or subvolume does not match the request"
            )
        if filesystem == "btrfs":
            # Btrfs mountinfo uses an anonymous device number, not the loop's.
            try:
                source_info = os.stat(record.source)
            except OSError as exc:
                raise RuntimeError("btrfs mount source cannot be inspected") from exc
            if (
                not stat.S_ISBLK(source_info.st_mode)
                or source_info.st_rdev != device_info.st_rdev
            ):
                raise RuntimeError("btrfs mount source is not the pinned volume")
        else:
            expected_device = (
                f"{os.major(device_info.st_rdev)}:{os.minor(device_info.st_rdev)}"
            )
            if record.device != expected_device:
                raise RuntimeError("mount device is not the pinned volume")
        self._mount_records.append(record)
        self._assert_mount_layout()

    def unmount(self, relative):
        self._require_mutable()
        try:
            target = inside(self.root, relative)
            self._assert_mount_layout()
            matches = [
                record for record in self._mount_records if record.mountpoint == target
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    "unmount target is not exactly one tracked mountpoint"
                )
            if any(
                record.mountpoint != target and _is_within(record.mountpoint, target)
                for record in self._mount_records
            ):
                raise RuntimeError("cannot unmount a parent with tracked child mounts")
            self._unmount_record(matches[0], allow_poisoned=False)
        except BaseException:
            self.poisoned = True
            raise

    def _unmount_record(self, record, *, allow_poisoned):
        self._assert_mount_layout()
        current = [
            item for item in self._read_mountinfo() if item.mount_id == record.mount_id
        ]
        if current != [record]:
            raise RuntimeError(f"mount ID {record.mount_id} changed before unmount")
        self._run_process(
            ["umount", "--", str(record.mountpoint)], allow_poisoned=allow_poisoned
        )
        remaining = [
            item for item in self._read_mountinfo() if item.mount_id == record.mount_id
        ]
        if remaining:
            raise RuntimeError(f"mount ID {record.mount_id} remained after unmount")
        if any(item.mountpoint == record.mountpoint for item in self._read_mountinfo()):
            raise RuntimeError("another mount appeared at an unmounted target")
        self._mount_records.remove(record)
        self._assert_mount_layout()

    def _require_active(self):
        if not self._entered:
            raise RuntimeError("runtime context is not active")

    def _require_mutable(self):
        self._require_active()
        if self.poisoned:
            raise RuntimeError("poisoned runtime cannot perform build actions")
        if self.released:
            raise RuntimeError("released runtime cannot change mounts")

    def release(self):
        self._require_active()
        if self.released:
            return None
        if self.poisoned:
            raise RuntimeError("poisoned runtime cannot be released for publication")
        try:
            self._assert_mount_layout()
            for record in tuple(reversed(self._mount_records)):
                self._unmount_record(record, allow_poisoned=False)
            self._assert_mount_layout()
            self._close_volumes()
            self.released = True
            return None
        except BaseException:
            self.poisoned = True
            raise

    def _close_volumes(self):
        for volume in reversed(tuple(self.volumes.values())):
            volume.close()

    def _failure_cleanup(self):
        """Release only identity-verified owned resources; never delete evidence."""
        if not self._entered or self._run_fd is None:
            return
        try:
            self._assert_mount_layout()
            for record in tuple(reversed(self._mount_records)):
                self._unmount_record(record, allow_poisoned=True)
            self._assert_mount_layout()
            self._close_volumes()
        except BaseException:
            # Unknown mount state or interrupted cleanup means retain everything.
            return

    def _remove_run_directory(self):
        if self._run_fd is None:
            return
        if self.poisoned or not self.released:
            raise RuntimeError(
                "run directory cannot be deleted from a failed or unreleased run"
            )
        self._assert_run_identity()
        self._assert_mount_layout()
        self._assert_no_mounts_below(self.run_dir)
        for fd_name in ("_root_fd", "_stage_fd"):
            fd = getattr(self, fd_name)
            if fd is not None:
                os.close(fd)
                setattr(self, fd_name, None)
        self._remove_directory_contents(self._run_fd, self.run_dir)
        self._assert_no_mounts_below(self.run_dir)
        run_info = os.fstat(self._run_fd)
        path_info = os.stat(self._run_name, dir_fd=self._work_fd, follow_symlinks=False)
        if not _same_inode(run_info, path_info):
            raise RuntimeError("run directory identity changed before removal")
        os.rmdir(self._run_name, dir_fd=self._work_fd)

    def _remove_directory_contents(self, directory_fd, directory_path):
        # Arm before scanning: a mount racing the scan must invalidate it too.
        # Linux reports namespace changes as POLLPRI/POLLERR on mountinfo.
        with _MOUNTINFO_PATH.open("rb") as watch:
            events = select.poll()
            events.register(watch, select.POLLPRI)
            self._assert_no_mounts_below(directory_path)

            def check_mounts():
                if events.poll(0):
                    raise RuntimeError("mount table changed during cleanup")

            self._remove_checked_tree(directory_fd, directory_path, check_mounts)
            check_mounts()

    def _remove_checked_tree(self, directory_fd, directory_path, check_mounts):
        check_mounts()
        for name in _entries(directory_fd):
            if name in (".", "..") or os.sep in name:
                raise RuntimeError("unexpected directory entry while removing run tree")
            entry_path = directory_path / name
            check_mounts()
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise RuntimeError(
                    f"run-tree entry changed during cleanup: {entry_path}"
                ) from exc
            if stat.S_ISDIR(info.st_mode):
                child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                try:
                    child_info = os.fstat(child_fd)
                    if not _same_inode(info, child_info):
                        raise RuntimeError(
                            f"directory identity changed during cleanup: {entry_path}"
                        )
                    self._remove_checked_tree(child_fd, entry_path, check_mounts)
                finally:
                    os.close(child_fd)
                check_mounts()
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not _same_inode(info, current):
                    raise RuntimeError(
                        f"directory was substituted during cleanup: {entry_path}"
                    )
                os.rmdir(name, dir_fd=directory_fd)
            else:
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not _same_inode(info, current):
                    raise RuntimeError(
                        f"entry was substituted during cleanup: {entry_path}"
                    )
                os.unlink(name, dir_fd=directory_fd)
            check_mounts()

    @staticmethod
    def _enter_private_mount_namespace():
        """Create a private mount namespace or fail before any build work."""
        libc = ctypes.CDLL(None, use_errno=True)
        unshare = libc.unshare
        unshare.argtypes = (ctypes.c_int,)
        unshare.restype = ctypes.c_int
        if unshare(_CLONE_NEWNS) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), "unshare(CLONE_NEWNS)")

        mount = libc.mount
        mount.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
        )
        mount.restype = ctypes.c_int
        if mount(None, b"/", None, _MS_REC | _MS_PRIVATE, None) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), "mount(MS_REC|MS_PRIVATE)")
