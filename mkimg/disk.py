from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import tempfile
from pathlib import Path


_CHUNK_SIZE = 1024 * 1024
_EDK2_ROOT = Path("/usr/share/edk2/devel")


def layout(ctx: object, measured_kib: int) -> None:
    """Create and verify the profile's regular-file disk images."""
    profile = ctx.profile
    disks = tuple(profile.disks)
    if not disks:
        raise ValueError("profile must contain at least one disk")

    names: set[str] = set()
    disk_names: set[str] = set()
    roles: set[str] = set()
    for disk in disks:
        name = _image_basename(disk.name, disk.suffix)
        if name in names or disk.name in disk_names:
            raise ValueError(f"duplicate disk image name: {name}")
        names.add(name)
        disk_names.add(disk.name)
        for part in _parts(disk, profile):
            if part["name"] in roles:
                raise ValueError(f"duplicate partition role: {part['name']}")
            roles.add(part["name"])

    prepared: list[dict] = []
    try:
        for disk in disks:
            prepared.append(_prepare_disk(ctx, disk, profile, measured_kib))
        if not isinstance(ctx.images, dict) or not isinstance(ctx.volumes, dict):
            raise ValueError("context images and volumes must be dictionaries")
        if ctx.images or ctx.volumes:
            raise ValueError("disk layout requires empty image and volume maps")
        for plan in prepared:
            _layout_one(ctx, plan)
    finally:
        for plan in prepared:
            for fd in plan["source_fds"]:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _image_basename(name: object, suffix: object) -> str:
    if not isinstance(name, str) or not isinstance(suffix, str):
        raise ValueError("disk name and suffix must be strings")
    for value, label, empty_ok in (
        (name, "disk name", False),
        (suffix, "disk suffix", True),
    ):
        if (
            (not value and not empty_ok)
            or value in {".", ".."}
            or value.startswith(".")
        ):
            raise ValueError(f"invalid {label}")
        if any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for char in value
        ):
            raise ValueError(f"invalid {label}")
    return name + suffix + ".img"


def _parts(disk: object, profile: object) -> tuple[dict, ...]:
    try:
        raw_parts = tuple(disk.parts)
    except (AttributeError, TypeError) as error:
        raise ValueError("disk parts must be a sequence") from error
    parsed: list[dict] = []
    seen: set[str] = set()
    for raw in raw_parts:
        name = getattr(raw, "name", None)
        start = getattr(raw, "start", None)
        end = getattr(raw, "end", None)
        hint = getattr(raw, "hint", "")
        flags = tuple(getattr(raw, "flags", ()))
        label = getattr(raw, "label", "")
        if not isinstance(name, str) or not name or name in {".", ".."}:
            raise ValueError("partition names must be nonempty role names")
        if any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for char in name
        ):
            raise ValueError(f"invalid partition role: {name!r}")
        if name in seen:
            raise ValueError(f"duplicate partition role: {name}")
        seen.add(name)
        for token, description in ((start, "start"), (end, "end")):
            if not isinstance(token, str) or not token or token.startswith("-"):
                raise ValueError(f"partition {name} has invalid {description}")
            if any(
                char
                not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.%+-"
                for char in token
            ):
                raise ValueError(f"partition {name} has invalid {description}")
        if not isinstance(hint, str):
            raise ValueError(f"partition {name} has invalid filesystem hint")
        if not isinstance(label, str):
            raise ValueError(f"partition {name} has invalid label")
        if any(ord(char) < 32 or ord(char) == 127 for char in label):
            raise ValueError(f"partition {name} has invalid label")
        if len(set(flags)) != len(flags) or any(
            flag not in {"boot", "esp"} for flag in flags
        ):
            raise ValueError(f"partition {name} has invalid flags")
        resolved_hint = profile.fs if hint == "root" else hint
        if not isinstance(resolved_hint, str):
            raise ValueError(f"partition {name} has invalid filesystem hint")
        parsed.append(
            {
                "name": name,
                "start_token": start,
                "end_token": end,
                "hint": resolved_hint,
                "flags": flags,
                "label": label or name,
            }
        )
    return tuple(parsed)


