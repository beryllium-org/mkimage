"""Stage and safely publish completed disk images."""

import errno
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path


_COPY_BUFFER_SIZE = 1024 * 1024


def _text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(label + " must be a non-empty string")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(label + " must not contain control characters")
    return value


def _basename(value, label):
    value = _text(value, label)
    if value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError(label + " must be a single safe filename component")
    return value


def _output_name(profile, version, suffix, compressed):
    template = _text(profile.name, "profile name")
    if template.count("{version}") != 1:
        raise ValueError("profile name must contain exactly one {version}")
    version = _basename(version, "version")
    stem = _basename(template.replace("{version}", version), "profile name")
    if not isinstance(suffix, str):
        raise ValueError("disk suffix must be a string")
    if any(ord(character) < 32 or ord(character) == 127 for character in suffix):
        raise ValueError("disk suffix must not contain control characters")
    name = _basename(stem + suffix + ".img", "output filename")
    return name + ".xz" if compressed else name


def _directory_fd(directory):
    directory = Path(os.path.abspath(directory))
    for component in (directory, *directory.parents):
        try:
            info = os.lstat(component)
        except FileNotFoundError as error:
            raise ValueError("output directory and its parents must exist") from error
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("output directory must not have symlink components")
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(directory, flags)
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("output path must be a directory")
    return directory, descriptor


def _regular_file(path, label):
    path = Path(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError as error:
        raise FileNotFoundError(label + " does not exist: " + str(path)) from error
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(label + " must be a regular, non-symlink file")
    return path


def _new_file(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags, 0o644)


def _copy_image(source, destination):
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    source_fd = os.open(source, flags)
    destination_fd = -1
    try:
        if not stat.S_ISREG(os.fstat(source_fd).st_mode):
            raise ValueError("image source must be a regular file")
        destination_fd = _new_file(destination)
        with os.fdopen(source_fd, "rb") as source_stream:
            source_fd = -1
            with os.fdopen(destination_fd, "wb") as destination_stream:
                destination_fd = -1
                shutil.copyfileobj(
                    source_stream, destination_stream, _COPY_BUFFER_SIZE
                )
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if destination_fd >= 0:
            os.close(destination_fd)


def _compress_image(ctx, source, destination, fast):
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    source_fd = os.open(source, flags)
    try:
        if not stat.S_ISREG(os.fstat(source_fd).st_mode):
            raise ValueError("image source must be a regular file")
        descriptor = _new_file(destination)
        with os.fdopen(descriptor, "wb") as output_stream:
            level = "-1" if fast else "-9e"
            ctx.run(
                [
                    "xz",
                    level,
                    "-T0",
                    "-M",
                    "65%",
                    "--stdout",
                    "--",
                    "/proc/self/fd/" + str(source_fd),
                ],
                stdout=output_stream,
                pass_fds=(source_fd,),
            )
    finally:
        os.close(source_fd)


def _metadata_args(metadata, profile, version):
    match = _text(metadata.match, "metadata match")
    description_template = _text(metadata.description, "metadata description")
    edition = _text(profile.edition, "profile edition")
    try:
        description = description_template.format(edition=edition, version=version)
    except (IndexError, KeyError, ValueError) as error:
        raise ValueError("metadata description has invalid format fields") from error
    description = _text(description, "metadata description")
    duration = metadata.duration
    if type(duration) is not int or duration <= 0:
        raise ValueError("metadata duration must be a positive integer")
    return [
        "label=Beryllium",
        "builder=Beryllium",
        "date=" + version,
        "match=" + match,
        "link=https://beryllium.gr/",
        "duration=" + str(duration),
        "desc=" + description,
    ]


def _rollback(directory_fd, published):
    failures = []
    for name, identity, backup in reversed(published):
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as error:
            failures.append(error)
            continue
        if (current.st_dev, current.st_ino) != identity:
            continue
        try:
            if backup is None:
                os.unlink(name, dir_fd=directory_fd)
            else:
                os.replace(backup, name, dst_dir_fd=directory_fd)
        except OSError as error:
            failures.append(error)
    return failures


def _abort_publication(directory_fd, published, stage_directory, cause):
    failures = _rollback(directory_fd, published)
    if stage_directory is not None and not failures:
        try:
            shutil.rmtree(stage_directory)
        except OSError as cleanup_error:
            cause.add_note("staging cleanup failed: " + str(cleanup_error))
    if failures:
        raise RuntimeError(
            f"publication rollback failed; retained staging directory: {stage_directory}"
        ) from cause


def _metadata_tool(config):
    tool = _regular_file(Path(config) / "xze", "profile xze metadata tool")
    return tool


def _sudo_owner():
    if os.geteuid() != 0:
        return None
    ids = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if ids == (None, None):
        return None
    if not all(s and s.isascii() and s.isdecimal() and len(s) <= 10
               and int(s) < 0xffffffff for s in ids):
        raise ValueError("invalid or incomplete SUDO_UID/SUDO_GID")
    return int(ids[0]), int(ids[1])


def publish(ctx):
    """Publish all completed images, or leave no newly published image."""
    if not getattr(ctx, "released", False):
        raise RuntimeError("images may be published only after successful release")

    raw = bool(ctx.raw)
    compressed = not raw
    profile = ctx.profile
    version = _text(ctx.version, "version")
    disks = tuple(profile.disks)
    images = ctx.images
    if not isinstance(images, dict):
        raise ValueError("context images must be a disk-name mapping")

    if not disks:
        raise ValueError("profile must define at least one disk")
    disk_names = [disk.name for disk in disks]
    if len(set(disk_names)) != len(disk_names):
        raise ValueError("disk names must be unique")
    if set(images) != set(disk_names):
        raise ValueError("context images must match the profile disks exactly")

    outputs = []
    names = set()
    for disk in disks:
        name = _output_name(profile, version, disk.suffix, compressed)
        if name in names:
            raise ValueError("profile disks produce duplicate output filenames")
        names.add(name)
        source = _regular_file(images[disk.name], "image source")
        outputs.append((source, name))

    metadata = None if raw else profile.metadata
    metadata_args = None
    xze = None
    if metadata is not None:
        metadata_args = _metadata_args(metadata, profile, version)
        xze = _metadata_tool(ctx.config)

    owner = _sudo_owner()
    out, out_fd = _directory_fd(ctx.out)
    stage_directory = None
    published = []
    previous = {}
    try:
        for _, name in outputs:
            try:
                old = os.stat(name, dir_fd=out_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(old.st_mode):
                raise FileExistsError(errno.EEXIST, "refusing to replace non-regular output", name)
            previous[name] = old

        stage_directory = Path(tempfile.mkdtemp(prefix=".mkimg-stage-", dir=out))
        for source, name in outputs:
            staged = stage_directory / name
            if compressed:
                _compress_image(ctx, source, staged, bool(ctx.fast))
            else:
                _copy_image(source, staged)
            if metadata_args is not None:
                ctx.run(
                    ["/bin/sh", str(xze), str(staged), "--meta", *metadata_args]
                )
            staged_info = os.lstat(staged)
            if not stat.S_ISREG(staged_info.st_mode) or staged_info.st_size == 0:
                raise OSError("staged output is not a non-empty regular file")
            if owner is not None:
                fd = os.open(staged, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    info = os.fstat(fd)
                    if not os.path.samestat(info, staged_info) or info.st_nlink != 1:
                        raise OSError("staged output changed or has additional links")
                    os.fchown(fd, *owner)
                finally:
                    os.close(fd)

        for _, name in outputs:
            staged = stage_directory / name
            staged_info = os.lstat(staged)
            identity = (staged_info.st_dev, staged_info.st_ino)
            # Register ownership before linking: a BaseException in the gap
            # between link creation and recording must still roll the name
            # back. Rollback ignores names that were never created and keeps
            # files whose inode identity does not match the staged output.
            if name in previous:
                backup = stage_directory / f".previous-{len(published)}"
                os.link(name, backup, src_dir_fd=out_fd, follow_symlinks=False)
                if not os.path.samestat(previous[name], backup.lstat()):
                    raise OSError("existing output changed during staging")
                print(f"warning: overwriting {out / name}", file=sys.stderr, flush=True)
                current = os.stat(name, dir_fd=out_fd, follow_symlinks=False)
                if not os.path.samestat(previous[name], current):
                    raise OSError("existing output changed before replacement")
                published.append((name, identity, backup))
                os.replace(staged, name, dst_dir_fd=out_fd)
            else:
                published.append((name, identity, None))
                os.link(staged, name, dst_dir_fd=out_fd, follow_symlinks=False)
            current = os.stat(name, dir_fd=out_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != identity:
                raise OSError("published output identity changed during publication")

    except BaseException as error:
        _abort_publication(out_fd, published, stage_directory, error)
        raise
    else:
        # Once backup removal begins, rollback is no longer possible.
        shutil.rmtree(stage_directory)
    finally:
        os.close(out_fd)