def _open_source(
    config: Path, source: object, *, seed: bool = False
) -> tuple[int, Path | None, int]:
    if isinstance(source, bytes):
        if seed:
            raise ValueError("disk seeds must be regular files")
        if not hasattr(os, "memfd_create"):
            raise RuntimeError(
                "memfd_create is required for byte-valued firmware sources"
            )
        fd = os.memfd_create("mkimage-firmware", os.MFD_CLOEXEC)
        try:
            _pwrite_all(fd, source, 0)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != len(source):
                raise ValueError("byte-valued firmware source could not be pinned")
            return fd, None, info.st_size
        except BaseException:
            os.close(fd)
            raise
    if not isinstance(source, (str, os.PathLike)):
        raise ValueError("firmware source must be bytes or a path")
    try:
        raw_path = Path(source)
    except (TypeError, ValueError) as error:
        raise ValueError("firmware source is not a valid path") from error
    if "\x00" in str(raw_path):
        raise ValueError("firmware source contains NUL")

    if raw_path.is_absolute():
        if not seed or not raw_path.is_relative_to(_EDK2_ROOT):
            raise ValueError("absolute firmware sources are not allowed")
        allowed_root = _EDK2_ROOT.resolve(strict=True)
        candidate = raw_path
    else:
        if ".." in raw_path.parts:
            raise ValueError("firmware source escapes the board directory")
        allowed_root = config.resolve(strict=True)
        candidate = allowed_root / raw_path

    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(allowed_root)
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(resolved, flags)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError(f"cannot open confined firmware source: {raw_path}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"firmware source is not a regular file: {raw_path}")
        return fd, resolved, info.st_size
    except BaseException:
        os.close(fd)
        raise


def _nonnegative_integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def _positive_integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _write_spec(ctx: object, config: Path, raw: object) -> dict:
    source = getattr(raw, "source", None)
    target = getattr(raw, "target", None)
    offset = _nonnegative_integer(getattr(raw, "offset", None), "write offset")
    source_offset = _nonnegative_integer(
        getattr(raw, "source_offset", None), "source offset"
    )
    length = getattr(raw, "length", None)
    boot_code = getattr(raw, "boot_code", False)
    if target != "disk" and not isinstance(target, str):
        raise ValueError("write target must be disk or a partition role")
    if (
        isinstance(target, str)
        and target != "disk"
        and ("/" in target or "\\" in target)
    ):
        raise ValueError("write target must be a logical partition role")
    if length is not None:
        length = _positive_integer(length, "write length")
    if not isinstance(boot_code, bool):
        raise ValueError("boot_code must be boolean")
    if boot_code and (target != "disk" or offset != 0):
        raise ValueError("boot-code writes must start at disk byte zero")

    fd, path, source_size = _open_source(config, source)
    if source_offset > source_size:
        os.close(fd)
        raise ValueError(f"source range starts beyond EOF: {path}")
    effective_length = source_size - source_offset if length is None else length
    if effective_length <= 0 or source_offset + effective_length > source_size:
        os.close(fd)
        raise ValueError(f"source range exceeds EOF: {path}")
    if boot_code and effective_length > 446:
        os.close(fd)
        raise ValueError("boot-code writes must fit [0, 446) at disk byte zero")
    return {
        "spec": raw,
        "source_fd": fd,
        "source_path": path,
        "source_size": source_size,
        "source_offset": source_offset,
        "length": effective_length,
        "target": target,
        "offset": offset,
        "boot_code": boot_code,
    }


def _validate_write_targets(
    writes: list[dict],
    early_writes: list[dict],
    parts: tuple[dict, ...],
    first_pass: int,
) -> None:
    parts_by_name = {part["name"]: part for part in parts}
    first_pass_names = {part["name"] for part in parts[:first_pass]}
    for record in writes + early_writes:
        target = record["target"]
        if target == "disk":
            continue
        part = parts_by_name.get(target)
        if part is None:
            raise ValueError(f"write target is not a partition role: {target}")
        if part["hint"]:
            raise ValueError(
                f"write target is a filesystem partition, not raw: {target}"
            )
        if record in early_writes and target not in first_pass_names:
            raise ValueError(
                f"early write target is not created in first_pass: {target}"
            )


def _disk_size_kib(profile: object, disk: object, measured_kib: int) -> int:
    explicit = getattr(disk, "size_kib", None)
    if explicit is not None:
        kib = _positive_integer(explicit, "disk.size_kib")
    else:
        measured = _positive_integer(measured_kib, "measured_kib")
        slack = _nonnegative_integer(
            getattr(profile, "slack_kib", 0), "profile.slack_kib"
        )
        if profile.fs == "ext4":
            slack += 1_100_000
        kib = measured + slack
    if kib > (2**63 - 1) // 1024:
        raise ValueError("disk image size is too large")
    return kib


def _prepare_disk(
    ctx: object, disk: object, profile: object, measured_kib: int
) -> dict:
    try:
        table = disk.table
        if table not in {"gpt", "msdos"}:
            raise ValueError("disk table must be gpt or msdos")
        parts = _parts(disk, profile)
        first_pass = _nonnegative_integer(
            getattr(disk, "first_pass", 0), "disk.first_pass"
        )
        if first_pass > len(parts):
            raise ValueError("disk.first_pass exceeds partition count")
        writes_raw = tuple(getattr(disk, "writes", ()))
        early_raw = tuple(getattr(disk, "early_writes", ()))
        size_kib = _disk_size_kib(profile, disk, measured_kib)
        seed = getattr(disk, "seed", None)
        if seed is not None and table != "gpt":
            raise ValueError("a GPT seed requires a GPT disk table")
        name = disk.name
        suffix = getattr(disk, "suffix", "")
        filename = _image_basename(name, suffix)
    except (AttributeError, TypeError) as error:
        raise ValueError("invalid disk plan") from error

    config_path = Path(ctx.config).resolve(strict=True)
    config = config_path if config_path.is_dir() else config_path.parent
    source_fds: list[int] = []
    try:
        writes = []
        early_writes = []
        for raw in writes_raw:
            record = _write_spec(ctx, config, raw)
            writes.append(record)
            source_fds.append(record["source_fd"])
        for raw in early_raw:
            record = _write_spec(ctx, config, raw)
            early_writes.append(record)
            source_fds.append(record["source_fd"])
        _validate_write_targets(writes, early_writes, parts, first_pass)

        seed_record = None
        if seed is not None:
            seed_fd, seed_path, seed_size = _open_source(config, seed, seed=True)
            source_fds.append(seed_fd)
            if seed_size <= 0 or seed_size > size_kib * 1024:
                raise ValueError(f"seed does not fit image: {seed_path}")
            seed_record = {
                "fd": seed_fd,
                "path": seed_path,
                "size": seed_size,
            }
        reference = _resolve_layout(
            ctx, size_kib * 1024, table, parts, first_pass, seed_record
        )
        return {
            "reference": reference,
            "disk": disk,
            "name": name,
            "filename": filename,
            "table": table,
            "parts": parts,
            "first_pass": first_pass,
            "writes": writes,
            "early_writes": early_writes,
            "seed": seed_record,
            "size": size_kib * 1024,
            "source_fds": source_fds,
        }
    except BaseException:
        for fd in source_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _open_image(run_dir: Path, filename: str, size: int) -> tuple[int, int, int]:
    info = run_dir.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("private run path is not a real directory")
    directory_fd = os.open(
        run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    )
    try:
        fd = os.open(
            filename,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("created disk image is not a regular file")
        if not hasattr(os, "posix_fallocate"):
            raise RuntimeError("posix_fallocate is required for disk image creation")
        os.posix_fallocate(fd, 0, size)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError(
                "disk image allocation did not produce the requested regular file"
            )
        return fd, info.st_dev, info.st_ino
    except BaseException:
        os.close(fd)
        raise


def _check_image_fd(fd: int, dev: int, ino: int, size: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_dev, info.st_ino) != (dev, ino)
        or info.st_size != size
    ):
        raise ValueError("pinned image descriptor changed identity or size")


def _proc_fd(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


def _run_image(
    ctx: object,
    argv: list[str],
    fd: int,
    dev: int,
    ino: int,
    size: int,
    *,
    capture: bool = False,
) -> str | None:
    _check_image_fd(fd, dev, ino, size)
    result = ctx.run(argv, capture=capture, pass_fds=(fd,))
    if capture:
        if not isinstance(result, str):
            raise ValueError("expected text output from sfdisk --json")
        return result
    return None


def _table_from_json(output: str, image_size: int, expected_label: str) -> dict:
    try:
        value = json.loads(output)
        raw_table = value["partitiontable"]
        label = raw_table["label"]
        unit = raw_table["unit"]
        sector_size = raw_table["sectorsize"]
        # DOS has only the leading MBR, not GPT's usable-LBA fields.
        first_lba = 1 if label == "dos" else raw_table["firstlba"]
        last_lba = image_size // 512 - 1 if label == "dos" else raw_table["lastlba"]
        raw_parts = raw_table["partitions"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("sfdisk returned malformed JSON geometry") from error
    wanted_label = "dos" if expected_label == "msdos" else expected_label
    if label != wanted_label or unit != "sectors":
        raise ValueError("sfdisk table type or units do not match the disk plan")
    if not isinstance(sector_size, int) or sector_size != 512:
        raise ValueError("sfdisk returned an invalid sector size")
    if image_size % sector_size:
        raise ValueError("image size is not a whole number of sectors")
    total_sectors = image_size // sector_size
    if any(
        isinstance(v, bool) or not isinstance(v, int) for v in (first_lba, last_lba)
    ):
        raise ValueError("sfdisk returned invalid usable-sector bounds")
    if first_lba < 1 or last_lba < first_lba or last_lba >= total_sectors:
        raise ValueError("sfdisk usable-sector bounds exceed the image")
    if label == "gpt" and (first_lba < 2 or last_lba >= total_sectors - 1):
        raise ValueError("GPT primary or backup metadata is outside the image")
    if not isinstance(raw_parts, list):
        raise ValueError("sfdisk returned an invalid partition list")

    parts = []
    previous_end = first_lba
    for number, raw in enumerate(raw_parts, 1):
        if not isinstance(raw, dict):
            raise ValueError("sfdisk returned an invalid partition entry")
        device = raw_table.get("device")
        if device and raw.get("node") != device + (
            "p" if device[-1].isdigit() else ""
        ) + str(number):
            raise ValueError("unexpected partition number")
        start = raw.get("start")
        count = raw.get("size")
        if (
            any(isinstance(v, bool) or not isinstance(v, int) for v in (start, count))
            or start < 0
            or count <= 0
        ):
            raise ValueError("sfdisk returned an invalid partition extent")
        end = start + count
        if start < first_lba or end > last_lba + 1 or start < previous_end:
            raise ValueError("partition order, overlap, or usable bounds are invalid")
        part = dict(raw)
        part["start"] = start
        part["size"] = count
        part["end"] = end
        parts.append(part)
        previous_end = end
    return {
        "label": label,
        "sector_size": sector_size,
        "first_lba": first_lba,
        "last_lba": last_lba,
        "total_sectors": total_sectors,
        "parts": parts,
    }


def _read_table(
    ctx: object,
    fd: int,
    image_size: int,
    *,
    dev: int | None = None,
    ino: int | None = None,
    expected_label: str = "gpt",
) -> dict:
    if dev is None or ino is None:
        info = os.fstat(fd)
        dev = info.st_dev
        ino = info.st_ino
    output = _run_image(
        ctx,
        ["sfdisk", "--json", _proc_fd(fd)],
        fd,
        dev,
        ino,
        image_size,
        capture=True,
    )
    if output is None:
        raise ValueError("sfdisk returned no geometry")
    return _table_from_json(output, image_size, expected_label)


def _same_seed_partition(actual: dict, expected: dict) -> bool:
    keys = ("start", "size", "type", "uuid", "name", "attrs")
    return all(actual.get(key) == expected.get(key) for key in keys if key in expected)


def _expected_names(
    seed: dict | None, parts: tuple[dict, ...], *, gpt: bool
) -> list[str]:
    names = []
    if seed is not None:
        names.append(seed["partition"].get("name") or "")
    if gpt:
        names.extend(part["label"] for part in parts)
    return names


def _verify_table(
    table: dict,
    expected_count: int,
    expected_parts: tuple[dict, ...],
    seed: dict | None,
) -> None:
    actual = table["parts"]
    seed_count = 1 if seed is not None else 0
    if len(actual) != expected_count or expected_count != seed_count + len(
        expected_parts
    ):
        raise ValueError("partition count does not match the disk plan")
    if seed is not None and not _same_seed_partition(actual[0], seed["partition"]):
        raise ValueError("seed partition 1 geometry or identity changed")
    if table["label"] == "gpt":
        expected_names = _expected_names(seed, expected_parts, gpt=True)
        actual_names = [part.get("name") or "" for part in actual]
        if actual_names != expected_names:
            raise ValueError("GPT partition names or order do not match the disk plan")


def _parted_args(
    parts: tuple[dict, ...],
    table: str,
    first_number: int,
    profile: object,
    *,
    create_label: bool,
) -> list[str]:
    args = ["parted", "--script", "--align", "optimal"]
    args.append("__DISK_FD__")
    if create_label:
        args.extend(["mklabel", table])
    for index, part in enumerate(parts):
        number = first_number + index
        args.extend(["mkpart", "primary"])
        if part["hint"]:
            args.append(part["hint"])
        args.extend([part["start_token"], part["end_token"]])
        if table == "gpt":
            args.extend(["name", str(number), part["label"]])
        for flag in part["flags"]:
            args.extend(["set", str(number), flag, "on"])
    return args


def _apply_table(
    ctx: object,
    fd: int,
    dev: int,
    ino: int,
    image_size: int,
    table: str,
    parts: tuple[dict, ...],
    first_number: int,
    *,
    create_label: bool,
) -> None:
    args = _parted_args(
        parts, table, first_number, ctx.profile, create_label=create_label
    )
    args[4] = _proc_fd(fd)
    _run_image(ctx, args, fd, dev, ino, image_size)


def _resolve_layout(ctx, size, table, parts, first_pass, seed):
    # Let libparted resolve decimal units and optimal alignment on a sparse
    # regular file. Never attach this file or apply profile firmware writes.
    with tempfile.TemporaryFile(dir=ctx.run_dir) as scratch:
        scratch.truncate(size)
        fd = scratch.fileno()
        info = os.fstat(fd)
        args = (ctx, fd, info.st_dev, info.st_ino, size, table)
        number = 1
        if seed:
            # Packaged EDK2 images can end inside p1. Read the primary GPT
            # at destination capacity before relocating its backup.
            _copy_range(seed["fd"], fd, 0, 0, seed["size"])
            original = _read_table(ctx, fd, size)
            if len(original["parts"]) != 1:
                raise ValueError("disk seed must contain exactly GPT partition 1")
            seed["partition"] = original["parts"][0]
            _run_image(
                ctx, ["sgdisk", "-e", _proc_fd(fd)], fd, info.st_dev, info.st_ino, size
            )
            number = 2
        if first_pass:
            _apply_table(*args, parts[:first_pass], number, create_label=not seed)
        if parts[first_pass:]:
            _apply_table(
                *args,
                parts[first_pass:],
                number + first_pass,
                create_label=not seed and not first_pass,
            )
        result = _read_table(ctx, fd, size, expected_label=table)
        _verify_table(result, len(parts) + number - 1, parts, seed)
        return result


def _check_resolved(table, reference):
    for field in ("label", "sector_size", "first_lba", "last_lba", "total_sectors"):
        if table[field] != reference[field]:
            raise ValueError(f"{field} differs from resolved layout")
    # A staged table contains only the prefix. Counts are checked separately.
    for number, part in enumerate(table["parts"], 1):
        expected = reference["parts"][number - 1]
        for field in ("start", "size", "type", "bootable", "attrs"):
            if part.get(field) != expected.get(field):
                raise ValueError(
                    f"partition {number} {field} differs from resolved layout"
                )


def _copy_range(
    source_fd: int, target_fd: int, source_offset: int, target_offset: int, length: int
) -> None:
    copied = 0
    while copied < length:
        amount = min(_CHUNK_SIZE, length - copied)
        data = _pread_exact(source_fd, amount, source_offset + copied)
        _pwrite_all(target_fd, data, target_offset + copied)
        copied += amount
    checked = 0
    while checked < length:
        amount = min(_CHUNK_SIZE, length - checked)
        source_data = _pread_exact(source_fd, amount, source_offset + checked)
        target_data = _pread_exact(target_fd, amount, target_offset + checked)
        if source_data != target_data:
            raise OSError("disk write readback did not match its source")
        checked += amount


def _pread_exact(fd: int, length: int, offset: int) -> bytes:
    chunks = []
    received = 0
    while received < length:
        data = os.pread(fd, length - received, offset + received)
        if not data:
            raise OSError("short read while copying firmware data")
        chunks.append(data)
        received += len(data)
    return b"".join(chunks)


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.pwrite(fd, view[written:], offset + written)
        if count is None or count <= 0:
            raise OSError("short write while copying firmware data")
        written += count


def _resolve_writes(
    records: list[dict],
    table: dict,
    parts: tuple[dict, ...],
    seed: dict | None,
    image_size: int,
) -> list[dict]:
    seed_count = 1 if seed is not None else 0
    planned_parts = {}
    for index, part in enumerate(parts):
        actual = table["parts"][seed_count + index]
        planned_parts[part["name"]] = (part, actual)

    resolved = []
    for record in records:
        target = record["target"]
        offset = record["offset"]
        length = record["length"]
        if target == "disk":
            absolute = offset
        else:
            match = planned_parts.get(target)
            if match is None:
                raise ValueError(
                    f"write target is not a planned raw partition: {target}"
                )
            part, actual = match
            if part["hint"]:
                raise ValueError(
                    f"write target is a filesystem partition, not raw: {target}"
                )
            if offset + length > actual["size"] * table["sector_size"]:
                raise ValueError(f"write exceeds raw partition bounds: {target}")
            absolute = actual["start"] * table["sector_size"] + offset
        end = absolute + length
        if end > image_size:
            raise ValueError("write exceeds disk image bounds")
        resolved_record = dict(record)
        resolved_record["absolute"] = absolute
        resolved_record["end"] = end
        resolved.append(resolved_record)

    sector_size = table["sector_size"]
    if table["label"] == "gpt":
        protected = (
            (0, table["first_lba"] * sector_size),
            ((table["last_lba"] + 1) * sector_size, image_size),
        )
    else:
        protected = ((0, min(512, sector_size)),)
    for item in resolved:
        if item["target"] == "disk":
            if item["boot_code"]:
                if item["absolute"] != 0 or item["end"] > 446:
                    raise ValueError("boot-code write exceeds [0, 446)")
            else:
                for start, end in protected:
                    if item["absolute"] < end and start < item["end"]:
                        raise ValueError(
                            "disk write overlaps protected MBR or GPT metadata"
                        )
            for part in table["parts"]:
                start = part["start"] * sector_size
                end = part["end"] * sector_size
                if item["absolute"] < end and start < item["end"]:
                    raise ValueError("disk write overlaps a partition")

    for index, left in enumerate(resolved):
        for right in resolved[index + 1 :]:
            if left["absolute"] < right["end"] and right["absolute"] < left["end"]:
                raise ValueError("firmware writes overlap")
    return resolved


def _write_record(record: dict, target_fd: int) -> None:
    info = os.fstat(record["source_fd"])
    if not stat.S_ISREG(info.st_mode) or info.st_size != record["source_size"]:
        raise ValueError("firmware source changed after validation")
    _copy_range(
        record["source_fd"],
        target_fd,
        record["source_offset"],
        record["absolute"],
        record["length"],
    )


def _verify_record(record: dict, target_fd: int) -> None:
    source_offset = record["source_offset"]
    target_offset = record["absolute"]
    remaining = record["length"]
    while remaining:
        amount = min(_CHUNK_SIZE, remaining)
        if _pread_exact(record["source_fd"], amount, source_offset) != _pread_exact(
            target_fd, amount, target_offset
        ):
            raise OSError("firmware write readback did not match its source")
        source_offset += amount
        target_offset += amount
        remaining -= amount


def _digest_range(fd: int, offset: int, length: int) -> bytes:
    digest = hashlib.sha256()
    done = 0
    while done < length:
        amount = min(_CHUNK_SIZE, length - done)
        digest.update(_pread_exact(fd, amount, offset + done))
        done += amount
    return digest.digest()


def _is_vim4_pair(records: list[dict]) -> bool:
    front = any(
        item["target"] == "disk"
        and item["boot_code"]
        and item["offset"] == 0
        and item["source_offset"] == 0
        and item["length"] == 442
        for item in records
    )
    tail = any(
        item["target"] == "disk"
        and item["offset"] == 512
        and item["source_offset"] == 512
        for item in records
    )
    return front and tail


def _attach_volume(image_fd: int, offset: int, length: int) -> object:
    from .volume import Volume

    volume = Volume.attach(image_fd, offset, length)
    try:
        volume.verify()
    except BaseException:
        volume.close()
        raise
    return volume


def _layout_one(ctx: object, plan: dict) -> None:
    run_dir = Path(ctx.run_dir)
    image_fd, image_dev, image_ino = _open_image(
        run_dir, plan["filename"], plan["size"]
    )
    try:
        image_path = run_dir / plan["filename"]
        ctx.images[plan["name"]] = image_path
        seed = plan["seed"]
        table_label = plan["table"]
        seed_table = None
        seed_digest = None
        if seed is not None:
            _copy_range(seed["fd"], image_fd, 0, 0, seed["size"])
            os.fsync(image_fd)
            _run_image(
                ctx,
                ["sgdisk", "-e", _proc_fd(image_fd)],
                image_fd,
                image_dev,
                image_ino,
                plan["size"],
            )
            seed_table = _read_table(
                ctx,
                image_fd,
                plan["size"],
                dev=image_dev,
                ino=image_ino,
                expected_label="gpt",
            )
            _verify_table(seed_table, 1, (), seed)
            seed_part = seed_table["parts"][0]
            seed_digest = _digest_range(
                image_fd,
                seed_part["start"] * seed_table["sector_size"],
                seed_part["size"] * seed_table["sector_size"],
            )

        first_pass = plan["first_pass"]
        early = plan["early_writes"]
        staged = first_pass > 0 or bool(early)
        if seed is None and staged:
            initial_parts = plan["parts"][:first_pass]
            _apply_table(
                ctx,
                image_fd,
                image_dev,
                image_ino,
                plan["size"],
                table_label,
                initial_parts,
                1,
                create_label=True,
            )
            stage_table = _read_table(
                ctx,
                image_fd,
                plan["size"],
                dev=image_dev,
                ino=image_ino,
                expected_label=table_label,
            )
            _verify_table(stage_table, first_pass, initial_parts, None)
        elif seed is not None and staged and first_pass:
            initial_parts = plan["parts"][:first_pass]
            _apply_table(
                ctx,
                image_fd,
                image_dev,
                image_ino,
                plan["size"],
                table_label,
                initial_parts,
                2,
                create_label=False,
            )
            stage_table = _read_table(
                ctx,
                image_fd,
                plan["size"],
                dev=image_dev,
                ino=image_ino,
                expected_label=table_label,
            )
            _verify_table(stage_table, 1 + first_pass, initial_parts, seed)
        elif seed is not None and staged:
            stage_table = seed_table
            initial_parts = ()
        else:
            stage_table = None
            initial_parts = ()

        if staged and early:
            if stage_table is None:
                raise ValueError("early writes have no verified first-pass table")
            _check_resolved(stage_table, plan["reference"])
            early_ranges = _resolve_writes(
                early, stage_table, initial_parts, seed, plan["size"]
            )
            for record in early_ranges:
                _write_record(record, image_fd)
            os.fsync(image_fd)

        if seed is None and not staged:
            _apply_table(
                ctx,
                image_fd,
                image_dev,
                image_ino,
                plan["size"],
                table_label,
                plan["parts"],
                1,
                create_label=True,
            )
        elif seed is not None and not staged and plan["parts"]:
            _apply_table(
                ctx,
                image_fd,
                image_dev,
                image_ino,
                plan["size"],
                table_label,
                plan["parts"],
                2,
                create_label=False,
            )
        elif staged:
            remaining = plan["parts"][first_pass:]
            if remaining:
                first_number = (2 if seed is not None else 1) + first_pass
                _apply_table(
                    ctx,
                    image_fd,
                    image_dev,
                    image_ino,
                    plan["size"],
                    table_label,
                    remaining,
                    first_number,
                    create_label=False,
                )

        final_table = _read_table(
            ctx,
            image_fd,
            plan["size"],
            dev=image_dev,
            ino=image_ino,
            expected_label=table_label,
        )
        _verify_table(
            final_table,
            (1 if seed is not None else 0) + len(plan["parts"]),
            plan["parts"],
            seed,
        )
        _check_resolved(final_table, plan["reference"])
        if seed is not None and seed_table is not None:
            if final_table["first_lba"] != seed_table["first_lba"]:
                raise ValueError("seed GPT first usable sector changed")

        all_records = plan["early_writes"] + plan["writes"]
        resolved = _resolve_writes(
            all_records, final_table, plan["parts"], seed, plan["size"]
        )
        if len(plan["early_writes"]):
            for record in resolved[: len(plan["early_writes"])]:
                _verify_record(record, image_fd)
        normal_ranges = resolved[len(plan["early_writes"]) :]
        gap_snapshot = (
            _pread_exact(image_fd, 70, 442) if _is_vim4_pair(all_records) else None
        )
        for record in normal_ranges:
            _write_record(record, image_fd)
        os.fsync(image_fd)
        for record in resolved:
            _verify_record(record, image_fd)
        if gap_snapshot is not None and _pread_exact(image_fd, 70, 442) != gap_snapshot:
            raise OSError(
                "VIM4 protected bytes [442, 512) changed during firmware writes"
            )
        if seed is not None and seed_digest is not None:
            seed_part = final_table["parts"][0]
            actual_digest = _digest_range(
                image_fd,
                seed_part["start"] * final_table["sector_size"],
                seed_part["size"] * final_table["sector_size"],
            )
            if actual_digest != seed_digest:
                raise OSError("seed partition 1 contents changed")
        os.fsync(image_fd)

        seed_count = 1 if seed is not None else 0
        for index, part in enumerate(plan["parts"]):
            if part["name"] not in {"boot", "root"}:
                continue
            actual = final_table["parts"][seed_count + index]
            if part["name"] in ctx.volumes:
                raise ValueError(f"volume role already exists: {part['name']}")
            # Runtime's interruption handlers raise exceptions. Defer those
            # signals until the newly acquired volume has an owner in ctx.
            previous_mask = signal.pthread_sigmask(
                signal.SIG_BLOCK,
                {signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT},
            )
            try:
                volume = _attach_volume(
                    image_fd,
                    actual["start"] * final_table["sector_size"],
                    actual["size"] * final_table["sector_size"],
                )
                try:
                    ctx.volumes[part["name"]] = volume
                except BaseException:
                    volume.close()
                    raise
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
    finally:
        os.close(image_fd)
